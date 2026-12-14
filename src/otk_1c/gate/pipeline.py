"""Сценарий проверки: collect -> static -> build/run -> сводка (gate_run) и шаг статики."""
import dataclasses
import fnmatch
import json
import re
import tempfile
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from contextvars import copy_context
from functools import cache
from pathlib import Path
from threading import Lock
from typing import Any

from .. import analyzers, cancellation, checks, config, critical, model
from ..analyzers import bsla_cache
from ..errors import InfraError
from ..probes import build as build_mod, designer_check, edt, ext_evidence, ib_tools
from ..probes.platform import Platform, find_platform, platform_version
from ..sources import (
    changes as changes_mod,
    checkout,
    gitdiff,
    index as index_mod,
    layout,
    managed,
    module_kinds as source_mod,
    parent_input,
    revision,
    workspace,
)
from ..sources.git_source import GitSource
from ..sources.layout import Layout
from . import (
    collect as collect_mod,
    history,
    output,
    platform_api,
    report,
    resolvers,
    runner,
    scenarios as scen_mod,
    static,
    vendor as vendor_mod,
)


def api_checker(cfg: dict, configuration_xml: str | None, lay: Layout = layout.DESIGNER,
                names: dict[str, set[str]] | None = None) -> tuple[platform_api.ApiChecker | None, dict[str, Any]]:
    """Методы и типы платформы по справке платформы проверки (apicheck): (checker | None, сведения);
    names — словарь имён платформы (platform_names), по умолчанию встроенный."""
    env = cfg["environment"]
    configured = env.get("platform")
    bin_dir = Path(configured) if configured else find_platform()
    try:
        help_ix, others, notes = platform_api.open_help(platform_version(bin_dir) if bin_dir else None, bin_dir, env)
    except Exception as e:  # noqa: BLE001 — нет справки: шаг пропускается, остальная статика работает
        return None, {"skipped": f"справка платформы недоступна: {e}", "lack": f"справка платформы ({e})"}
    compat = platform_api.compat_mode(configuration_xml, lay)
    info = {"platform": help_ix.version, "compat": compat}
    min_platform = env.get("minPlatform")
    if min_platform and not re.fullmatch(r"\d+\.\d+\.\d+(\.\d+)?", str(min_platform)):
        notes = list(notes or []) + [f"environment.minPlatform = {min_platform!r}: нужна версия вида 8.3.24 — "
                                     "не учитывается"]
        min_platform = None
    if notes:
        info["notes"] = notes  # подмена версии, устаревший индекс — в примечания сводки
    return platform_api.ApiChecker(help_ix, compat, others, web_client=bool(env.get("webClient")),
                               min_platform=min_platform,
                               compat_warnings=env.get("compatWarnings", True) is not False,
                               names=names), info


def platform_names(cfg: dict) -> tuple[dict[str, set[str]], str | None]:
    """Словарь имён платформы: встроенный + [platformNames] настроек; ошибка в разделе — встроенный и примечание."""
    try:
        return platform_api.platform_names(cfg.get("platformNames")), None
    except ValueError as e:
        return platform_api.platform_names(), f"{e} — раздел не учитывается"


# находки статики, которые у расширения без выгрузки основной конфигурации могут быть ложными
UNRESOLVED_WITHOUT_PARENT = ("metadata-ref", "common-method", "form-name", "query-field")


def static_step(repo: Path, cfg: dict, run_dir: Path, plan_path: Path, parent_arg: str | None = None,
                gate: checks.Gate | None = None, *, index_cache_dir: Path | None = None) -> dict[str, Any]:
    """Статика по плану: static.json (schema/static.schema.json) рядом с планом; план не меняется — зависимые
    модули в `dependents`, решения реестра проверок шага — в `notChecked`/`infra`. Возвращает результат.
    gate (checks.Gate) — решения по проверкам bslls и platform-api; без него — по [checks] настроек."""
    with ExitStack() as resources:
        return _static_step(repo, cfg, run_dir, plan_path, parent_arg, gate, index_cache_dir, resources)


def _finish_builtin_findings(findings: list, missing_parent: bool, gate: checks.Gate, src: str) -> None:
    if missing_parent:
        for f in findings:
            if f["severity"] == "error" and f["check"] in UNRESOLVED_WITHOUT_PARENT:
                f["severity"] = "warning"
                f["message"] += " (нет --parent: возможно, объект основной конфигурации)"
    if gate.on_blocker:
        for item in findings:
            gate.finding(src, item)


def _static_step(repo: Path, cfg: dict, run_dir: Path, plan_path: Path, parent_arg: str | None,
                 gate: checks.Gate | None, index_cache_dir: Path | None, resources: ExitStack,
                 overlap: Callable | None = None) -> dict[str, Any]:
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    src = plan["source"]
    lay = layout.get(plan.get("sourceFormat"))
    extension = bool(cfg["project"].get("extension"))
    parent_path = config.parent_dir(repo, cfg, parent_arg)
    changes_mod.verify_plan_inputs(repo, plan, parent=parent_path)   # тот же parent, что и у исполнения
    # parent (основная конфигурация) — только для расширения; у основной конфигурации он не участвует в
    # статике, индексе, read_parent и анализаторах (как и в проверке формата в шаге run)
    parent = str(parent_path) if parent_path and extension else None
    t0 = time.time()
    head_sha = plan.get("headSha")
    index_cache_dir = index_cache_dir or run_dir / "cache"
    head_dir = plan.get("headDir")
    materialize_seconds = 0.0

    @cache
    def tree_root() -> Path:
        if head_dir:
            return Path(head_dir)
        if not head_sha:
            return repo
        nonlocal materialize_seconds
        started = time.perf_counter()
        root = workspace.tree_root(repo, plan, run_dir)
        if not workspace.uses_checkout(repo, plan, run_dir):
            materialize_seconds += time.perf_counter() - started
        return root

    source = GitSource.open(repo, head_sha, src, run_dir) if head_sha and not head_dir else None
    if source:
        resources.callback(source.close)
        ix = index_mod.cached_git(source, lay, index_cache_dir)
    elif head_dir:
        ix = index_mod.cached_dir(tree_root() / src, index_cache_dir, full=True)
    elif head_sha:
        ix = index_mod.cached_revision(tree_root() / src, index_cache_dir)
    else:
        ix = index_mod.load(repo, src, index_cache_dir, parent)
    if parent and (head_dir or head_sha):
        ix = index_mod.merge(ix, index_mod.cached_dir(Path(parent), index_cache_dir))
    t1 = time.time()

    def read_head(rel: str) -> str | None:
        return source.read(rel) if source else layout.read_text(tree_root() / src / rel)

    gate = gate or checks.Gate(cfg)
    names, names_note = platform_names(cfg)
    if gate.enabled("platform-api"):
        api, api_info = api_checker(cfg, read_head(lay.config_file), lay, names)
        if api_info.get("lack"):
            gate.lack("platform-api", api_info["lack"])
    else:
        api, api_info = None, {"off": True}
    if names_note:
        api_info["notes"] = list(api_info.get("notes", [])) + [names_note]

    def read_parent(rel: str) -> str | None:
        p = Path(parent) / rel if parent else None
        return layout.read_text(p) if p else None

    metadata = gate.enabled("metadata")
    checked: set[str] = set()
    findings = static.run(repo, plan, ix, read_head, api, read_parent if parent else None, lay,
                          metadata=metadata, names=names,
                          checked=checked, on_finding=(lambda f: gate.finding(src, f))
                          if gate.on_blocker and not cfg["project"].get("extension") else None)
    if api and api.hidden_note():
        api_info["notes"] = list(api_info.get("notes", [])) + [api.hidden_note()]
    deps, dep_findings = (static.dependents(lambda: tree_root() / src, plan, ix, checked=checked,
                                               modules=source.modules if source else None)
                          if metadata else ({}, []))
    findings.extend(dep_findings)
    _finish_builtin_findings(findings, extension and not parent, gate, src)
    known = {m["path"] for m in plan["modules"]}
    dependents = []
    for rel, lines in sorted(deps.items()):
        if rel in known:
            continue
        info = source_mod.describe(rel, read_head, plan["scriptVariant"], cfg["environment"]["ordinaryApplication"],
                                   lay, read_parent if parent else None, layout.detect(parent) if parent else None)
        dependents.append({
            "path": rel, "status": "M", "kind": info.kind, "owner": info.owner, "reason": "dependent",
            "contexts": info.contexts, "preprocessorConditions": [], "preprocessorContexts": [],
            "needsPlainServerProbe": False, "changedMethods": [], "removedMethods": [],
            "probe": info.probe, "uncovered": collect_mod.uncovered_of(info, plan["contextsAvailable"]),
            "dependentLines": lines})

    def finish() -> dict[str, Any]:
        t2 = time.time()
        an_findings, an_info = analyzers.run(cfg, repo, run_dir, plan, tree_root, parent, lay, read_head, ix, gate)
        critical.require_coverage(plan, an_info, gate.infra)
        findings.extend(an_findings)
        t3 = time.time()
        result = {**model.header("static", internal=True),
                  "index": round(t1 - t0, 1), "checks": round(t2 - t1, 1), "analyzers": round(t3 - t2, 1),
                  "materialize": round(materialize_seconds, 1),
                  "analyzerInfo": an_info, "apiInfo": api_info, "findings": findings,
                  "dependents": dependents, "checked": sorted(checked),
                  **gate.take(), "plan": model.plan_id(plan)}
        out = plan_path.with_name("static.json")
        stream = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=out.parent, delete=False)
        pending = Path(stream.name)
        try:
            with stream:
                stream.write(json.dumps(result, ensure_ascii=False, indent=1) + "\n")
            pending.replace(out)
        finally:
            pending.unlink(missing_ok=True)
        return result

    if overlap and source:
        return overlap(finish, {"dependents": dependents})
    return finish()


def smoke_forms(forms: list[dict], smoke_cfg: dict) -> list[dict]:
    """Формы дымового теста открытия: изменённые формы без исключённых ([smoke] exclude — шаблоны полных имён,
    например «Обработка.*» или «*.ФормаНастроек»); выключить проверку — [checks] smoke = "off"."""
    patterns = [p.lower() for p in smoke_cfg.get("exclude", [])]
    return [f for f in forms if not any(fnmatch.fnmatchcase(f["form"].lower(), p) for p in patterns)]


def changes_outside(repo: Path, plan: dict, src: str) -> str | None:
    """В каталоге выгрузки src изменений нет, а файлы выгрузки (модули, Configuration.xml) изменены вне него —
    подсказка про --source; иначе None."""
    prefix = gitdiff.source_prefix(src)
    if not prefix:
        return None
    head = [plan["headSha"]] if plan.get("headSha") else []
    names = gitdiff.git(repo, "diff", "--name-only", "-z", plan["baseSha"], *head).split("\0")
    found = [n for n in names if n and not n.startswith(prefix)
             and (n.endswith(".bsl") or n.rsplit("/", 1)[-1] in ("Configuration.xml", "Configuration.mdo"))]
    if not found:
        return None
    return (f"в {src} изменений нет, а вне него изменено файлов выгрузки: {len(found)} (например {found[0]}) — "
            "выгрузка в другом каталоге? Укажите --source <каталог> или project.source в otk.toml")


def plan_notes(cfg: dict, parent: str | None = None, gate: checks.Gate | None = None) -> list[str]:
    """Примечания сценария до шагов (`notes` плана): неизвестные ключи настроек, [checks] и расширение без выгрузки
    основной конфигурации. Пишут gate и otk collect — шаги, запущенные по отдельности, дают те же примечания."""
    project = cfg["project"]
    return (config.warnings(cfg) + (gate or checks.Gate(cfg)).notes()
            + ([config.NO_PARENT] if project.get("extension") and not (parent or project.get("parent")) else []))


def designer_step(repo: Path, cfg: dict, run_dir: Path, plan: dict, built: bool, log: model.Log = print
                  ) -> dict[str, Any]:
    """Шаг designer (gate --designer): отрицательный контроль и проверка всех модулей Конфигуратором в той же
    копии ИБ, сверка с базовой линией designer-check. built — шаг run уже загрузил в копию редакцию плана; иначе
    (в плане только метаданные) — загрузка здесь. designer.json: {plan, ran, modes, control, rc, findings (новые
    относительно базовой линии), known, fixed, baseline, timings, notes, infra}; ran — проверка выполнена целиком
    (снимает «не покрыто» designer:*); схема — schema/designer.schema.json."""
    env, src = cfg["environment"], plan["source"]
    out: dict[str, Any] = {"ran": False, "modes": [], "findings": [], "notes": [], "infra": [], "timings": {}}
    ext = cfg["project"].get("extension")
    try:
        if ext:
            ib_tools.check_name(ext, what="расширение проекта")
        if env.get("connection"):
            raise InfraError("--designer — только в своей копии ИБ (environment.ib), не в рабочей базе",
                             code="config-invalid")
        if not env.get("ib"):
            raise InfraError("--designer: нет копии ИБ (environment.ib)", code="no-ib")
        tree = workspace.tree_root(repo, plan, run_dir)
        dump = Path(tree) / src
        platform = Platform(env, Path(run_dir))
        # режимы — до сборки: ошибка настройки не должна стоить загрузки в копию; parent (основная
        # конфигурация расширения) задаёт режимы только у расширения, у основной конфигурации — своя выгрузка
        parent = config.parent_dir(repo, cfg) if ext else None
        out["modes"] = designer_check.modes_of(cfg, parent or dump)
        if not built:
            t = time.time()
            try:
                if plan.get("headDir"):
                    build_mod.build_dirs(plan, platform, run_dir, extension=ext)
                else:
                    build_mod.build(repo, plan["headSha"] or gitdiff.rev(repo, "HEAD"), src, tree, platform, run_dir,
                                    extension=ext)
            except build_mod.LoadError as e:
                out["findings"] = [{"object": rel, "file": f"{src}/{rel}", "line": 1, "col": 1, "message": message,
                                    "code": "", "modes": [], "load": True} for rel, message in e.errors]
                out["notes"].append("проверка Конфигуратором не выполнялась: выгрузка не загружается в копию ИБ")
                return _designer_write(run_dir, out, plan)
            out["timings"]["build"] = round(time.time() - t, 1)
        baseline_path = designer_check.baseline_of(repo, cfg)
        res = designer_check.check(platform, dump, src, out["modes"], baseline_path, run_dir,
                                   ["-Extension", ext] if ext else [], log=log)
        out["timings"].update(res.pop("timings"))
        out["notes"] += res.pop("notes")
        code = res.pop("code")
        out.update(res)
        if code == 2:
            # контроль не сработал или rc без разобранных ошибок — не проверено, а не зелёный прогон
            out["infra"].append({"message": out["notes"].pop(), "reasonCode": "platform-failed"})
        else:
            out["ran"] = True
    except InfraError as e:
        out["infra"].append({"message": f"проверка Конфигуратором: {e}", "reasonCode": e.code})
    return _designer_write(run_dir, out, plan)


def _designer_write(run_dir: Path, out: dict[str, Any], plan: dict) -> dict[str, Any]:
    out["plan"] = model.plan_id(plan)
    data = {**model.header("designer", internal=True), **out}
    (Path(run_dir) / "designer.json").write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n",
                                                 encoding="utf-8")
    return out


def resolve_queries(plan: dict, repo: Path, cfg: dict, run_dir: Path, gate: checks.Gate | None = None,
                    static_only: bool = False, log: model.Log = print) -> list[str]:
    """Внешние восстановители собранных запросов — часть collect: план после них не меняется.
    Возвращает примечания сводки."""
    if not resolvers.configured(cfg) or not (gate or checks.Gate(cfg)).enabled("queries"):
        return []
    if static_only:
        return ["внешние восстановители запросов не вызывались: --static-only"]
    return resolvers.resolve(plan, repo, revision.read_head(repo, plan), Path(run_dir) / "cache" / "resolvers",
                             cfg, log, source_root=lambda: workspace.tree_root(repo, plan, run_dir) / plan["source"])


@dataclasses.dataclass(frozen=True)
class GateOptions:
    """Что проверяет gate_run. Git: base — базовая ревизия (None — все модули выгрузки, база — пустой коммит,
    gate --all), head или worktree — проверяемая редакция, source — каталог выгрузки. Без git: head_dir — каталог
    выгрузки, base_dir — выгрузка «было» или None — все модули. Контракт без git: копия ИБ уже содержит base_dir —
    загружаются только отличия head_dir (без base_dir — полная загрузка). vendor — доработки ИБ относительно её
    конфигурации поставщика (vendor.prepare): «стало» — выгрузка ИБ, загрузки в ИБ нет. designer — плюс проверка
    всех модулей Конфигуратором в той же копии ИБ (designer_step), одна сводка и один код выхода."""
    base: str | None = None
    head: str = "HEAD"
    worktree: bool = False
    source: str | None = None
    head_dir: str | None = None
    base_dir: str | None = None
    parent: str | None = None
    vendor: bool = False
    static_only: bool = False
    fast: bool = False
    all_scenarios: bool = False
    designer: bool = False
    strict_ci: bool = False
    staged: bool = False
    exclusive_checkout: bool = False
    managed_checkout: bool = False
    include_new: tuple[str, ...] = ()
    history_days: int | None = None
    verify_worktree: bool = False
    all_new_selected: bool = False
    on_blocker: Callable[[str], None] | None = None
    on_plan: Callable[[str], None] | None = None
    explain_profile: Callable[[dict], dict] | None = None
    on_static: Callable[[dict], None] | None = None
    reuse_bsla: bool = False
    reuse_extcheck: bool = False
    check_cancelled: Callable[[], None] | None = None

    def checkpoint(self) -> None:
        if self.check_cancelled:
            self.check_cancelled()


def gate_run(repo: Path, cfg: dict, run_dir: Path, opts: GateOptions, log: model.Log = print) -> dict[str, Any]:
    """Вся проверка: collect -> static -> build/run -> [designer] -> сводка. Возвращает сводку (code — код выхода)."""
    parent = config.parent_dir(repo, cfg, opts.parent)
    if parent is not None:
        parent_input.check_output(parent, run_dir, workspace.run_dir(cfg, repo))
    measure_checkout = opts.staged or opts.managed_checkout or opts.exclusive_checkout
    token = workspace.materialization_times.set([] if measure_checkout else None)
    try:
        with ExitStack() as leases:
            leases.callback(cancellation.active.reset, cancellation.active.set(opts.check_cancelled))
            opts.checkpoint()
            summary = _gate_run(repo, cfg, run_dir, opts, log, leases, parent)
    finally:
        # Отчёты хранят строки исходников; исходное дерево можно восстановить из headSha плана.
        # Оно принадлежит только этому прогону, общий кеш индекса остаётся на месте.
        workspace.materialization_times.reset(token)
        workspace.cleanup_trees(run_dir, log)
    (run_dir / ".completed").touch()
    return summary


def _capture_parent(repo: Path, cfg: dict, root: Path | None, opts: GateOptions, leases: ExitStack) -> tuple[
        Callable[[], bool] | None, str | None, GateOptions]:
    if root is None:
        return None, None, opts
    original = {**cfg, "project": dict(cfg["project"])}
    override = opts.parent
    mirror, digest = parent_input.capture(root, leases)
    cfg["project"]["parent"] = str(mirror)

    def current() -> bool:
        try:
            return config.parent_dir(repo, original, override) == root and parent_input.matches(root, digest)
        except (InfraError, OSError):
            return False

    return current, digest, dataclasses.replace(opts, parent=str(mirror))


def _ext_evidence(opts: GateOptions, admitted: workspace.Admission | None) -> ext_evidence.Evidence | None:
    if opts.reuse_extcheck and opts.strict_ci and opts.exclusive_checkout and admitted is not None:
        return ext_evidence.Evidence()
    return None


def _verify_inputs(repo: Path, opts: GateOptions, plan: dict, admitted: workspace.Admission | None,
                   session: bsla_cache.Session | None, parent_check: Callable[[], bool] | None,
                   verification: dict[str, Any]) -> bool:
    stale = False
    if plan.get("headDir") and not plan.get("vendor"):
        try:
            changes_mod.verify_plan_inputs(repo, plan)
        except InfraError as exc:
            if exc.code != "input-changed":
                raise
            stale = True
    if admitted is not None:
        with checkout.phase(verification, "finalStamp"):
            stale |= not admitted.stable()
        verification["finalStampValid"] = not stale
    stale |= session is not None and session.changed()
    stale |= parent_check is not None and not parent_check()
    verify_worktree = opts.verify_worktree or opts.managed_checkout or opts.exclusive_checkout or opts.include_new
    if opts.staged or (opts.worktree and verify_worktree):
        try:
            with checkout.phase(verification, "finalIndex"):
                current = checkout.index_tree(repo, opts.include_new if opts.worktree else None)
                stale |= current != gitdiff.git(repo, "rev-parse", plan["headSha"] + "^{tree}").strip()
                if opts.staged:
                    stale |= not _staged_parents_match(repo, plan["headSha"], plan["baseSha"], opts.base)
        except (OSError, gitdiff.GitError):
            stale = True
    return stale


def _gate_run(repo: Path, cfg: dict, run_dir: Path, opts: GateOptions, log: model.Log,
              leases: ExitStack, parent: Path | None) -> dict[str, Any]:
    if opts.strict_ci and opts.static_only:
        raise InfraError("--strict-ci требует полного gate", code="config-invalid")
    days = opts.history_days if opts.history_days is not None else cfg.get("history", {}).get("days")
    if days is not None:
        if opts.head_dir or opts.vendor:
            raise InfraError("История требует Git-снимок", code="config-invalid")
        if type(days) is not int or days < 1:
            raise InfraError("history.days должен быть положительным целым", code="config-invalid")
    cfg = {**cfg, "project": dict(cfg["project"])}
    parent_check, parent_digest, opts = _capture_parent(repo, cfg, parent, opts, leases)
    run_dir.mkdir(parents=True, exist_ok=True)
    if opts.vendor and cfg["project"].get("extension"):
        ib_tools.check_name(cfg["project"]["extension"], what="расширение проекта")
    vendor_prep = vendor_mod.prepare(cfg, run_dir, log=log) if opts.vendor else None
    if vendor_prep:
        opts = dataclasses.replace(opts, head_dir=str(vendor_prep["head"]), base_dir=str(vendor_prep["base"]))
    gate = checks.Gate(cfg)
    gate.on_blocker = opts.on_blocker
    timings: dict[str, float] = {}
    plan, plan_path = _plan_step(repo, cfg, run_dir, opts, gate, vendor_prep, timings, log,
                                 history_leases=leases, parent_digest=parent_digest)
    if opts.on_plan:
        opts.on_plan(model.plan_id(plan))
    if days is not None:
        history.prune(repo, days)
    start = time.perf_counter()
    materials = workspace.materialization_times.get()
    prior_materialization = sum(materials or ())
    verification: dict[str, Any] = {}
    admitted = None
    if (opts.exclusive_checkout and not plan.get("removedExtension")
            and not (opts.head_dir or opts.vendor or config.parent_dir(repo, cfg, opts.parent))):
        admitted = checkout.admit(repo, plan, run_dir, workspace.run_dir(cfg, repo) / "cache",
                                  details=verification)
        log(f"checkout: {verification['signature']}, {verification['result']}, {verification.get('seconds', {})}")
    if opts.managed_checkout and not plan.get("removedExtension"):
        slot = leases.enter_context(managed.lease(repo, cfg))
        if admitted is None and not config.parent_dir(repo, cfg, opts.parent):
            admitted = managed.prepare(repo, plan, run_dir, slot)
    if opts.exclusive_checkout or opts.managed_checkout:
        extraction = sum(materials or ()) - prior_materialization
        timings["checkout.verify"] = round(max(0, time.perf_counter() - start - extraction), 3)
    token = workspace.verified_checkout.set(admitted)
    evidence = _ext_evidence(opts, admitted)
    cache_token = ext_evidence.active.set(evidence)
    reuse = opts.reuse_bsla and opts.strict_ci and opts.exclusive_checkout and isinstance(admitted, checkout.Admission)
    session = bsla_cache.Session(plan) if reuse else None
    bsla_token = bsla_cache.active.set(session)
    try:
        summary = _execute_plan(repo, cfg, run_dir, opts, gate, timings, plan, plan_path, vendor_prep, log)
        start = time.perf_counter()
        stale = _verify_inputs(repo, opts, plan, admitted, session, parent_check, verification)
        if opts.exclusive_checkout or opts.managed_checkout or opts.staged or opts.verify_worktree or opts.include_new:
            summary["timings"]["checkout.final"] = round(time.perf_counter() - start, 3)
        if verification:
            summary["checkoutVerification"] = verification
        materializations = workspace.materialization_times.get()
        if materializations is not None:
            summary["timings"]["checkout.materialize"] = round(sum(materializations), 3)
        if plan.get("verifyCheckoutInput"):
            proof = {"plan": model.plan_id(plan), "valid": not stale}
            pending = run_dir / "input-check.tmp"
            pending.write_text(json.dumps(proof), encoding="utf-8")
            pending.replace(run_dir / "input-check.json")
        if stale:
            report.reject_stale_input(summary)
        opts.checkpoint()
        output.write(summary, run_dir, Path(opts.head_dir) if opts.head_dir else repo)
        if days is not None:
            ref = history.save(repo, run_dir, plan, cfg, opts, gate.mode)
            (run_dir / "history-ref").write_text(ref + "\n", encoding="ascii")
            log(f"История ОТК — {ref}")
        opts.checkpoint()
        bsla_cache.finish(summary, stale)
        ext_evidence.finish(summary, stale)
        return summary
    finally:
        bsla_cache.active.reset(bsla_token)
        ext_evidence.active.reset(cache_token)
        workspace.verified_checkout.reset(token)


def _execute_plan(repo: Path, cfg: dict, run_dir: Path, opts: GateOptions, gate: checks.Gate,
                  timings: dict[str, float], plan: dict, plan_path: Path, vendor_prep: dict | None,
                  log: model.Log) -> dict[str, Any]:
    built, skip_designer = False, None       # шаг run загрузил редакцию в копию ИБ; почему designer не выполнять
    if any(plan.get(key) for key in ("modules", "queries", "scenarios", "smoke", "metadata", "removedModules")):
        built, skip_designer = _probe_step(repo, cfg, run_dir, opts, plan, plan_path, gate, timings, log)
    if opts.designer and not plan.get("removedExtension"):
        t = time.time()
        if skip_designer:
            _designer_write(run_dir, {"ran": False, "modes": [], "findings": [], "notes": [skip_designer],
                                      "infra": [], "timings": {}}, plan)
        else:
            d = designer_step(repo, cfg, run_dir, plan, built, log=lambda m: log(f"  {m}"))
            log(f"Конфигуратор: новых ошибок {len(d['findings'])}" + (f", сбой: {d['infra'][0]}" if d["infra"] else ""))
        timings["designer"] = round(time.time() - t, 1)
    if vendor_prep:
        vendor_mod.cleanup(run_dir)
    return report.from_revision(repo, plan, run_dir, timings, verifying=bool(plan.get("verifyCheckoutInput")))


def _git_source(repo: Path, head_sha: str, project: dict, override: str | None) -> tuple[str, bool]:
    """Каталог выгрузки и признак автоматического выбора в корне репозитория."""
    src = override or project["source"]
    with gitdiff.Blobs(repo) as blobs:
        def read(source: str, rel: str) -> str | None:
            return blobs.show(head_sha, gitdiff.source_prefix(source) + rel)

        prefix = gitdiff.source_prefix(src)
        if read(src, "src/" + layout.EDT.config_file) is not None:
            return prefix + "src", False
        if override or project.get("sourceDetected", False) is not None:
            return src, bool(not override and project.get("sourceDetected"))
        if layout.detect_read(lambda rel: read(src, rel)):
            return src, False
        if read(".", "src/" + layout.EDT.config_file) is not None:
            return "src", True
        if layout.detect_read(lambda rel: read(".", rel)):
            return ".", True
    return src, False


def git_plan_source(repo: Path, head: str, project: dict, override: str | None) -> tuple[str, str, bool]:
    """Фиксирует коммит до выбора источника для плана."""
    head_sha = gitdiff.rev(repo, head)
    source, detected = _git_source(repo, head_sha, project, override)
    return head_sha, source, detected


def detect_plan_extension(repo: Path, cfg: dict, plan: dict) -> None:
    """Распознаёт расширение из источника, использованного при сборе плана."""
    project = cfg["project"]
    if project.get("extension"):
        return
    read_head = revision.read_head(repo, plan)
    # Повторный read того же пути отдаёт уже полученный текст только для неизменяемого адреса коммита: полный SHA
    # (40 hex) и план без headDir. Тогда repo, ref и путь внутри вызова не меняются, а gitdiff.show запускает git
    # с --no-replace-objects, поэтому replace refs на прочитанное не влияют. Подвижный ref (HEAD, короткий sha) или
    # каталог вместо коммита не кешируются: файл может смениться между чтениями.
    head_sha = plan.get("headSha")
    immutable = (bool(re.fullmatch(r"[0-9a-fA-F]{40}", head_sha or ""))
                 and not plan.get("headDir"))
    cache: dict[str, str | None] = {}

    def read_once(rel: str) -> str | None:
        if immutable and rel in cache:
            return cache[rel]
        text = read_head(rel)
        if immutable:
            cache[rel] = text
        return text

    lay = layout.detect_read(read_once)
    props = lay.properties(read_once(lay.config_file)) if lay else None
    if props and props.extension and props.name:
        project.update(extension=props.name, extensionDetected=True)


def _optional_rev(repo: Path, ref: str) -> str:
    return gitdiff.git(repo, "rev-parse", "--verify", "--quiet", ref + "^{commit}", check=False).strip()


def _merge_parent(repo: Path, base: str) -> bool:
    """Only the literal, single second parent of this checkout. Never a similarly named ref."""
    path = gitdiff.git(repo, "rev-parse", "--path-format=absolute", "--git-path", "MERGE_HEAD").strip()
    try:
        return Path(path).read_bytes().split() == [base.encode("ascii")]
    except FileNotFoundError:
        return False


def _staged_parents_match(repo: Path, head: str, base: str, requested: str | None) -> bool:
    parent = _optional_rev(repo, head + "^")
    if _optional_rev(repo, "HEAD") != parent:
        return False
    return requested == "HEAD" or base == parent or _merge_parent(repo, base)


def _staged_base(repo: Path, parent: str, requested: str | None) -> str:
    if requested == "HEAD":
        return parent or gitdiff.empty_commit(repo)
    if parent and requested:
        resolved = gitdiff.rev(repo, requested)
        if resolved == parent or (requested == resolved and _merge_parent(repo, resolved)):
            return resolved
    raise InfraError("--staged требует базу предстоящего коммита (HEAD или SHA второго родителя слияния)",
                     code="config-invalid")


def _gate_head(repo: Path, opts: GateOptions, project: dict) -> str:
    if opts.staged or opts.worktree:
        parent = _optional_rev(repo, "HEAD") if opts.staged else gitdiff.rev(repo, "HEAD")
        if opts.worktree and opts.include_new:
            _, scope, _ = git_plan_source(repo, parent, project, opts.source)
            checkout.validate_selection(repo, scope, opts.include_new)
        tree = checkout.index_tree(repo, opts.include_new if opts.worktree else None)
        return checkout.snapshot(repo, tree, parent)
    return opts.head


def _record_input_policy(plan: dict, opts: GateOptions) -> None:
    if opts.staged or opts.verify_worktree or opts.managed_checkout or opts.exclusive_checkout or opts.include_new:
        plan["verifyCheckoutInput"] = True
    if opts.staged:
        plan["inputMode"] = "staged"
    elif opts.verify_worktree or opts.managed_checkout or opts.exclusive_checkout or opts.include_new:
        plan["inputMode"] = "worktree" if opts.worktree else "revision"
    if opts.include_new:
        plan["selectedNew"] = sorted(set(opts.include_new))
    if opts.strict_ci:
        plan["strictCI"] = True


def _record_contract(plan: dict, opts: GateOptions, cfg: dict, gate: checks.Gate, parent_digest: str | None) -> None:
    env = cfg["environment"]
    if opts.strict_ci and gate.mode["queries"] == "off" and plan.get("queries"):
        plan["queryChecksDisabled"] = True
    if gate.mode["analyzers"] == "on" and "bslls" in analyzers.selected(env, plan["sourceFormat"])[0]:
        plan["requireBslls"] = True
    critical.record(plan, cfg)
    _record_input_policy(plan, opts)
    if plan.get("headDir") and not plan.get("vendor"):
        plan["verifyCheckoutInput"] = True
    if parent_digest:
        plan["parentDigest"] = parent_digest
        plan["verifyCheckoutInput"] = True


def _removed_extension(repo: Path, plan: dict, explicit: bool) -> str | None:
    """Require a real extension in the base and a completely absent path in the new Git tree."""
    src = plan["source"]
    if src == "." or plan.get("headDir") or not plan.get("headSha"):
        return None
    if plan["modules"] or any(item["status"] != "D" for item in plan["metadata"]):
        return None
    if not explicit and not plan["removedModules"] and not plan["metadata"]:
        return None
    if workspace.git_tree_path(repo, plan["headSha"], src) is not None:
        return None
    if gitdiff.git(repo, "ls-tree", "-z", plan["headSha"], "--", ":(literal)" + src):
        raise InfraError(f"источник {src} заменён файлом", code="config-invalid")
    if workspace.git_tree_path(repo, plan["baseSha"], src) != src:
        raise InfraError(f"источник {src} отсутствует в Git-редакциях", code="config-invalid")
    with gitdiff.Blobs(repo) as blobs:
        def read(rel: str) -> str | None:
            return blobs.show(plan["baseSha"], gitdiff.source_prefix(src) + rel)

        lay = layout.detect_read(read)
        props = lay.properties(read(lay.config_file)) if lay else None
    if not props or not props.extension or not props.name:
        raise InfraError(f"источник {src} отсутствует в новой редакции", code="config-invalid")
    if plan["queries"]:
        raise InfraError(f"противоречивый план удаления {src}", code="config-invalid")
    plan["removedExtension"] = {"name": props.name, "metadata": plan["metadata"],
                                "removedModules": plan["removedModules"]}
    plan["metadata"], plan["removedModules"] = [], []
    return f"Расширение {props.name} удалено целиком ({src}). Проверены деревья Git, целей в новой редакции нет."


def _source_note(repo: Path, plan: dict, opts: GateOptions) -> str | None:
    if opts.head_dir:
        return None
    if not opts.vendor:
        deletion = _removed_extension(repo, plan, opts.source is not None)
        if deletion:
            return deletion
    if not (plan["modules"] or plan["metadata"]):
        return changes_outside(repo, plan, plan["source"])
    return None


def _plan_step(repo: Path, cfg: dict, run_dir: Path, opts: GateOptions, gate: checks.Gate,
               vendor_prep: dict | None, timings: dict[str, float], log: model.Log,
               *, history_leases: ExitStack | None = None, parent_digest: str | None = None) -> tuple[dict, Path]:
    """Шаг collect: план с запросами, сценариями и формами дымового теста -> otk.json. Возвращает (план, путь)."""
    if opts.base is None and opts.head_dir is None:
        opts = dataclasses.replace(opts, base=gitdiff.empty_commit(repo))
    env = cfg["environment"]
    # нет выгрузки основной конфигурации — сразу и понятно, а не в индексе
    parent_root = config.parent_dir(repo, cfg, opts.parent)
    project = cfg["project"]
    untracked: list[str] = []
    t = time.time()
    if opts.head_dir:
        plan = collect_mod.collect_dirs(opts.base_dir, opts.head_dir, env["contexts"], env["ordinaryApplication"],
                                        parent_root, env.get("requiredContexts", ()))
    else:
        head = _gate_head(repo, opts, project)
        if opts.staged:
            parent = _optional_rev(repo, head + "^")
            opts = dataclasses.replace(opts, base=_staged_base(repo, parent, opts.base))
        if history_leases is not None:
            head = gitdiff.rev(repo, head)
            opts = dataclasses.replace(opts, base=gitdiff.rev(repo, opts.base))
            history_leases.enter_context(history.pin(repo, head, opts.base))
        head_sha, src, source_detected = git_plan_source(repo, head, project, opts.source)
        if source_detected:
            log(f"выгрузка — {src} (в корне репозитория; project.source не задан)")
        if opts.worktree and not opts.all_new_selected:
            others = gitdiff.git(repo, "ls-files", "--others", "--exclude-standard", "-z", "--", src)
            untracked = [name for name in others.split("\0") if name and name not in opts.include_new]
        plan = collect_mod.collect(repo, opts.base, head, src, env["contexts"], env["ordinaryApplication"],
                                   parent_root, env.get("requiredContexts", ()), head_sha=head_sha)
    if not opts.vendor:
        detect_plan_extension(repo, cfg, plan)
    if project.get("extensionDetected"):
        log(f"расширение «{project['extension']}» — распознано по файлу конфигурации")
    notes = plan_notes(cfg, opts.parent, gate)
    if untracked:
        notes.append(f"неотслеживаемые файлы не проверяются (git add): {', '.join(untracked[:5])}"
                     + (" …" if len(untracked) > 5 else ""))
    note = _source_note(repo, plan, opts)
    if note:
        notes.append(note)
        log(note)
    if vendor_prep:
        plan["vendor"] = vendor_prep["info"]
        notes += vendor_prep["notes"]
    notes += resolve_queries(plan, repo, cfg, run_dir, gate, opts.static_only, log)
    plan_path = run_dir / "otk.json"
    sc_cfg = cfg.get("scenarios", {})
    scenario_path = sc_cfg.get("path", scen_mod.DEFAULT_PATH)
    exts = []
    if plan.get("headSha"):
        # Сохраняем '..': его положение определяет цель ссылки в Git-редакции.
        repo_dir = repo.absolute()
        scenario_dir = repo_dir / scenario_path
        if (not scenario_dir.is_relative_to(repo_dir)
                or scenario_dir.relative_to(repo_dir).parts[:1] == ('..',)):
            raise InfraError(f"[scenarios] path должен указывать на каталог внутри репозитория: {scenario_path}",
                             code="config-invalid")
        # Расширения могут лежать вне project.source; наличие проверяем в той же редакции.
        git_path = workspace.git_tree_path(repo, plan["headSha"], scenario_dir.relative_to(repo_dir).as_posix())
        if git_path is not None:
            scenario_root = workspace.materialize(repo, plan["headSha"], git_path, run_dir / "trees")
            exts = scen_mod.discover(scenario_root, git_path)
    else:
        exts = scen_mod.discover(repo, scenario_path)
    plan["scenarioExtensions"] = [{"name": e["name"], "dir": e["dir"]} for e in exts]
    plan["scenarios"] = scen_mod.select(plan, exts, opts.all_scenarios)
    plan["allScenarios"] = opts.all_scenarios
    if exts:
        log(f"сценарии: тестов {sum(len(e['tests']) for e in exts)}, выбрано {len(plan['scenarios'])}")
    plan["smoke"] = smoke_forms(plan["forms"], cfg.get("smoke", {})) if gate.enabled("smoke") else []
    _record_contract(plan, opts, cfg, gate, parent_digest)
    if opts.explain_profile:
        plan["profileExplanation"] = opts.explain_profile(plan)
        log(plan["profileExplanation"]["summary"])
    plan["notes"] = notes
    (run_dir / "input-check.json").unlink(missing_ok=True)
    plan_path.write_text(collect_mod.dumps(plan), encoding="utf-8")
    plan = json.loads(plan_path.read_text(encoding="utf-8"))   # отпечаток (model.plan_id) — по записанному плану
    for stale in ("static.json", "run.json", "designer.json"):   # файлы шагов прошлого прогона не нужны и в каталоге
        (run_dir / stale).unlink(missing_ok=True)
    timings["collect"] = round(time.time() - t, 1)
    log(f"план: модулей {len(plan['modules'])}, запросов {len(plan['queries'])} ({timings['collect']} c)")
    return plan, plan_path


def _probe_step(repo: Path, cfg: dict, run_dir: Path, opts: GateOptions, plan: dict, plan_path: Path,
                gate: checks.Gate, timings: dict[str, float], log: model.Log) -> tuple[bool, str | None]:
    """Статика и пробы в копии ИБ; пробы не выполняются — решения и примечания всё равно пишутся в run.json.
    Возвращает (редакция загружена в копию ИБ, почему проверку Конфигуратором не выполнять или None)."""
    index_dir = workspace.run_dir(cfg, repo) / "cache" / "metadata"
    started = time.perf_counter()
    platform_result = None

    def completed(result: dict) -> None:
        timings["static"] = round(time.perf_counter() - started, 1)
        if opts.on_static:
            opts.on_static(result)
        errors = sum(f["severity"] == "error" for f in result["findings"])
        log(f"статика: ошибок {errors} ({timings['static']} c)")

    def overlap(finish: Callable, targets: dict) -> dict:
        nonlocal platform_result
        opts.checkpoint()

        def platform(other: checks.Gate) -> tuple[bool, str | None]:
            # runner only consumes dependents. Never publish an intermediate static.json.
            return _platform_step(repo, cfg, run_dir, opts, plan, other, timings, log, targets)

        result, platform_result = _concurrent_steps(cfg, gate, finish, completed, platform, timings)
        return result

    if _allow_overlap(opts, cfg, plan, gate):
        with ExitStack() as resources:
            static_res = _static_step(repo, cfg, run_dir, plan_path, opts.parent, gate, index_dir, resources, overlap)
        if platform_result is not None:
            return platform_result
    else:
        static_res = static_step(repo, cfg, run_dir, plan_path, opts.parent, gate, index_cache_dir=index_dir)
    completed(static_res)
    return _platform_step(repo, cfg, run_dir, opts, plan, gate, timings, log, static_res)


def _allow_overlap(opts: GateOptions, cfg: dict, plan: dict, gate: checks.Gate) -> bool:
    env = cfg["environment"]
    return (env.get("ciOverlapPlatform") is True and opts.strict_ci and opts.exclusive_checkout
            and not (opts.fast or opts.static_only or opts.vendor or opts.managed_checkout or opts.worktree
                     or opts.staged or opts.parent or opts.head_dir or opts.base_dir or env.get("connection"))
            and bool(env.get("ib")) and gate.enabled("analyzers") and plan.get("inputMode") == "revision"
            and plan.get("sourceFormat") == "designer-xml" and not plan.get("scenarioExtensions")
            and not cfg["project"].get("extension") and not plan.get("parentDigest")
            and any(m.get("reason") == "changed" for m in plan["modules"])
            and isinstance(workspace.verified_checkout.get(), checkout.Admission))


def _concurrent_steps(cfg: dict, gate: checks.Gate, finish: Callable, completed: Callable,
                      platform: Callable, timings: dict[str, float]) -> tuple[dict, tuple[bool, str | None]]:
    """The caller retains the database thread. Only the analyzer owns the static Git reader."""
    other = checks.Gate(cfg)
    other.mode = gate.mode.copy()
    other.blocked = gate.blocked.copy()
    original = gate.on_blocker
    lock = Lock()
    delivered = False

    def announce(message: str) -> None:
        nonlocal delivered
        with lock:
            if original and not delivered:
                delivered = True
                original(message)

    if original:
        other.on_blocker = gate.on_blocker = announce
    spans = {}

    def analyze() -> dict:
        spans["start"] = time.perf_counter()
        result = finish()
        spans["end"] = time.perf_counter()
        completed(result)
        return result

    try:
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="otk-static") as pool:
            future = pool.submit(copy_context().run, analyze)
            begin = time.perf_counter()
            status = platform(other)
            end = time.perf_counter()
            result = future.result()
        timings["overlap"] = round(max(0.0, min(end, spans["end"]) - max(begin, spans["start"])), 3)
        return result, status
    finally:
        gate.on_blocker = None if delivered else original


def _platform_step(repo: Path, cfg: dict, run_dir: Path, opts: GateOptions, plan: dict,
                   gate: checks.Gate, timings: dict[str, float], log: model.Log,
                   static_res: dict) -> tuple[bool, str | None]:
    env = cfg["environment"]
    static_fail = opts.fast and any(f["severity"] == "error" for f in static_res["findings"])

    def not_run(lack: str | None = None) -> None:
        """Пробы не выполнялись: решение по каждой — «нет ИБ» или lack (недостающая зависимость)."""
        full = model.with_dependents(plan, static_res)
        work = {"probes-server": full["modules"], "probes-client": full["modules"], "extcheck": full["modules"],
                "queries": plan["queries"], "scenarios": plan["scenarios"], "smoke": plan["smoke"]}
        for name, items in work.items():
            if items and lack:
                gate.lack(name, lack)
            elif items:
                gate.ready(name, {"ib": False})

    if opts.static_only:
        runner.write(run_dir, {"notes": ["пробы в базе не выполнялись: --static-only"]}, gate, plan)
        return False, None
    if not (env.get("ib") or env.get("connection")):
        not_run()
        runner.write(run_dir, {}, gate, plan)
        return False, None
    if opts.fast and static_fail:
        runner.write(run_dir, {"notes": ["пробы в базе пропущены (--fast): статика уже нашла ошибки"]}, gate, plan)
        return False, "проверка Конфигуратором пропущена (--fast): статика уже нашла ошибки"
    built, skip_designer = False, None
    t = time.time()
    try:
        run_out = runner.run(repo, plan, cfg, run_dir, workspace.tree_root(repo, plan, run_dir),
                             log=lambda m: log(f"  {m}"), gate=gate, static=static_res, defer_verify=True)
        timings.update({f"run.{k}": v for k, v in run_out["timings"].items()})
        if any(r["kind"] == "load" for r in run_out["results"]):
            skip_designer = "проверка Конфигуратором не выполнялась: выгрузка не загружается в копию ИБ"
        built = not env.get("connection")
    except edt.NoEdtcli:
        # исходники EDT, нужен экспорт, а 1cedtcli нет (правки одних модулей грузятся и без него)
        not_run(checks.DEPS["edtcli"])
        runner.write(run_dir, {"notes": runner.base_notes(plan, env)}, gate, plan)
        skip_designer = "проверка Конфигуратором не выполнялась: нет 1cedtcli для экспорта EDT"
    except InfraError as e:
        runner.write(run_dir, {"notes": runner.base_notes(plan, env),
                               "infra": [{"message": str(e), "reasonCode": e.code}]}, gate, plan)
        skip_designer = "проверка Конфигуратором не выполнялась: сбой шага run"
    timings["run"] = round(time.time() - t, 1)
    return built, skip_designer
