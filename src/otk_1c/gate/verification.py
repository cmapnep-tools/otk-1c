"""Evidence from completed step artifacts, independent of the requested profile."""
from collections import Counter


def evidence(static, run):
    info = static.get("analyzerInfo") or {}
    analyzers = {}
    for name in ("bslls", "bsl-analyzer"):
        details = info.get(name) or {}
        if name == "bslls":
            paths = set(details.get("checkedModules", []))
            if paths:
                analyzers[name] = len(paths)
            continue
        if details.get("modules") and not (details.get("error") or details.get("skipped")):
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
