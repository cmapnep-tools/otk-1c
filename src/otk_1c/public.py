"""Публичная проекция отчётов: контрактные поля и безопасные текстовые значения."""

import re

PUBLIC_SUMMARY_FIELDS = frozenset(
    {
        "schema",
        "version",
        "code",
        "verdict",
        "base",
        "head",
        "modules",
        "queries",
        "findings",
        "notChecked",
        "uncovered",
        "notes",
        "infra",
        "scenarios",
        "smoke",
        "verification",
        "dbAdmission",
        "timings",
        "designer",
    }
)
PUBLIC_FINDING_FIELDS = frozenset(
    {
        "severity",
        "criticalOrigins",
        "step",
        "rule",
        "file",
        "line",
        "column",
        "message",
        "count",
        "context",
        "object",
        "method",
        "place",
        "text",
        "sources",
    }
)
PUBLIC_SOURCE_FIELDS = frozenset({"step", "rule", "context", "message", "modes"})
PUBLIC_REASON_FIELDS = frozenset({"check", "what", "file", "line", "reason", "reasonCode", "needs"})
PUBLIC_UNCOVERED_FIELDS = frozenset({"owner", "file", "context", "needs", "reason"})
_CONNECTION = re.compile(
    r'(?:Srvr="[^"]*";Ref="[^"]*";(?:Usr="[^"]*";)?(?:Pwd="[^"]*";)?'
    r'|File="[^"]*";(?:Usr="[^"]*";)?(?:Pwd="[^"]*";)?)+',
    re.I,
)
# ключ секрета — отдельное слово или с подчёркиванием (db_password), но не хвост идентификатора (userToken)
_SECRET = re.compile(
    r'(?P<prefix>(?P<quote>["\']?)(?<![0-9A-Za-zА-Яа-яЁё])'
    r'(?:OTK_)?(?:password|pwd|пароль|token|secret)(?P=quote)\s*[=:]\s*)'
    r'(?P<value>"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|[^;,\s}]+)',
    re.I,
)
# «/Fкаталог», «/Sсервер\база» — только похожее на строку соединения: иначе /src/... съедало бы пути файлов.
_CONNECTION_ALIAS = re.compile(r"(?<![\w/])/(?:F(?=[A-Za-z]:[\\/]|/|~|\\)|S[^\s,;]*\\)[^\s,;]+")


def public_text(value):
    if not isinstance(value, str):
        return value
    value = _CONNECTION.sub("[строка соединения скрыта]", value)
    value = _CONNECTION_ALIAS.sub("[база скрыта]", value)

    def redact(match):
        raw = match.group("value")
        if raw.startswith(('"', "'")):
            return match.group("prefix") + raw[0] + "[скрыто]" + raw[0]
        return match.group("prefix") + "[скрыто]"

    return _SECRET.sub(redact, value)


def _public_value(value):
    if isinstance(value, str):
        return public_text(value)
    if isinstance(value, list):
        return [_public_value(item) for item in value]
    if isinstance(value, dict):
        return {key: _public_value(item) for key, item in value.items()}
    return value


def public_data(value):
    """Рекурсивно редактировать текстовые значения без изменения структуры специального отчёта."""
    return _public_value(value)


def _checkout_details(info):
    allowed = {
        "signature": ("missing", "hit", "invalid", "tree-changed", "stamp-changed",
                      "tree-and-stamp-changed", "unchecked"),
        "result": ("admitted", "unsupported-plan", "unsafe-source", "run-inside-repo",
                   "tree-unavailable", "unverified-layout", "cache-inside-repo",
                   "blob-mismatch", "changed-during-admission", "io-or-git-error"),
    }
    details = {key: info[key] for key, choices in allowed.items() if info.get(key) in choices}
    if type(info.get("files")) is int and info["files"] >= 0:
        details["files"] = info["files"]
    if isinstance(info.get("finalStampValid"), bool):
        details["finalStampValid"] = info["finalStampValid"]
    phases = ("gitTree", "initialStamp", "readSignature", "verifyBlobs", "confirmStamp",
              "publishSignature", "finalStamp", "finalIndex")
    if isinstance(info.get("seconds"), dict):
        details["seconds"] = {k: v for k, v in info["seconds"].items()
                              if k in phases and type(v) in (float, int) and 0 <= v < float("inf")}
    return details


def db_admission(info):
    """Публичная проекция dbAdmission или None: публикуется только объект целиком по схеме summary.schema.json
    (все обязательные поля и допустимые значения), иначе поле опускается целиком."""
    if not isinstance(info, dict):
        return None
    allowed = {
        "provider": (None, "com", "yaxunit"),
        "revision": ("present", "mismatch", "unknown", "vendor"),
        "application": ("applied", "pending", "unknown", "not-checked"),
        "reasonCode": (None, "revision-missing", "base-not-applied", "base-check-failed"),
    }
    details = {}
    for key, choices in allowed.items():
        if key in info:
            if info[key] not in choices:
                return None
            details[key] = info[key]
    for key in ("compared", "mismatched", "unchecked"):
        value = info.get(key)
        if type(value) is not int or value < 0:
            return None
        details[key] = value
    if not all(key in details for key in ("revision", "application", "reasonCode")):
        return None
    return details


def public_summary(summary):
    """Allowlist для публичной сводки: неизвестные поля и полный текст модулей не проходят."""
    out = {key: _public_value(value) for key, value in summary.items() if key in PUBLIC_SUMMARY_FIELDS}
    if "dbAdmission" in out:
        admission = db_admission(summary.get("dbAdmission"))
        if admission is None:
            out.pop("dbAdmission")
        else:
            out["dbAdmission"] = admission
    if isinstance(summary.get("checkoutVerification"), dict):
        out["checkoutVerification"] = _checkout_details(summary["checkoutVerification"])
    out["findings"] = [
        {key: _public_value(value) for key, value in finding.items() if key in PUBLIC_FINDING_FIELDS}
        | {
            "sources": [
                {key: _public_value(value) for key, value in source.items() if key in PUBLIC_SOURCE_FIELDS}
                for source in finding.get("sources", [])
            ]
        }
        for finding in summary.get("findings", [])
    ]
    not_checked = []
    for item in summary.get("notChecked", []):
        reason = {key: _public_value(value) for key, value in item.items() if key in PUBLIC_REASON_FIELDS}
        if "reasonCode" in reason and not isinstance(reason["reasonCode"], str):
            reason.pop("reasonCode")        # испорченный код из файла шага не публикуется
        not_checked.append(reason)
    out["notChecked"] = not_checked
    out["uncovered"] = [
        {key: _public_value(value) for key, value in item.items() if key in PUBLIC_UNCOVERED_FIELDS}
        for item in summary.get("uncovered", [])
    ]
    infra = []
    for item in summary.get("infra", []):
        if isinstance(item, dict):
            entry = {key: _public_value(value) for key, value in item.items() if key in ("reasonCode", "message")}
            if not isinstance(entry.get("reasonCode"), str) or not entry["reasonCode"]:
                entry["reasonCode"] = "other"
            if not isinstance(entry.get("message"), str):
                raw = entry.get("message")
                entry["message"] = _public_value("" if raw is None else str(raw))
        else:
            entry = {"reasonCode": "other", "message": _public_value(str(item))}
        infra.append(entry)
    out["infra"] = infra
    if isinstance(out.get("verification"), dict):
        proof = out["verification"]
        out["verification"] = {
            key: proof[key] for key in ("staticInputs", "platformApiVersion") if key in proof
        }
        variants = proof.get("queryVariants")
        counts = ("planned", "passed", "origins", "passedOrigins")
        if isinstance(variants, dict) and all(type(variants.get(k)) is int and variants[k] >= 0 for k in counts):
            out["verification"]["queryVariants"] = {k: variants[k] for k in counts}
        out["verification"]["analyzerModules"] = {
            key: count for key, count in proof.get("analyzerModules", {}).items() if key in ("bslls", "bsl-analyzer")
        }
        for group, fields in (("executions", ("executor", "kind", "context", "outcome", "count")),
                              ("extCheckCoverage", ("module", "contexts"))):
            out["verification"][group] = [
                {key: item[key] for key in fields if key in item} for item in proof.get(group, [])
            ]
    if isinstance(out.get("scenarios"), dict):
        out["scenarios"] = {
            key: value
            for key, value in out["scenarios"].items()
            if key in ("selected", "run", "failed", "skipped", "extensions")
        }
    if isinstance(out.get("smoke"), dict):
        out["smoke"] = {
            key: value for key, value in out["smoke"].items() if key in ("selected", "opened", "skipped", "failed")
        }
    if isinstance(out.get("timings"), dict):
        out["timings"] = {
            key: value
            for key, value in out["timings"].items()
            if isinstance(value, (int, float)) and not isinstance(value, bool)
        }
    if "designer" in out and isinstance(out["designer"], dict):
        out["designer"] = {
            key: value
            for key, value in out["designer"].items()
            if key in ("ran", "modes", "baseline", "known", "fixed", "new", "closed", "control")
        }
        control = out["designer"].get("control")
        if isinstance(control, dict):
            out["designer"]["control"] = {
                key: value for key, value in control.items() if key in ("ok", "variant", "detail")
            }
    return out
