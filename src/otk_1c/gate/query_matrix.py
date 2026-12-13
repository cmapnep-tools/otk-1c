"""Protocol 3. Rebind reviewed query packets to the current snapshot by method and fragment.

A matrix is data from the trusted project policy, never a cached validation result.
Each selected packet must still pass the platform. No line or plan id is persisted.
"""
import gzip
import hashlib
import io
import json
import re
import zlib
from pathlib import Path

from ..sources import bsl
from . import query_cases

_LIMIT = 64 * 1024 * 1024
_TOKEN = re.compile(r"\w+|<>|>=|<=|[^\s]")


def method_key(module, name):
    """Retain code, outer compilation conditions, exact dates and decoded string values."""
    matches = [m for m in module.methods if m.name.casefold() == name.casefold()]
    if len(matches) != 1:
        raise ValueError(f"expected exactly one method {name}, found {len(matches)}")
    method = matches[0]
    offsets = [0, 0] + [m.end() for m in re.finditer("\n", module.text)] + [len(module.text)]
    begin, end = offsets[method.start], offsets[method.end + 1]
    literals = {item.start: item for item in module.literals if begin <= item.start < end}
    tokens = []
    skip = begin
    for match in _TOKEN.finditer(module.sanitized, begin, end):
        pos = match.start()
        if pos < skip:
            continue
        if pos in literals:
            literal = literals[pos]
            skip = literal.end
            if skip > end or module.text[skip - 1] != '"':
                raise ValueError(f"unclosed string in {name}")
            tokens.append(["string", literal.value])
        elif match[0] == "'":
            skip = module.text.index("'", pos + 1, end) + 1
            tokens.append(["date", module.text[pos:skip]])
        else:
            tokens.append(match[0])
    conditions = [_TOKEN.findall(c) for c in module.conditions[method.header]]
    return query_cases.digest([conditions, tokens])


def _read(rule):
    path = Path(rule["matrix"])
    if not path.is_absolute() or not rule.get("name"):
        raise ValueError("expected a named matrix with an absolute path")
    with path.open("rb") as stream:
        data = stream.read(_LIMIT + 1)
    if len(data) > _LIMIT or hashlib.sha256(data).hexdigest() != rule["inventorySha256"]:
        raise ValueError("matrix checksum mismatch")
    with gzip.GzipFile(fileobj=io.BytesIO(data)) as stream:
        raw = stream.read(_LIMIT + 1)
    if len(raw) > _LIMIT:
        raise ValueError("matrix is too large")
    matrix = json.loads(raw)
    if matrix["version"] != 3 or not isinstance(matrix["groups"], list) or not matrix["groups"]:
        raise ValueError("expected query matrix version 3")
    return matrix["groups"]


class _Snapshot:
    def __init__(self, read):
        self.read = read
        self.sources = {}
        self.keys = {}

    def source(self, path):
        if path not in self.sources:
            text = query_cases.inputs([], [path], self.read)["modules"][path]
            self.sources[path] = bsl.parse(text) if path.endswith(".bsl") else text
        return self.sources[path]

    def check(self, group):
        owner = group["module"], group["method"]
        watched = set()
        for guard in group["guards"]:
            path, method = guard["path"], guard.get("method")
            key = path, method
            if key in watched or bool(method) != path.endswith(".bsl"):
                raise ValueError(f"invalid dependency {path} {method}")
            watched.add(key)
            if key not in self.keys:
                source = self.source(path)
                self.keys[key] = method_key(source, method) if method else query_cases.digest(source)
            if self.keys[key] != guard["digest"]:
                raise ValueError(f"изменена зависимость {path} {method or ''}".strip())
        if owner not in watched or not owner[1]:
            raise ValueError("missing guard for query builder")


def _bind(group, pending, module, touched):
    name = group["method"].casefold()
    found = {}
    for q in pending:
        if q["module"] != group["module"]:
            continue
        owner = module.method_at(q["line"])
        if owner and owner.name.casefold() == name:
            key = query_cases.digest(q["text"])
            if key in found:
                raise ValueError("ambiguous fragment")
            found[key] = q
    if not found and (group["module"], name) not in touched:
        return {}
    origins = [o for case in group["cases"] for o in case["origins"]]
    if not origins or set(origins) != set(found):
        raise ValueError("изменён или неполон набор фрагментов")
    return found


def _packets(group, found, start, resolver):
    known = {q["id"]: q for q in found.values()}
    packets = []
    for case in group["cases"]:
        bound = dict(case, origins=[found[key]["id"] for key in case["origins"]])
        packets.append(query_cases._packet(bound, known, start + len(packets), resolver))
    return packets


def _expand(plan, pending, read, rule):
    groups = _read(rule)
    snapshot = _Snapshot(read)
    touched = {(m["path"], method["name"].casefold())
               for m in plan.get("modules", []) for method in m.get("changedMethods", [])}
    start = 1 + max((int(q["id"][1:]) for q in plan["queries"] if re.fullmatch(r"q\d+", q["id"])), default=0)
    packets, gaps = [], []
    replaced, owners = set(), set()
    for group in groups:
        path, name = group["module"], group["method"]
        owner = path, name.casefold()
        if owner in owners or not 0 < len(group["cases"]) <= 4096:
            raise ValueError("invalid query group")
        owners.add(owner)
        try:
            snapshot.check(group)
            found = _bind(group, pending, snapshot.source(path), touched)
            if found:
                packets.extend(_packets(group, found, start + len(packets), rule["name"]))
                replaced.update(q["id"] for q in found.values())
        except (ValueError, OSError) as exc:
            gaps.append(f"{path} / {name}: {exc}")
    if len({p["variant"] for p in packets}) != len(packets):
        raise ValueError("duplicate variant")
    if len({q["id"] for q in plan["queries"]}) != len(plan["queries"]):
        raise ValueError("duplicate query id")
    plan["queries"] = [q for q in plan["queries"] if q["id"] not in replaced] + packets
    return gaps


def resolve(plan, pending, read, rules):
    """Check guards even when a deletion or dependency-only change left no pending query."""
    try:
        if len(rules) != 1 or rules[0].get("protocol") != 3:
            raise ValueError("a query matrix cannot be combined with other resolvers")
        gaps = _expand(plan, pending, read, rules[0])
    except (KeyError, ValueError, TypeError, OSError, EOFError, AttributeError, zlib.error) as exc:
        gaps = [str(exc)]
    if gaps:
        plan["queryMatrixGaps"] = gaps
    return [f"Требуется пересмотр матрицы запросов: {gap}" for gap in gaps]
