"""NTFS checkout scan. Query authoritative metadata, never link counts from directory listings."""
import ctypes as c
import hashlib
import os
import stat
import struct
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from ctypes import wintypes as w

from .. import cancellation

# WinDLL объявлен только для Windows, а mypy проверяет модуль и на других платформах:
# сам модуль импортируется лишь при os.name == "nt".
_windll = vars(c)["WinDLL"]
_kernel = _windll("kernel32", use_last_error=True)
_query = getattr(_windll("ntdll"), "NtQueryInformationByName", None)
if _query:
    _query.argtypes = [c.c_void_p, c.c_void_p, c.c_void_p, w.ULONG, w.ULONG]
    _query.restype = w.LONG
_notify = _kernel.FindFirstChangeNotificationW
_notify.argtypes = [w.LPCWSTR, w.BOOL, w.DWORD]
_notify.restype = w.HANDLE
_wait = _kernel.WaitForSingleObject
_wait.argtypes = [w.HANDLE, w.DWORD]
_close = _kernel.FindCloseChangeNotification
_close.argtypes = [w.HANDLE]


class _Name(c.Structure):
    _fields_ = [("length", w.USHORT), ("capacity", w.USHORT), ("value", w.LPWSTR)]


class _Object(c.Structure):
    _fields_ = [("size", w.ULONG), ("root", w.HANDLE), ("name", c.POINTER(_Name)),
                ("flags", w.ULONG), ("security", c.c_void_p), ("quality", c.c_void_p)]


class _Stat(c.Structure):
    _fields_ = [(key, c.c_ulonglong) for key in ("identity", "created", "accessed", "written",
                                                  "changed", "allocated", "size")]
    _fields_ += [(key, w.ULONG) for key in ("attributes", "tag", "links", "access")]


def device(root):
    """Restrict native paths to a local NTFS volume. Other filesystems use the portable scan."""
    if not _query or not root.is_absolute() or len(root.drive) != 2:
        return None
    buf = c.create_unicode_buffer(1024)
    if not _kernel.GetVolumeInformationW(root.anchor, None, 0, None, None, None, buf, len(buf)) or buf.value != "NTFS":
        return None
    if not _kernel.QueryDosDeviceW(root.drive, buf, len(buf)) or not buf.value.startswith("\\Device\\HarddiskVolume"):
        return None
    return buf.value


_WORKERS = 8
_THRESHOLD = 1024


def _scan(root, source, volume):
    top = root.lstat()
    if not stat.S_ISDIR(top.st_mode) or top.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        return None
    digest = hashlib.sha256(f"otk-ntfs-v2:{top.st_dev}:{top.st_ino}\0".encode())
    dirs = set()
    for rel in source.files:
        parent = rel.rpartition("/")[0]
        while parent and parent not in dirs:
            dirs.add(parent)
            parent = parent.rpartition("/")[0]
    remaining = set(source.files)
    pending = [(str(root), "")]
    if len(remaining) < _THRESHOLD or _WORKERS == 1:
        return digest.hexdigest() if _walk(volume, pending, dirs, remaining, digest.update) else None

    # Only descend into verified directories. Keep the original depth-first digest order.
    if not _walk(volume, pending, dirs, remaining, digest.update, root_only=True):
        return None
    groups = {prefix: (set(), set()) for _, prefix in pending}
    for index, paths in enumerate((dirs, remaining)):
        for path in paths:
            group = groups.get(path.partition("/")[0] + "/")
            if group is None:
                return None
            group[index].add(path)
    if not _hash_branches(volume, pending, groups, digest):
        return None
    return digest.hexdigest()


def _hash_branches(volume, pending, groups, digest):
    # Bound queued jobs and buffered records even for a very wide tree.
    jobs = deque()
    with ThreadPoolExecutor(max_workers=_WORKERS) as pool:
        while pending or jobs:
            cancellation.checkpoint()
            while pending and len(jobs) < 2 * _WORKERS:
                item = pending.pop()
                jobs.append(pool.submit(copy_context().run, _branch, volume, item, *groups.pop(item[1])))
            block = jobs.popleft().result()
            if block is None:
                return False
            digest.update(block)
    return True


def _branch(volume, item, dirs, remaining):
    block = bytearray()
    return block if _walk(volume, [item], dirs, remaining, block.extend) else None


def _walk(volume, pending, dirs, remaining, update, *, root_only=False):
    # FILE_STAT_INFORMATION (68) includes ChangeTime, FileId and NumberOfLinks in one lookup.
    name = _Name()
    obj = _Object(c.sizeof(_Object), None, c.pointer(name), 0x1000, None, None)  # OBJ_DONT_REPARSE
    status = (c.c_size_t * 2)()
    info = _Stat()
    args = c.byref(obj), c.byref(status), c.byref(info), c.sizeof(info), 68
    scanned = 0
    while pending:
        if scanned % 64 == 0:
            cancellation.checkpoint()
        scanned += 1
        path, prefix = pending.pop()
        with os.scandir(path) as listing:
            entries = sorted(listing, key=lambda e: e.name)
        for entry in entries:
            rel = prefix + entry.name
            full = volume + entry.path[2:]
            size = len(full.encode("utf-16-le"))
            if size > 65532:
                return None
            name.value = full
            name.length, name.capacity = size, size + 2
            if _query(*args) != 0 or status[1] != c.sizeof(info):
                return None
            if info.tag or info.attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT or not info.identity or not info.changed:
                return None
            if info.attributes & stat.FILE_ATTRIBUTE_DIRECTORY:
                if rel not in dirs:
                    return None
                dirs.remove(rel)
                pending.append((entry.path, rel + "/"))
            elif rel in remaining and info.links == 1 and not info.attributes & stat.FILE_ATTRIBUTE_DEVICE:
                remaining.remove(rel)
            else:
                return None
            update(rel.encode() + b"\0")
            update(struct.pack("<QQQQI", info.identity, info.size, info.written, info.changed, info.attributes))
        if root_only:
            return True
    return not dirs and not remaining


def _file_time():
    # Match the coarse system clock used by NTFS, not the precise wall clock.
    value = c.c_ulonglong()
    _kernel.GetSystemTimeAsFileTime(c.byref(value))
    return value.value


def _watch_state(watch, started):
    # A same-size rewrite can restore mtime and still have the original ChangeTime
    # within one clock tick. Keep the watch armed until that tick has expired.
    deadline = time.monotonic() + 0.25
    while True:
        now = _file_time()
        if now > started:
            return _wait(watch, 0)
        if now < started or time.monotonic() >= deadline:
            return -1
        cancellation.checkpoint()
        state = _wait(watch, 1)
        if state != 258:
            return state


def scan(root, source, volume, *, initial=False):
    # Catch writes behind the cursor, including additions to directories already enumerated.
    watch = _notify(str(root), True, 0x15f)  # names, attributes, size, write, creation and security
    if watch == c.c_void_p(-1).value:
        return None
    try:
        started = _file_time()
        result = _scan(root, source, volume)
        state = _watch_state(watch, started)
        if state == 258:  # WAIT_TIMEOUT
            return result
        # Enumerating a freshly populated subtree can emit a deferred last-write notification.
        # Only before admission, require a second identical scan with a fresh, quiet watch.
        if initial and result and state == 0 and scan(root, source, volume) == result:
            return result
        return None
    finally:
        _close(watch)
