"""Interruptible analyzer processes. Never terminate the gate that owns the repository and IB leases."""
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from .. import cancellation
from ..probes import desktop

# HiddenProcess starts suspended inside a kill-on-close job. Redirect in the child
# so simultaneous launches never inherit one another's handles. No shell or project imports.
_WORKER = """
import json, os, subprocess, sys
from pathlib import Path
d = Path(sys.argv[1])
cmd, cwd, overrides = json.loads((d / 'command').read_bytes())
scratch = d / 'tmp'
scratch.mkdir()
overrides.update(TEMP=str(scratch), TMP=str(scratch), TMPDIR=str(scratch))
with (d / 'out').open('wb') as out, (d / 'err').open('wb') as err:
    try:
        code = subprocess.call(cmd, cwd=cwd, env={**os.environ, **overrides},
                               stdin=subprocess.DEVNULL, stdout=out, stderr=err)
    except OSError as exc:
        err.write(str(exc).encode('utf8'))
        code = 1
(d / 'code').write_text(str(code), encoding='ascii')
"""


def run(cmd, *, timeout, cwd=None, overrides=None):
    if cancellation.active.get() is None:
        return subprocess.run(cmd, capture_output=True, stdin=subprocess.DEVNULL, timeout=timeout,
                              cwd=cwd, env={**os.environ, **(overrides or {})})
    cancellation.checkpoint()
    with tempfile.TemporaryDirectory(prefix="otk-analysis-") as tmp:
        root = Path(tmp)
        (root / "command").write_text(json.dumps([list(map(str, cmd)), cwd, overrides or {}]), encoding="ascii")
        args = [sys.executable, "-I", "-S", "-c", _WORKER, tmp]
        deadline = time.monotonic() + timeout
        proc = desktop.HiddenProcess(args, hidden=False) if os.name == "nt" else desktop.GroupProcess(args)
        try:
            while proc.poll() is None:
                cancellation.checkpoint()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(cmd, timeout)
                time.sleep(min(0.1, remaining))
            cancellation.checkpoint()
            if proc.returncode or not (root / "code").exists():
                raise OSError("Analyzer supervisor terminated without a result")
            return subprocess.CompletedProcess(cmd, int((root / "code").read_text("ascii")),
                                               (root / "out").read_bytes(), (root / "err").read_bytes())
        finally:
            if proc.returncode is None:
                try:
                    if isinstance(proc, desktop.HiddenProcess):
                        proc.stop_tree()
                    else:
                        proc.kill()
                except BaseException:
                    proc.kill()
                    raise
                finally:
                    proc.wait()
