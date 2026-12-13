"""Interrupt a real process tree without touching a peer or accepting incomplete results."""
import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextvars import copy_context
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from otk_1c import cancellation, local_cache
from otk_1c.analyzers import bsl_analyzer, bsl_ls, process
from otk_1c.errors import InfraError
from otk_1c.extras.profile_jobs import WorkerEvents
from otk_1c.sources import checkout, git_source, workspace

CHILD = """
import os, sys, subprocess, time
from pathlib import Path
child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(25)'])
Path('pids').write_text(str(os.getpid()) + ' ' + str(child.pid))
time.sleep(25)
"""


def alive(pid):
    if os.name == "nt":
        import ctypes
        kernel = ctypes.windll.kernel32
        kernel.OpenProcess.restype = ctypes.c_void_p
        handle = kernel.OpenProcess(0x100000, False, pid)
        if not handle:
            return False
        try:
            return kernel.WaitForSingleObject(ctypes.c_void_p(handle), 0) == 258
        finally:
            kernel.CloseHandle(ctypes.c_void_p(handle))
    status = Path(f"/proc/{pid}/stat")
    try:
        state = status.read_text().split(") ")[-1]
    except OSError:                 # процесс исчез между открытием и чтением
        return False
    if state.startswith("Z"):
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


class CancelAnalysis(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.events = WorkerEvents(self.root)
        self.addCleanup(cancellation.active.reset, cancellation.active.set(self.check))

    def check(self):
        if (self.root / "pids").exists():
            (self.root / "cancel").touch()
        self.events.check_cancelled()

    def test_cancel_reaps_tree_and_allows_retry(self):
        with self.assertRaises(InfraError) as error:
            process.run([sys.executable, "-c", CHILD], cwd=str(self.root), timeout=12)
        self.assertEqual(error.exception.code, "cancelled")
        self.assert_dead()
        (self.root / "cancel").unlink()
        (self.root / "pids").unlink()
        code = "import os, sys; print(os.environ['SERVER_PORT']); print('second', file=sys.stderr); sys.exit(7)"
        result = process.run([sys.executable, "-c", code], timeout=10, overrides={"SERVER_PORT": "0"})
        self.assertEqual((result.returncode, result.stdout.strip(), result.stderr.strip()), (7, b"0", b"second"))

    def assert_dead(self):
        pids = list(map(int, (self.root / "pids").read_text().split()))
        self.assertEqual(len(pids), 2)
        for _ in range(40):
            if not any(map(alive, pids)):
                return
            time.sleep(.05)
        self.fail("analyzer descendant survived")

    def test_timeout_is_not_cancellation(self):
        cancellation.active.set(self.events.check_cancelled)
        with self.assertRaises(subprocess.TimeoutExpired):
            process.run([sys.executable, "-c", CHILD], cwd=str(self.root), timeout=4)
        self.assert_dead()

    def test_both_adapters_and_busy_cache_observe_cancel(self):
        (self.root / "cancel").touch()
        with self.assertRaises(InfraError):
            bsl_ls._analyze("absent", "config", self.root, 60)
        with self.assertRaises(InfraError):
            bsl_analyzer._analyze("absent", self.root, ["a.bsl"], "config", self.root, self.root / "result")
        with patch.object(local_cache, "try_lock", return_value=False), self.assertRaises(InfraError):
            with local_cache.producer(self.root, "key", 60):
                self.fail()

    def test_detached_context_never_inherits_other_jobs_cancel(self):
        ctx = copy_context()
        (self.root / "cancel").touch()
        cancellation.active.set(None)
        cancellation.checkpoint()
        with self.assertRaises(InfraError):
            ctx.run(cancellation.checkpoint)

    def test_lease_reader_and_parallel_blob_comparison(self):
        sha = "a" * 40
        shared = git_source.GitSource(self.root, sha, {})
        shared.executables = frozenset()
        admission = SimpleNamespace(key=(self.root, sha, "cf", self.root), source=shared)
        self.addCleanup(workspace.verified_checkout.reset, workspace.verified_checkout.set(admission))
        with patch.object(git_source.gitdiff, "git", side_effect=["", sha, "tree"]):
            reader = git_source.GitSource.open(self.root, sha, "cf", self.root)
        (self.root / "cancel").touch()
        with self.assertRaises(InfraError):
            reader.read("test")
        source = SimpleNamespace(files={str(i): b"0" * 40 for i in range(512)})
        with self.assertRaises(InfraError):
            checkout._raw_matches(self.root, source)
