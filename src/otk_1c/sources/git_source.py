import os
import re
import subprocess
from functools import cache
from pathlib import Path, PurePosixPath
from types import MappingProxyType

from .. import cancellation
from . import gitdiff, layout, workspace


class GitSource:
    """Immutable ordinary files of a Git subtree. Links use the filesystem implementation."""

    @classmethod
    def open(cls, repo, sha, source, run_dir):
        if not re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", sha):
            return None
        if (run_dir / "trees").exists() or gitdiff.git(repo, "replace", "-l").strip():
            return None
        parts = PurePosixPath(source)
        if Path(source).anchor or ".." in parts.parts or parts.as_posix() != source:
            return None
        ref = f"{sha}:{'' if source == '.' else source}"
        oid = gitdiff.git(repo, "rev-parse", "--verify", "-q", ref, check=False).strip()
        if not oid or gitdiff.git(repo, "cat-file", "-t", oid).strip() != "tree":
            return None
        # A lease covers just this run. Share metadata, never the cat-file stream.
        admission = workspace.verified_checkout.get()
        if admission is not None and admission.key == (repo, sha, source, run_dir):
            shared = getattr(admission, "source", None)
            if isinstance(shared, cls) and shared.repo == repo and shared.oid == oid:
                reader = cls.__new__(cls)
                reader.repo, reader.oid = repo, oid
                reader.files, reader.folded = shared.files, shared.folded
                reader.executables = shared.executables
                reader.process = None
                reader._reads = 0
                return reader
        entries = workspace._tree_entries(["git", "--no-replace-objects", "-C", str(repo)], oid, [])
        if any(kind not in (b"blob", b"tree") or mode == b"120000" for _, mode, kind, _ in entries):
            return None
        if os.name == "nt":
            workspace._reject_windows_path_collisions(entries, None)
        # Cache only exact components for this tree, never paths across runs.
        reserved = cache(workspace._reserved_windows_name)
        files = {}
        for name, _, kind, blob in entries:
            path = Path(name)
            if path.anchor or path.as_posix() != name or ".." in path.parts or (
                os.name == "nt" and any(reserved(p) for p in path.parts)
            ):
                return None
            if kind == b"blob":
                files[name] = blob
        result = cls(repo, oid, files)
        result.executables = frozenset(name for name, mode, _, _ in entries if mode == b"100755")
        return result

    def __init__(self, repo, oid, files):
        self.repo, self.oid, self.files = repo, oid, files
        self.folded = {}
        if os.name == "nt":
            for name in files:
                self.folded.setdefault(name.casefold(), []).append(name)
        self.files = MappingProxyType(files)
        self.folded = MappingProxyType({k: tuple(v) for k, v in self.folded.items()})
        self.process = None
        self._reads = 0

    def modules(self):
        for name in self.files:
            if Path(name).match("*.bsl"):
                yield name, self.read(name)

    def read(self, rel):
        if self._reads % 64 == 0:
            cancellation.checkpoint()
        self._reads += 1
        path = Path(rel)
        if path.anchor or ".." in path.parts:
            raise gitdiff.GitError(f"invalid revision path: {rel}")
        name = path.as_posix()
        oid = self.files.get(name)
        if oid is None:
            for candidate in self.folded.get(name.casefold(), []):
                if workspace._same_part(name, candidate):
                    oid = self.files[candidate]
                    break
        if oid is None:
            return None
        if self.process is None:
            cmd = ["git", "--no-replace-objects", "-C", str(self.repo), "cat-file", "--batch"]
            self.process = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=gitdiff.repo_env())
        proc = self.process
        proc.stdin.write(oid + b"\n")
        proc.stdin.flush()
        head = proc.stdout.readline().split()
        if len(head) != 3 or head[:2] != [oid, b"blob"] or not head[2].isdigit():
            raise gitdiff.GitError("invalid Git blob response")
        data = proc.stdout.read(int(head[2]))
        if len(data) != int(head[2]) or proc.stdout.read(1) != b"\n":
            raise gitdiff.GitError("incomplete Git blob")
        return layout.decode(data)

    def close(self):
        proc, self.process = self.process, None
        if proc is None:
            return
        try:
            proc.stdin.close()
        finally:
            try:
                proc.stdout.close()
            finally:
                proc.wait()
