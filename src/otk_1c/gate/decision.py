"""Правила вердикта не читают файлы, не запускают проверки и не меняют сводку."""

BLOCKING_VERDICTS = {
    "revision-missing": "пробы исполнения не выполнялись: редакция проекта в базе не подтверждена",
    "base-not-applied": "пробы исполнения не выполнялись: конфигурация базы не обновлена (КонфигурацияИзменена)",
    "base-check-failed": "пробы исполнения не выполнялись: применение конфигурации к базе не проверить",
}

def checked_count(static, run, designer=None):
    probes = sum(1 for r in (run or {}).get("results", []) if r["outcome"] not in ("skipped",))
    st = static or {}
    analyzer_checks = sum(
        info.get("modules", 0) for name, info in st.get("analyzerInfo", {}).items()
        if name in ("bslls", "bsl-analyzer") and isinstance(info, dict)
        and not any(info.get(key) for key in ("skipped", "off", "error")))
    ext = (run or {}).get("extCheck") or {}
    coverage = ext.get("coverage")
    ext_checks = (sum(bool(i.get("module") and i.get("contexts")) for i in coverage)
                  if coverage is not None else len(ext.get("modules") or ()) * bool(ext.get("contexts")))
    return probes + len(st.get("checked", [])) + analyzer_checks + ext_checks + int(bool((designer or {}).get("ran")))


def has_inputs(plan):
    return any(plan.get(key) for key in ("modules", "queries", "scenarios", "smoke", "removedModules", "metadata"))


def verdict(plan, findings, static, run, infra_errors, designer=None, missing=(), blocked=(),
            *, bslls_gap=False, incomplete=False):
    """Единственная точка выбора кода. Причины допуска берутся только из явных кодов шага run."""
    if infra_errors:
        return 2, "сбой инфраструктуры"
    if any(f["severity"] == "error" for f in findings):
        return 1, "есть ошибки — не отправлять"
    if blocked:
        code = next((key for key in BLOCKING_VERDICTS if key in blocked), "")
        return 2, BLOCKING_VERDICTS.get(code, "пробы исполнения не выполнялись: база не готова")
    if has_inputs(plan) and checked_count(static, run, designer) == 0:
        text = "ничего не проверено"
        if missing:
            text += "; не покрыто обязательное: " + ", ".join(missing)
        return 2, text
    if missing:
        return 2, "не покрыто обязательное: " + ", ".join(missing)
    if bslls_gap:
        return 2, "неполное покрытие обязательной проверки BSL LS"
    if plan.get("strictCI") and incomplete:
        return 2, "неполное покрытие обязательной проверки CI"
    if not has_inputs(plan):
        if plan.get("removedExtension"):
            return 0, "расширение удалено целиком, проверено по деревьям Git"
        return 0, "нечего проверять"
    return 0, "можно отправлять"
