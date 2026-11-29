"""Content-bound external configuration used throughout one gate."""
import hashlib
import os
import stat
import tempfile
from pathlib import Path

from ..errors import InfraError


def check_output(root, *paths):
    if root is None:
        return
    parent = root.resolve()
    if any(path.resolve().is_relative_to(parent) for path in paths):
        raise InfraError("Каталог прогона и environment.runDir должны быть вне выгрузки parent",
                         code="config-invalid")


def _raise(error):
    raise error


def _digest(root, dest=None):
    manifest = hashlib.sha256()
    for directory, dirs, names in os.walk(root, onerror=_raise):
        dirs.sort()
        for name in sorted(dirs + names):
            p = Path(directory) / name
            rel = p.relative_to(root)
            attrs = p.lstat()
            reparse = getattr(attrs, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            if stat.S_ISLNK(attrs.st_mode) or reparse:
                raise OSError(f"parent: unsupported link {rel}")
            manifest.update(os.fsencode(rel.as_posix()) + b"\0")
            target = dest / rel if dest else None
            if stat.S_ISDIR(attrs.st_mode):
                manifest.update(b"D")
                if target:
                    target.mkdir()
            elif stat.S_ISREG(attrs.st_mode):
                digest = hashlib.sha256()
                with p.open("rb") as source:
                    if target:
                        with target.open("xb") as output:
                            for block in iter(lambda: source.read(1048576), b""):
                                output.write(block)
                                digest.update(block)
                    else:
                        for block in iter(lambda: source.read(1048576), b""):
                            digest.update(block)
                manifest.update(b"F" + digest.digest())
            else:
                raise OSError(f"parent: unsupported input {rel}")
    return manifest.hexdigest()


def capture(root, leases):
    try:
        mirror = Path(leases.enter_context(tempfile.TemporaryDirectory(prefix="otk-parent-")))
        if mirror.resolve().is_relative_to(root.resolve()):
            raise OSError("temporary directory inside parent")
        return mirror, _digest(root, mirror)
    except OSError as exc:
        raise InfraError(f"Ошибка снимка parent: {exc}", code="input-changed") from exc


def matches(root, expected):
    try:
        return _digest(root) == expected
    except OSError:
        return False
