"""Opt-in, project-reviewed query packets. Keep partial proofs out of the success path."""
import hashlib
import json
import re
from pathlib import PurePosixPath


def digest(value):
    data = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def inputs(pending, dependencies, read):
    paths = {q["module"] for q in pending}
    if not isinstance(dependencies, list):
        raise ValueError("dependencies must be a list")
    for name in dependencies:
        if not isinstance(name, str) or "\\" in name or ":" in name or not name:
            raise ValueError("invalid dependency")
        path = PurePosixPath(name)
        if path.is_absolute() or ".." in path.parts or path.as_posix() != name or not name.endswith((".bsl", ".xml")):
            raise ValueError("unsafe dependency")
        paths.add(name)
    modules = {}
    for path in sorted(paths):
        text = read(path)
        if not text:
            raise ValueError(f"missing source: {path}")
        modules[path] = text.removeprefix("\ufeff").replace("\r\n", "\n")
    return {"version": 2, "queries": pending, "modules": modules}


def fingerprint(payload, cases):
    """Bind the reviewed inventory to source, dependencies, origins and the exact packet bytes."""
    sources = {key: digest(value) for key, value in payload["modules"].items()}
    inventory = [(q["id"], q["module"], q["line"], digest(q["text"])) for q in payload["queries"]]
    return digest([payload["version"], sources, inventory, cases])


def _packet(case, known, number, name):
    if not isinstance(case, dict):
        raise ValueError("case must be an object")
    text, label, origins = (case.get(key) for key in ("text", "name", "origins"))
    if not isinstance(label, str) or not re.fullmatch(r"[\w.-]{1,120}", label):
        raise ValueError("invalid case name")
    if not isinstance(text, str) or not text.strip() or "<?>" in text or "\x00" in text:
        raise ValueError(f"incomplete packet: {label}")
    if not isinstance(origins, list) or not origins or not all(isinstance(k, str) and k in known for k in origins):
        raise ValueError(f"invalid origins: {label}")
    if len(set(origins)) != len(origins) or len({known[k]["module"] for k in origins}) != 1:
        raise ValueError(f"ambiguous origins: {label}")
    first = known[origins[0]]
    return {"id": f"q{number}", "module": first["module"], "line": first["line"],
            "text": text, "complete": True, "variant": label, "variantResolver": name,
            "originQueries": [{"id": key, "line": known[key]["line"]} for key in origins]}


def expand(plan, payload, answer, resolver):
    """Atomic replacement. Any missing, extra or changed case invalidates the whole inventory."""
    if not isinstance(answer, dict) or answer.get("version") != 2:
        raise ValueError("expected query case protocol 2")
    cases = answer.get("cases")
    if not isinstance(cases, list) or not 0 < len(cases) <= 4096:
        raise ValueError("invalid case count")
    known = {q["id"]: q for q in payload["queries"]}
    start = len(plan["queries"]) + 1
    packets = [_packet(case, known, start + i, resolver["name"]) for i, case in enumerate(cases)]
    if len({p["variant"] for p in packets}) != len(packets):
        raise ValueError("duplicate case name")
    if {o["id"] for p in packets for o in p["originQueries"]} != set(known):
        raise ValueError("missing query origin")
    if fingerprint(payload, cases) != resolver.get("inventorySha256"):
        raise ValueError("source or query case inventory differs from reviewed snapshot")
    retained = [q for q in plan["queries"] if q["id"] not in known]
    if len({q["id"] for q in retained + packets}) != len(retained) + len(packets):
        raise ValueError("duplicate query id")
    plan["queries"] = retained + packets
    return len(packets)


def outcomes(plan, run, *, include_plain=False):
    """Match one platform result per packet, including YAxUnit success rows keyed by owner."""
    results = {}
    for row in (run or {}).get("results", []):
        if row.get("kind") == "query":
            key = row.get("query") or (row.get("owner") if row.get("executor") == "yaxunit" else None)
            results.setdefault(key, []).append(row)
    for q in plan.get("queries", []):
        if not q.get("variant") and not (include_plain and q.get("complete")):
            continue
        rows = results.get(q["id"], [])
        outcome = None
        if len(rows) == 1 and rows[0].get("module") == q["module"] and rows[0].get("context") == "Server":
            row = rows[0]
            if row.get("executor") in {"com", "yaxunit"} and row.get("owner") == q["id"]:
                outcome = row.get("outcome")
        yield q, outcome


def evidence(plan, run):
    origins, failed = set(), set()
    planned = passed = 0
    for q, outcome in outcomes(plan, run):
        planned += 1
        passed += int(outcome == "ok")
        ids = {item["id"] for item in q["originQueries"]}
        origins.update(ids)
        if outcome != "ok":
            failed.update(ids)
    if not planned:
        return {}
    return {"queryVariants": {"planned": planned, "passed": passed,
                              "origins": len(origins), "passedOrigins": len(origins - failed)}}


def missing(plan, run):
    """Successful probes and other packets cannot stand in for a required query."""
    required = plan.get("strictCI") and not plan.get("queryChecksDisabled")
    for q, outcome in outcomes(plan, run, include_plain=required):
        if outcome in {"ok", "compile-error", "skipped"}:
            continue
        target = f"вариант запроса {q['variant']}" if q.get("variant") else f"запрос {q['id']}"
        yield {"what": "запрос", "file": f"{plan['source']}/{q['module']}", "line": q["line"],
               "reason": f"не подтверждён {target}", "needs": None}
