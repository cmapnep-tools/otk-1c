"""Critical diagnostics selected by a project, qualified as in the public report."""
import re

from .errors import InfraError


def record(plan, cfg):
    policy = cfg.get("policy", {})
    rules = policy.get("criticalRules", []) if isinstance(policy, dict) else None
    if not isinstance(rules, list) or any(not isinstance(r, str) or not re.fullmatch(
        r"(?:bslls|bsla):[A-Za-z][A-Za-z0-9_]*", r) for r in rules
    ):
        raise InfraError("policy.criticalRules: ожидается список bslls:Правило или bsla:Правило", code="config-invalid")
    if rules:
        plan["criticalRules"] = sorted(set(rules))


def missing(plan, info):
    if not any(m.get("reason") == "changed" for m in plan.get("modules", [])):
        return []
    return sorted(set(plan.get("criticalRules", [])) - set(info.get("checkedCriticalRules", [])))


def merge_origins(target, source):
    for rule, states in source.get("criticalOrigins", {}).items():
        origins = target.setdefault("criticalOrigins", {})
        origins[rule] = sorted(set(origins.get(rule, [])) | set(states))


def require_coverage(plan, info, infra):
    missed = missing(plan, info)
    if missed and not any(i.get("reasonCode") == "critical-rule-unchecked" for i in infra):
        infra.append({"message": "Не проверены критические правила: " + ", ".join(missed),
                      "reasonCode": "critical-rule-unchecked"})
