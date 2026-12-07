"""Evidence from completed step artifacts, independent of the requested profile."""
from collections import Counter


def evidence(static, run):
    info = static.get("analyzerInfo") or {}
    analyzers = {}
    for name in ("bslls", "bsl-analyzer"):
        details = info.get(name) or {}
        paths = set(details.get("checkedModules", []))
        if paths:
            analyzers[name] = len(paths)
        elif name == "bsl-analyzer" and "checkedModules" not in details and details.get("modules") and not (
                details.get("error") or details.get("skipped")):
            analyzers[name] = details["modules"]
    api = static.get("apiInfo") or {}
    results = Counter((r.get("executor"), r.get("kind"), r.get("context"), r.get("outcome"))
                      for r in run.get("results", []))
    return {
        "staticInputs": len(set(static.get("checked", []))),
        "platformApiVersion": api.get("platform") if not (api.get("off") or api.get("skipped")) else None,
        "analyzerModules": analyzers,
        "executions": [{"executor": executor, "kind": kind, "context": context, "outcome": outcome, "count": count}
                       for (executor, kind, context, outcome), count in results.items()],
        "extCheckCoverage": [{"module": item["module"], "contexts": list(item.get("contexts") or [])}
                             for item in (run.get("extCheck") or {}).get("coverage", [])],
    }

def bslls_result(static):
    detail = static.get("analyzerInfo", {}).get("bslls", {})
    cache = detail.get("cache")
    return {
        "bsllsCache": cache if cache in ("hit", "miss") else (
            "unreported" if detail and not detail.get("skipped") else "not-run"),
        "bsllsModules": {key: detail.get(key, []) for key in ("checkedModules", "missingModules")},
    }


def bslls_gaps(plan, static):
    info = static.get("analyzerInfo", {})
    detail = info.get("bslls", {})
    missing = set(detail.get("missingModules", []))
    if plan.get("requireBslls") or (plan.get("strictCI") and "bslls" in info):
        expected = {m["path"] for m in plan["modules"] if m.get("reason") == "changed"}
        missing.update(expected.difference(detail.get("checkedModules", [])))
    return [{"what": "BSL LS", "file": f"{plan['source']}/{path}",
             "reason": "Нет подтверждения проверки модуля BSL LS", "reasonCode": "other"}
            for path in sorted(missing)]


def bsla_gaps(plan, static):
    info = static.get("analyzerInfo", {})
    detail = info.get("bsl-analyzer", {})
    missing = set(detail.get("missingModules", []))
    if plan.get("strictCI") and "bsl-analyzer" in info and info.get("format") != "edt":
        expected = {m["path"] for m in plan["modules"] if m.get("reason") == "changed"}
        missing.update(expected.difference(detail.get("checkedModules", [])))
    return [{"what": "bsl-analyzer", "file": f"{plan['source']}/{path}",
             "reason": "Нет подтверждения проверки модуля bsl-analyzer", "reasonCode": "other"}
            for path in sorted(missing)]
