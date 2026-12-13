"""Conditional estimates of total profile time. Never consult future cache results."""
import json
import math
import statistics

LABELS = {"cold": "холодный", "warm": "тёплый", "mixed": "частичный кеш", "plain": "без кешируемых проверок"}


def observed(tools, artifact, plan_id, run_dir=None):
    """Cache provenance is evidence only for the plan that produced it."""
    if not tools:
        return "plain"
    if not plan_id or artifact.get("plan") != plan_id:
        return "unknown"
    states = set()
    for name in tools:
        if name == "extcheck":
            # Only this run's private evidence is admissible, never another checkout's logs.
            if run_dir is None:
                return "unknown"
            try:
                evidence = json.loads((run_dir / "extcheck-evidence.json").read_text("utf8"))
            except (OSError, ValueError, RecursionError):
                return "unknown"
            if (not isinstance(evidence, dict) or evidence.get("complete") is not True
                    or evidence.get("cache") not in ("hit", "miss")):
                return "unknown"
            states.add(evidence["cache"])
            continue
        info = artifact.get("analyzerInfo", {}).get(name) or {}
        if not info.get("checkedModules") or info.get("error") or info.get("missingModules"):
            return "unknown"
        sides = info.get("cacheSides")
        if sides:
            if not isinstance(sides, dict) or "after" not in sides or set(sides) - {"before", "after"}:
                return "unknown"
            values = list(sides.values())
        else:
            values = [info.get("cache")]
        if any(v not in ("hit", "miss") for v in values):
            return "unknown"
        states.update(values)
    return "mixed" if len(states) > 1 else ("warm" if "hit" in states else "cold")


def _sample(times):
    size = len(times)
    if not size:
        return {"samples": 0, "confidence": "unknown"}
    return {"samples": size, "confidence": "limited" if size < 3 else "measured",
            "seconds": statistics.median(times), "minSeconds": min(times), "maxSeconds": max(times)}


def estimate(root, workload, tools, mode, observations):
    groups = {k: [] for k in (("cold", "warm", "mixed") if tools else ("plain",))}
    for path in root.glob("r*/profile-result.json"):
        try:
            row = json.loads(path.read_text("utf8"))
            if not isinstance(row, dict) or row.get("workload") != workload or row.get("executionMode") != mode:
                continue
            value = row.get("seconds")
            state = row.get("cacheState")
            if (type(row.get("code")) is int and row["code"] == 0 and isinstance(state, str) and state in groups
                    and type(value) in (float, int) and math.isfinite(value) and value > 0):
                groups[state].append(value)
        except (OSError, ValueError, OverflowError, RecursionError):
            continue
    cases = {key: _sample(values) for key, values in groups.items()}
    count = sum(len(v) for v in groups.values())
    result = {"mode": mode, "source": "local-runs" if count else "unknown",
              "samples": count, "scenarios": cases}
    if not tools:
        result.update(cases["plain"])
    if observations:
        # Free-form operator conditions are not machine-readable provenance.
        result["observations"] = observations
    return result


def describe(estimate):
    parts = []
    for key, case in estimate["scenarios"].items():
        if not case["samples"]:
            if key == "mixed":
                continue
            detail = "нет истории"
        else:
            detail = f"{case['seconds']:.1f} с"
            if case["samples"] > 1:
                detail += f" [{case['minSeconds']:.1f}–{case['maxSeconds']:.1f}]"
            detail += f" (n={case['samples']}" + (", мало данных)" if case["confidence"] == "limited" else ")")
        parts.append(f"{LABELS[key]} — {detail}")
    return ("CI" if estimate["mode"] == "ci" else "локально") + ", " + ", ".join(parts)
