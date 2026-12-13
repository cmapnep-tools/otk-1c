"""Verify the unpacked ordinary form sources against the 1C container loaded by Designer."""
import re
import struct
from pathlib import Path

from ..errors import InfraError

_END = 0x7FFFFFFF
_HEADER = re.compile(rb"\r\n([0-9a-fA-F]{8}) ([0-9a-fA-F]{8}) ([0-9a-fA-F]{8}) \r\n")


def _block(data, offset, *, padded=False):
    remaining = None
    chunks = []
    visited = set()
    while offset != _END:
        match = _HEADER.match(data, offset)
        if not match or offset in visited:
            raise ValueError("invalid container page")
        visited.add(offset)
        length, capacity, offset = (int(value, 16) for value in match.groups())
        if remaining is None:
            remaining = length
            if length > len(data):
                raise ValueError("invalid block length")
        take = min(capacity, remaining)
        start = match.end()
        if start + take > len(data):
            raise ValueError("truncated container")
        chunks.append(data[start:start + take])
        remaining -= take
        if not remaining:
            if padded and offset == _END and capacity > take:
                padding = data[start + take:start + capacity]
                if len(padding) == capacity - take and not any(padding):
                    chunks.append(padding)
            return b"".join(chunks)
    raise ValueError("missing container page")


def _entries(data):
    if data[:4] != struct.pack("<I", _END):
        raise ValueError("unsupported container")
    entries = {}
    for header, body, marker in struct.iter_unpack("<III", _block(data, 16)):
        if marker != _END:
            raise ValueError("invalid directory")
        name = _block(data, header)[20:].decode("utf-16-le").rstrip("\0").casefold()
        if name in entries:
            raise ValueError("duplicate entry")
        entries[name] = body
    return entries


def verify(ext):
    shadow = ext / "Form"
    if not shadow.is_dir():
        return
    if (ext / "Form.xml").is_file() and not (ext / "Form.bin").exists() and not (shadow / "form").exists():
        return
    try:
        data = (ext / "Form.bin").read_bytes()
        entries = _entries(data)
        for file in shadow.iterdir():
            key = file.name.casefold()
            if key == "module.bsl":
                key = "module"
            if not file.is_file() or key not in entries:
                raise ValueError(f"неизвестный компонент {file.name}")
            unpacked = file.read_bytes()
            if unpacked != _block(data, entries[key]) and unpacked != _block(data, entries[key], padded=True):
                raise ValueError(f"не совпадает {file.name}")
    except (OSError, ValueError, struct.error) as exc:
        raise InfraError(f"Не подтверждено содержимое {ext / 'Form.bin'} ({exc}). Пересоберите обычную форму.") from exc


def validate_load(dump, contents):
    if contents is None:
        dirs = {p.parent for p in Path(dump).glob("**/Ext/Form") if p.is_dir()}
    else:
        dirs = {Path(dump, path).parent for path in contents}
    for ext in sorted(dirs):
        verify(ext)
