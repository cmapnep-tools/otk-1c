"""Local Git records. The report commit retains both checked revisions as parents."""
import json
import re
import subprocess
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from .. import __version__, analyzers
from ..errors import InfraError
from ..filelock import try_lock
from ..probes.platform import find_platform, platform_version
from ..sources import gitdiff

PREFIX = "refs/otk/history/v1/"
ENTRY = re.compile(r"([0-9]{19})-([0-9a-f]{32})")


def _write(repo, *args, data=b""):
    result = subprocess.run(["git", "--no-replace-objects", "-C", str(repo), *args],
                            input=data, capture_output=True, env=gitdiff.repo_env())
    if result.returncode:
        raise gitdiff.GitError(result.stderr.decode("utf-8", "replace"))
    return result.stdout.decode("ascii").strip()


def _lock_dir(repo):
    common = gitdiff.git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir").strip()
    return Path(common) / "otk-history-locks"


def _open_slot(path):
    try:
        return path.open("a+b")
    except OSError as exc:
        raise InfraError(f"Не удалось открыть файл блокировки истории {path}: {exc}") from exc


@contextmanager
def pin(repo, snapshot, base):
    """Each simultaneous reader takes its own reusable OS-locked slot in the common Git dir."""
    locks = _lock_dir(repo)
    try:
        locks.mkdir(exist_ok=True)
    except OSError as exc:
        raise InfraError(f"Не удалось создать каталог блокировок истории {locks}: {exc}") from exc
    number = 0
    while True:
        with _open_slot(locks / str(number)) as lock:
            if try_lock(lock):
                ref = f"refs/otk/active/history/{number}"
                _write(repo, "update-ref", "--stdin", data=(
                    f"update {ref}/snapshot {snapshot}\nupdate {ref}/base {base}\n").encode())
                try:
                    yield
                finally:
                    _write(repo, "update-ref", "--stdin", data=(
                        f"delete {ref}/snapshot {snapshot}\ndelete {ref}/base {base}\n").encode())
                return
        number += 1


def _release_abandoned(repo):
    locks = _lock_dir(repo)
    try:
        slots = list(locks.iterdir())
    except FileNotFoundError:
        return
    except OSError as exc:
        raise InfraError(f"Не удалось перечислить файлы блокировки истории в {locks}: {exc}") from exc
    for path in slots:
        if not path.name.isascii() or not path.name.isdecimal():
            continue
        with _open_slot(path) as lock:
            if try_lock(lock):
                prefix = f"refs/otk/active/history/{path.name}/"
                rows = gitdiff.git(repo, "for-each-ref", "--format=%(refname) %(objectname)", prefix)
                deletes = [f"delete {row}\n" for row in rows.splitlines()
                           if row.split()[0] in (prefix + "snapshot", prefix + "base")]
                if deletes:
                    _write(repo, "update-ref", "--stdin", data="".join(deletes).encode())


def prune(repo, days, *, now=None):
    if type(days) is not int or days < 1:
        raise InfraError("Срок хранения истории должен быть положительным целым числом дней", code="config-invalid")
    _release_abandoned(repo)
    cutoff = (time.time_ns() if now is None else now) - days * 86400 * 10**9
    rows = gitdiff.git(repo, "for-each-ref", "--format=%(refname) %(objectname)", PREFIX)
    count = 0
    for row in rows.splitlines():
        ref, oid = row.split()
        match = ENTRY.fullmatch(ref.removeprefix(PREFIX))
        if match and int(match[1]) <= cutoff:
            try:
                gitdiff.git(repo, "update-ref", "-d", ref, oid)
            except gitdiff.GitError:
                if gitdiff.git(repo, "show-ref", "--verify", "--hash", ref, check=False).strip():
                    raise
            count += 1
    return count


def save(repo, run_dir, plan, cfg, opts, modes):
    from ..tool_version import tool_version

    env = cfg["environment"]
    names, _ = analyzers.selected(env, plan.get("sourceFormat"))
    versions = {"otk": __version__, "git": gitdiff.git(repo, "--version").strip()}
    platform = Path(env["platform"]) if env.get("platform") else find_platform()
    versions["platform"] = platform_version(platform) if platform else None
    if modes["analyzers"] != "off":
        for name in names:
            exe = analyzers.find(name, env)
            versions[name] = tool_version(exe) if exe else None
    flags = ("strict_ci", "designer", "static_only", "fast", "all_scenarios")
    meta = {"base": plan["baseSha"], "snapshot": plan["headSha"], "source": plan["source"],
            "mode": "staged" if opts.staged else "worktree" if opts.worktree else "revision",
            "profile": {"checks": modes, "analyzers": names, "contexts": env["contexts"],
                        "requiredContexts": env.get("requiredContexts", []),
                        "ordinaryApplication": env["ordinaryApplication"],
                        **{k: getattr(opts, k) for k in flags}},
            "versions": versions}
    entries = []
    files = {"metadata.json": json.dumps(meta, ensure_ascii=False, indent=2).encode()}
    for name in ("otk.json", "summary.json", "summary.md"):
        files[name] = (run_dir / name).read_bytes()
    for name, data in files.items():
        oid = _write(repo, "hash-object", "-w", "--stdin", data=data)
        entries.append(f"100644 blob {oid}\t{name}\n")
    tree = _write(repo, "mktree", data="".join(entries).encode())
    parents = []
    for oid in dict.fromkeys((meta["snapshot"], meta["base"])):
        parents.extend(("-p", oid))
    record = _write(repo, "-c", "user.name=otk", "-c", "user.email=otk@otk.invalid",
                    "commit-tree", tree, *parents, "-m", "OTK verification")
    ref = f"{PREFIX}{time.time_ns():019d}-{uuid.uuid4().hex}"
    gitdiff.git(repo, "update-ref", ref, record, "0" * len(record))
    return ref
