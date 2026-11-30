"""Nonblocking OS file lock shared by databases and checkout leases."""
import errno
import os

from .errors import InfraError


def try_lock(f):
    windows = os.name == "nt"
    try:
        if windows:
            import msvcrt
            f.seek(0)
    except OSError as exc:
        raise InfraError(f"Не удалось установить файловую блокировку {f.name}: {exc}") from exc
    try:
        if windows:
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        contention = (errno.EACCES,) if windows else (errno.EAGAIN, errno.EWOULDBLOCK)
        if exc.errno in contention:
            return False
        raise InfraError(f"Не удалось установить файловую блокировку {f.name}: {exc}") from exc
    return True
