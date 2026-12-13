"""Admission of an explicitly single-writer checkout; Git blobs remain the reference."""
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import copy_context
from pathlib import Path

from .. import cancellation
from . import gitdiff
from .git_source import GitSource


def _git_bytes(repo, *args, env=None, data=b"", allow_no_match=False):
    proc = subprocess.run(["git", "--no-replace-objects", "-C", str(repo), *args],
                          capture_output=True, input=data, env=gitdiff.repo_env(env))
    if proc.returncode and not (allow_no_match and proc.returncode == 1):
        raise gitdiff.GitError(proc.stderr.decode("utf-8", "replace").strip())
    return proc.stdout


def _git(repo, *args, env=None, data=b""):
    return _git_bytes(repo, *args, env=env, data=data).strip().decode("ascii")


def _check_working_inputs(repo, paths, env):
    if paths:
        attrs = _git_bytes(repo, "check-attr", "--stdin", "-z", "filter", "working-tree-encoding", "ident",
                           data=paths, env=env).removesuffix(b"\0").split(b"\0")
        filter_paths = {}
        for path, attr, value in zip(attrs[::3], attrs[1::3], attrs[2::3], strict=True):
            if value not in (b"unspecified", b"unset"):
                raise gitdiff.GitError(f"{os.fsdecode(path)}: unsupported Git attribute {os.fsdecode(attr)}")
            if attr == b"filter":
                filter_paths.setdefault(value, []).append(path)
        if filter_paths:
            # check-attr prints these state names for literal values as well.
            # Query only driver keys that can affect conversion into the index.
            config_env = env.copy()
            config_env.pop("GIT_CONFIG", None)
            drivers = "|".join(value.decode("ascii") for value in sorted(filter_paths))
            keys = _git_bytes(repo, "config", "--null", "--name-only", "--get-regexp",
                              rf"^filter\.({drivers})\.(clean|process|required)$",
                              env=config_env, allow_no_match=True)
            configured = {key.split(b".")[1] for key in keys.split(b"\0") if key}
            if b"unset" in configured:
                path = os.fsdecode(filter_paths[b"unset"][0])
                raise gitdiff.GitError(f"{path}: unsupported Git attribute filter (unset)")
            if b"unspecified" in configured:
                data = b"\0".join(filter_paths[b"unspecified"]) + b"\0"
                # --all omits truly unspecified attributes, including !filter.
                listed = _git_bytes(repo, "check-attr", "--all", "--stdin", "-z", data=data, env=env)
                attrs = listed.removesuffix(b"\0").split(b"\0") if listed else []
                for path, attr, _value in zip(attrs[::3], attrs[1::3], attrs[2::3], strict=True):
                    if attr == b"filter":
                        raise gitdiff.GitError(f"{os.fsdecode(path)}: unsupported Git attribute filter")


def _index_entries(repo, env):
    listing = _git_bytes(repo, "ls-files", "-v", "--stage", "-z", env=env).removesuffix(b"\0")
    return [entry.split(b"\t", 1) for entry in listing.split(b"\0")] if listing else []


def index_tree(repo, selected=None):
    """Copy the caller's actual index, including its partially staged entries."""
    with tempfile.TemporaryDirectory() as tmp:
        private = Path(tmp) / "index"
        index_path = _git_bytes(repo, "rev-parse", "--path-format=absolute", "--git-path", "index")
        index = Path(os.fsdecode(index_path.removesuffix(b"\n")))
        if index.exists():
            # Git uses the index timestamp to detect same-tick worktree edits.
            shutil.copy2(index, private)
        env = gitdiff.repo_env()
        env["GIT_INDEX_FILE"] = str(private)
        if selected is not None:
            entries = _index_entries(repo, env)
            new_names = {os.fsencode(name) for name in selected}
            new_paths = b"".join(name + b"\0" for name in sorted(new_names))
            assumed = [name for meta, name in entries if meta[:1].islower()]
            skipped = [name for meta, name in entries if meta[:1].upper() == b"S"]
            if any(not os.path.lexists(repo / os.fsdecode(name)) for name in skipped):
                raise gitdiff.GitError("incomplete sparse checkout")
            present = []
            missing = []
            for meta, name in entries:
                try:
                    mode = (repo / os.fsdecode(name)).lstat().st_mode
                except (FileNotFoundError, NotADirectoryError):
                    missing.append(name)
                    continue
                if stat.S_ISDIR(mode) and meta[2:8] != b"160000":
                    missing.append(name)
                else:
                    present.append(name)
            tracked_paths = b"".join(name + b"\0" for name in present)
            _check_working_inputs(repo, tracked_paths + new_paths, env)
            for option, names in (("--no-assume-unchanged", assumed), ("--no-skip-worktree", skipped)):
                if names:
                    _git(repo, "update-index", option, "-z", "--stdin", env=env, data=b"\0".join(names) + b"\0")
            if missing:
                _git(repo, "update-index", "--force-remove", "-z", "--stdin", env=env,
                     data=b"\0".join(missing) + b"\0")
            if present or new_paths:
                sparse_checkout = _git(repo, "config", "--bool", "--default=false", "--get", "core.sparseCheckout",
                                       env=env) == "true"
                sparse_args = ("--sparse",) if sparse_checkout else ()
            if present:
                # After deletions the private index already defines the tracked set.
                # Renormalize rereads it without matching a pathspec for each entry.
                _git(repo, "add", *sparse_args, "--renormalize", "-u", env=env)
            if new_paths:
                for name in sorted(new_names):
                    _check_selected_file(repo, os.fsdecode(name))
                if new_names.intersection(present):
                    raise gitdiff.GitError("выбранный новый файл уже есть в индексе")
                _git(repo, "--literal-pathspecs", "add", *sparse_args, "--pathspec-from-file=-", "--pathspec-file-nul",
                     data=new_paths, env=env)
                updated = _index_entries(repo, env)
                if (new_names.union(present) != {name for _, name in updated}
                        or any(meta[2:8] not in (b"100644", b"100755") or meta[-1:] != b"0"
                               for meta, name in updated if name in new_names)):
                    raise gitdiff.GitError("частный индекс не соответствует выбранным новым файлам")
        # Git can refresh racily clean index entries when writing its cache tree.
        # The completed private index is already the input, so use an empty worktree.
        git_dir = os.fsdecode(_git_bytes(repo, "rev-parse", "--absolute-git-dir").removesuffix(b"\n"))
        empty_worktree = private.parent / "worktree"
        empty_worktree.mkdir()
        return _git(empty_worktree, f"--git-dir={git_dir}", f"--work-tree={empty_worktree}", "write-tree", env=env)


def snapshot(repo, tree, parent):
    return _git(repo, "-c", "user.name=otk", "-c", "user.email=otk@otk.invalid",
                "commit-tree", tree, *(("-p", parent) if parent else ()), "-m", "OTK input")


def _regular(st):
    return stat.S_ISREG(st.st_mode) and not getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT


def _directory(path, st=None):
    if st is None:
        st = path.lstat()
    return stat.S_ISDIR(st.st_mode) and not getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT


if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    # Windows st_ctime is creation time on supported Python releases.
    class _BasicInfo(ctypes.Structure):
        _fields_ = [(key, ctypes.c_longlong) for key in ("created", "accessed", "written", "changed")]
        _fields_.append(("attributes", wintypes.DWORD))

    _kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    _open = _kernel.CreateFileW
    _open.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                      wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    _open.restype = wintypes.HANDLE
    _info = _kernel.GetFileInformationByHandleEx
    _info.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    _close = _kernel.CloseHandle
    _close.argtypes = [wintypes.HANDLE]

    def change_token(path, st):
        # Open directories and inspect reparse points without following them.
        handle = _open(str(path), 0x80, 7, None, 3, 0x02000000 | 0x00200000, None)
        if handle == ctypes.c_void_p(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            info = _BasicInfo()
            if not _info(handle, 0, ctypes.byref(info), ctypes.sizeof(info)) or not info.changed:
                raise OSError("file change time unavailable")
            return info.changed
        finally:
            _close(handle)
else:
    def change_token(path, st):
        return st.st_ctime_ns


def _record(digest, name, path, st):
    fields = [name, st.st_dev, st.st_ino, st.st_mode, st.st_size, st.st_mtime_ns, change_token(path, st)]
    digest.update(json.dumps(fields, ensure_ascii=True).encode() + b"\n")


def _ancestry(root, tree, digest):
    if not root.is_relative_to(tree):
        return False
    ancestry = (root, *(path for path in root.parents if path.is_relative_to(tree)))
    for depth, path in enumerate(reversed(ancestry)):
        st = path.lstat()
        if not _directory(path, st):
            return False
        _record(digest, depth, path, st)
    return True


def _stamp(root, source, tree, *, initial=False):
    """Include directories (even empty ones), exact spelling, identity, mode and OS change time."""
    digest = hashlib.sha256()
    if not _ancestry(root, tree, digest):
        return None
    if sys.platform == "win32":
        from . import windows_stamp
        volume = windows_stamp.device(root)
        if volume:
            stamp = windows_stamp.scan(root, source, volume, initial=initial)
            if not stamp:
                return None
            digest.update(stamp.encode())
            return digest.hexdigest()
    return _portable_stamp(root, source, digest)


def _portable_stamp(root, source, digest):
    expected_dirs = set()
    for name in source.files:
        parent = name.rpartition("/")[0]
        while parent and parent not in expected_dirs:
            expected_dirs.add(parent)
            parent = parent.rpartition("/")[0]
    found = set()
    pending = [root]
    scanned = 0
    while pending:
        if scanned % 64 == 0:
            cancellation.checkpoint()
        scanned += 1
        parent = pending.pop()
        for path in sorted(parent.iterdir()):
            name = path.relative_to(root).as_posix()
            st = path.lstat()
            if name in expected_dirs and _directory(path, st):
                expected_dirs.remove(name)
                pending.append(path)
            elif name in source.files and _regular(st):
                if not st.st_ino or st.st_nlink != 1:
                    return None
                if os.name != "nt" and bool(st.st_mode & 0o111) != (name in source.executables):
                    return None
                found.add(name)
            else:
                return None
            _record(digest, name, path, st)
    return digest.hexdigest() if found == source.files.keys() and not expected_dirs else None


def _raw_matches(root, source):
    files = list(source.files.items())
    if os.name == "nt" and len(files) >= 512:
        # Bound outstanding reads and futures. A failed shard rejects the entire checkout.
        with ThreadPoolExecutor(max_workers=4) as pool:
            jobs = [pool.submit(copy_context().run, _match_blobs, root, files[i::4]) for i in range(4)]
            return all(job.result() for job in jobs)
    return _match_blobs(root, files)


def _match_blobs(root, files):
    for i, (name, oid) in enumerate(files):
        if i % 32 == 0:
            cancellation.checkpoint()
        with (root / name).open("rb") as stream:
            size = os.fstat(stream.fileno()).st_size
            digest = hashlib.new("sha1" if len(oid) == 40 else "sha256", usedforsecurity=False)
            digest.update(f"blob {size}\0".encode())
            while chunk := stream.read(1024 * 1024):
                digest.update(chunk)
        if digest.hexdigest().encode() != oid:
            return False
    return True


class Admission:
    def __init__(self, repo, sha, src, run_dir, source, stamp, *, tree=None):
        self.key = (repo, sha, src, run_dir)
        self.tree = repo if tree is None else tree
        self.root = self.tree / src
        self.source, self.stamp = source, stamp

    def stable(self):
        try:
            return _stamp(self.root, self.source, self.tree) == self.stamp
        except OSError:
            return False


@contextmanager
def phase(details, name):
    start = time.perf_counter()
    try:
        yield
    finally:
        details.setdefault("seconds", {})[name] = round(time.perf_counter() - start, 6)


def signature_reason(cached, oid, stamp):
    if cached is None:
        return "missing"
    if not re.fullmatch(rb"(?:[a-f0-9]{40}|[a-f0-9]{64}) [a-f0-9]{64}", cached):
        return "invalid"
    old_tree, old_stamp = cached.split(b" ")
    if old_tree != oid.encode():
        return "tree-and-stamp-changed" if old_stamp != stamp.encode() else "tree-changed"
    return "stamp-changed" if old_stamp != stamp.encode() else "hit"


def admit(repo, plan, run_dir, cache_dir, *, details=None):
    info = {} if details is None else details
    info["signature"] = "unchecked"

    def reject(reason):
        info["result"] = reason
        return None

    src = plan["source"]
    if src == "." or plan.get("sourceFormat") != "designer-xml" or plan.get("scenarioExtensions"):
        return reject("unsupported-plan")
    root = repo / src
    if not root.is_relative_to(repo):
        return reject("unsafe-source")
    try:
        if run_dir.resolve().is_relative_to(repo.resolve()):
            return reject("run-inside-repo")
        with phase(info, "gitTree"):
            source = GitSource.open(repo, plan["headSha"], src, run_dir)
        if source is None:
            return reject("tree-unavailable")
        info["files"] = len(source.files)
        with phase(info, "initialStamp"):
            stamp = _stamp(root, source, repo, initial=True)
        if stamp is None:
            return reject("unverified-layout")
        marker = cache_dir / "checkout-signature-v1"
        with phase(info, "readSignature"):
            if marker.resolve().is_relative_to(repo.resolve()):
                return reject("cache-inside-repo")
            signature = f"{source.oid} {stamp}".encode()
            try:
                with marker.open("rb") as stream:
                    cached = stream.read(130)  # longest valid record plus one byte
            except FileNotFoundError:
                cached = None
            info["signature"] = signature_reason(cached, source.oid, stamp)
        admitted = Admission(repo, plan["headSha"], src, run_dir, source, stamp)
        if cached != signature:
            with phase(info, "verifyBlobs"):
                if not _raw_matches(root, source):
                    return reject("blob-mismatch")
            with phase(info, "confirmStamp"):
                if not admitted.stable():
                    return reject("changed-during-admission")
            with phase(info, "publishSignature"):
                marker.parent.mkdir(parents=True, exist_ok=True)
                with tempfile.NamedTemporaryFile(dir=marker.parent, delete=False) as pending:
                    pending.write(signature)
                try:
                    os.replace(pending.name, marker)
                finally:
                    Path(pending.name).unlink(missing_ok=True)
        info["result"] = "admitted"
        return admitted
    except (OSError, gitdiff.GitError):
        return reject("io-or-git-error")


def _check_selected_file(repo, name):
    try:
        regular = _regular((repo / name).lstat())
    except (FileNotFoundError, NotADirectoryError) as exc:
        raise gitdiff.GitError(f"выбранный файл отсутствует: {name}") from exc
    if not regular:
        raise gitdiff.GitError(f"ожидается новый файл внутри источника: {name}")


def validate_selection(repo, scope, selected):
    others = set(_git_bytes(repo, "--literal-pathspecs", "ls-files", "--others", "--exclude-standard",
                            "-z", "--", scope).split(b"\0"))
    for name in selected:
        path = Path(name)
        if (path.anchor or ".." in path.parts or not path.is_relative_to(Path(scope))
                or name != path.as_posix()):
            raise gitdiff.GitError(f"ожидается новый файл внутри источника: {name}")
        _check_selected_file(repo, name)
        if (not (repo / path).resolve().is_relative_to((repo / scope).resolve())
                or os.fsencode(name) not in others):
            raise gitdiff.GitError(f"ожидается новый файл внутри источника: {name}")
