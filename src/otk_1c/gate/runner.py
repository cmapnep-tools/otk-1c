"""Шаг run: сборка копии ИБ, затем исполнители реестра executors.EXECUTORS (design.md §14).

run.json (schema/run.schema.json): {"timings", "notes", "results", "notChecked", "infra"} — результаты проб и
решения реестра проверок, принятые в шаге. Модули — план и зависимые модули из static.json.
"""
import json
import time
from pathlib import Path

from .. import checks, config, model
from ..errors import InfraError
from ..lang import platform_texts
from ..probes import build, executors, ext_evidence, ib_tools, revision, userbase
from ..probes.executors import com, owner_of, yaxunit
from ..probes.platform import Platform, com_progid
from ..sources import changes as changes_mod, gitdiff, layout
from . import report

RUNTIME = ("probes-server", "probes-client", "queries", "scenarios", "smoke")   # исполняют конфигурацию БД


def _announce_results(gate, plan, rows):
    if gate and gate.on_blocker and rows:
        for finding in report.collect_findings(plan, None, {"results": rows}):
            if finding["severity"] == "error":
                gate.announce(f"{finding['file'] or finding['step']}:{finding['line']} "
                              f"[{finding['rule']}] {finding['message']}")
                break


def ensure_tools(platform, run_dir, env, config_root, extra_renames=()):
    state = build.load_state(run_dir, platform.ib) or {}
    cfe = env.get("yaxunit")
    if not cfe or not Path(cfe).exists():
        raise InfraError("не задан YAxUnit: environment.yaxunit — путь к YAxUnit-*.cfe", code="no-yaxunit")
    renames = sorted(set(state.get("tools", {}).get("renames", [])) | set(extra_renames))
    version = ib_tools.tools_version(cfe, ib_tools.base_properties(config_root, getattr(platform, "bin", None)))
    current = state.get("tools", {})
    if current.get("version") == version and set(current.get("renames", [])) >= set(renames) and not extra_renames:
        return "актуальны"
    info = ib_tools.install(platform, run_dir, cfe, config_root, renames)
    state = build.load_state(run_dir, platform.ib) or {}
    state["tools"] = info
    build.save_state(run_dir, state, platform.ib)
    return f"установлены (переименования: {', '.join(renames) or 'нет'})"


def install_tools(session, platform, run_dir, env, config_root, extra_renames=()):
    """Инструменты: в своей копии — по состоянию (ensure_tools), в рабочей базе — на время проверки."""
    if session is not None and env.get("preinstalledTools") is True:
        if extra_renames:
            raise InfraError("конфликт имён предустановленного YAxUnit", code="no-yaxunit")
        return "предустановленные YAxUnit и otk"
    if session is None:
        return ensure_tools(platform, run_dir, env, config_root, extra_renames)
    cfe = env.get("yaxunit")
    if not cfe or not Path(cfe).exists():
        raise InfraError("не задан YAxUnit: environment.yaxunit — путь к YAxUnit-*.cfe", code="no-yaxunit")
    return session.install_tools(cfe, config_root, extra_renames)


def _normalize(results, modules):
    """Падения при старте — к модулю плана по имени из ошибки; одинаковые находки — один раз."""
    by_owner = {m["owner"]: m for m in modules}
    for alias, owner in platform_texts()["modules"].items():       # МодульСеанса -> SessionModule
        if owner in layout.ROOT_KINDS and owner in by_owner:
            by_owner[alias] = by_owner[owner]
    seen, out = set(), []
    for r in results:
        if not r.get("module") and r.get("owner"):
            entry = by_owner.get(owner_of(r["owner"]))
            if entry:
                r = {**r, "module": entry["path"], "owner": entry["owner"]}
        key = (r["executor"], r["kind"], r.get("module"), r.get("line"), r["outcome"], r["message"])
        if key in seen and r["outcome"] != "ok":
            continue
        seen.add(key)
        out.append(r)
    return out


def check_names(plan, cfg):
    """Имя расширения проекта и сценарных расширений не должно совпадать со служебными именами ОТК: иначе
    загрузка или возврат рабочей базы перезапишет инструмент. Проверяется до создания сеанса и загрузки."""
    extension = (cfg.get("project") or {}).get("extension")
    if extension:
        ib_tools.check_name(extension, what="расширение проекта")
    for ext in plan.get("scenarioExtensions") or ():
        if isinstance(ext, dict) and ext.get("name"):
            ib_tools.check_name(ext["name"], what="сценарное расширение")


def _same_plan_run(run_dir, plan):
    """Прежний run.json каталога прогона, если он записан для того же плана (поле plan — model.plan_id, как
    в write и report.step_for), иначе None: чужой или битый результат не перезаписываем."""
    try:
        saved = json.loads((Path(run_dir) / "run.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return saved if isinstance(saved, dict) and saved.get("plan") == model.plan_id(plan) else None


def _reject_input_change(run_dir, out, gate, plan, error):
    """Отдельный run: входы разошлись с планом — записать отрицательный run.json вместо прежнего зелёного
    результата того же плана. Причины из out (например, restore-failed) сохраняются, к ним добавляется
    input-changed без дублей: report увидит сбой и не примет старый результат за свежий."""
    invalid = {**(out or {}), "infra": list((out or {}).get("infra") or [])}
    if not any(isinstance(item, dict) and item.get("reasonCode") == "input-changed" for item in invalid["infra"]):
        invalid["infra"].append({"message": str(error), "reasonCode": "input-changed"})
    return write(run_dir, invalid, gate, plan)


def run(repo, plan, cfg, run_dir, tree_root, log=print, gate=None, static=None, *, defer_verify=False):
    """Шаг run. environment.connection — рабочая база пользователя (userbase.py): всё, что ОТК в неё
    поставил, после проверки возвращается к прежнему виду — и при сбое тоже. gate (checks.Gate) — какие
    проверки выполнять; без него — по [checks] настроек. static — результат шага static (зависимые модули)."""
    gate = gate or checks.Gate(cfg)
    env = cfg["environment"]
    check_names(plan, cfg)
    own = plan
    try:
        parent_root = config.parent_dir(repo, cfg)       # один разрешённый каталог для сверки и исполнения
        changes_mod.verify_plan_inputs(repo, plan, parent=parent_root)
    except InfraError as e:
        if not defer_verify and e.code == "input-changed":
            previous = _same_plan_run(run_dir, own)
            if previous is not None:             # прежние причины (restore-failed и др.) не теряем
                infra = previous.get("infra")
                _reject_input_change(run_dir, {"infra": list(infra) if isinstance(infra, list) else []},
                                     gate, own, e)
        raise
    plan = model.with_dependents(plan, static)       # run.json — с отпечатком плана collect

    def finish(out):
        # В gate финальная сверка выполняется после designer, здесь — после восстановления ИБ.
        if not defer_verify:
            try:
                changes_mod.verify_plan_inputs(repo, own, parent=parent_root)
            except InfraError as e:
                if e.code == "input-changed":
                    _reject_input_change(run_dir, out, gate, own, e)
                raise
        return write(run_dir, out, gate, own)

    if not env.get("connection"):
        out = _run(repo, plan, cfg, run_dir, tree_root, log, gate=gate, _inputs_checked=True,
                   parent_root=parent_root)
        return finish({**out, "notes": base_notes(plan, env) + out["notes"]})
    session = userbase.Session(Platform(env, Path(run_dir)), run_dir, bool(env.get("keepTools", False)), log)
    session.platform.unlock()             # база занята (Конфигуратор, сеанс) — не начинать, ничего не трогать
    try:
        out = _run(repo, plan, cfg, run_dir, tree_root, log, session, gate, _inputs_checked=True,
                   parent_root=parent_root)
    except BaseException as e:
        restore(session, log, e)
        raise
    out["notes"] = base_notes(plan, env) + out["notes"]
    restored = restore(session, log)
    out["notes"].append(restored)
    if session.unrestored:                # проверка прошла, а база не возвращена — не зелёный прогон
        out["infra"] = out.get("infra", []) + [{"message": restored, "reasonCode": "restore-failed"}]
    return finish(out)


def restore(session, log, error=None):
    """Вернуть рабочую базу (userbase.Session.restore), текст итога. error — сбой проверки: база не
    возвращена — InfraError restore-failed с обеими причинами вместо исходной."""
    restored = session.restore()
    log(restored)
    if error is not None and session.unrestored:
        raise InfraError(f"{restored}; до этого проверка прервалась: {error}", code="restore-failed") from error
    return restored


def base_notes(plan, env=None):
    """Примечание шага run без git с «было» (контракт загрузки — build.build_dirs). В рабочей базе
    (environment.connection) без loadProject проект не загружается; с loadProject = true частичная загрузка
    тоже считает базу содержащей «было»."""
    env = env or {}
    if not plan.get("baseDir") or plan.get("vendor"):
        return []
    if not env.get("connection"):
        return ["копия ИБ считается загруженной выгрузкой «было» (--base-dir): загружены только отличия"]
    if env.get("loadProject"):
        return ["рабочая база считается содержащей выгрузку «было» (--base-dir): загружены только отличия"]
    return []


def write(run_dir, out, gate, plan):
    """run.json: результат шага, решения реестра проверок с прошлого файла шага и отпечаток плана (plan —
    план collect, без зависимых). Пробы не выполнялись (нет копии ИБ, --static-only, сбой) — out без
    результатов: решения и примечания всё равно в run.json."""
    out = {**model.header("run", internal=True), "timings": {}, "notes": [], "results": [],
           "extCheck": {"modules": [], "contexts": [], "coverage": []}, **out}
    taken = gate.take()
    out["notChecked"] = out.get("notChecked", []) + taken["notChecked"]
    out["infra"] = out.get("infra", []) + taken["infra"]
    out["plan"] = model.plan_id(plan)
    Path(run_dir).mkdir(parents=True, exist_ok=True)
    (Path(run_dir) / "run.json").write_text(json.dumps(out, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return out


def _build(repo, plan, cfg, run_dir, tree_root, platform, session):
    """Копия ИБ с проверяемой редакцией: рабочая база, выгрузка без git или редакция git."""
    env, src = cfg["environment"], plan["source"]
    extension = cfg["project"].get("extension")
    if plan.get("vendor"):                # gate --vendor: проверяемая редакция — сама конфигурация ИБ
        platform.unlock()
        return {"action": "проверяемая редакция — конфигурация ИБ (--vendor): загрузка не нужна"}
    if session and extension:
        return session.load_project_extension(Path(tree_root) / src, extension)
    if session and not env.get("loadProject"):
        platform.unlock()                 # база занята — проверка не начинается
        return {"action": "рабочая база: загрузка основной конфигурации отключена"}
    if plan.get("headDir"):               # без git: контракт — в копии уже «было» (build.build_dirs)
        return build.build_dirs(plan, platform, run_dir, extension=extension)
    return build.build(repo, plan["headSha"] or gitdiff.rev(repo, "HEAD"), src, tree_root, platform, run_dir,
                       extension=extension)


def has_yaxunit(env):
    cfe = env.get("yaxunit")
    return bool(env.get("connection") and env.get("preinstalledTools") is True) or bool(cfe and Path(cfe).exists())


def runtime_targets(plan, gate, env=None, platform=None, have=None, com_check=None):
    """Проверки RUNTIME, у которых есть фактические цели в плане, которые включены и чьи зависимости доступны:
    они реально исполнят код базы. Без запуска исполнителей и установки расширений — те же условия, что у
    select исполнителей (Com.select/Com.run, Probes.select/run, build_items, Smoke.select, Scenarios.select и
    Gate.ready). Цели берутся у исполнителей (execution_targets), have — какие зависимости есть
    ({"ib", "yaxunit", "com"}), com_check() — проверить COM-соединение (результат кешируется)."""
    available = list(plan.get("contextsAvailable") or ())
    modules = list(plan.get("modules") or ())
    ec_off = "ExternalConnection" not in available
    accessible = ([m for m in modules if m.get("contexts") != ["ExternalConnection"]]
                  if ec_off else modules)
    needed = {name for executor in executors.EXECUTORS
              for name, present in executor.execution_targets(plan).items() if present}
    enabled = {name: name in needed and gate.enabled(name) for name in gate.mode}

    def strategy(m):
        return (m.get("probe") or {}).get("strategy")

    def yax_server_entry(m):
        """YAxUnit реально построит серверную пробу build_items по переданному модулю (server_plain):
        стратегия должна давать серверный элемент — missing-method/create-object; needsPlainServerProbe сам
        пробу не гарантирует, get-form строит только клиентский элемент, session-start идёт через
        probes-client. needsPlainServerProbe-модуль передаёт Com.select, suitable вне контекста только
        внешнего соединения — запасной путь Com.run."""
        if strategy(m) not in ("missing-method", "create-object"):
            return False
        return bool(m.get("needsPlainServerProbe")) or (
            bool(com.suitable(m)) and m.get("contexts") != ["ExternalConnection"])

    yax_server = any(yax_server_entry(m) for m in accessible)
    # COM-цели (любой непустой server Com.select — suitable, needsPlainServerProbe, ExternalConnectionModule —
    # и полные queries): при запуске COM открывает сеанс (Connect), даже если COM-проба модуля не строится
    # (needsPlainServerProbe/session-start) — исполняется стартовый код базы
    com_server = "probes-server" in needed
    queries = "queries" in needed
    env = env or {}
    if have is None:
        have = {"ib": True, "yaxunit": has_yaxunit(env) if env else True}
    ib_ok = bool(have.get("ib", True))
    yaxunit_ok = bool(have.get("yaxunit"))
    yax_ok = ib_ok and yaxunit_ok
    # COM — по тем же условиям, что Com.select: внешнее соединение доступно, сервер не на YAxUnit и есть
    # включённая цель probes-server (любой непустой server) или полные queries; проверяется, только когда
    # без него цель не доказана YAxUnit
    server_auto = env.get("executors", {}).get("server", "auto") != "yaxunit"
    com_ok = bool(have.get("com"))
    yax_server_ok = yax_ok and yax_server
    need_com = not ec_off and server_auto and (
        (enabled["probes-server"] and com_server and not yax_server_ok)
        or (enabled["queries"] and queries and not yax_ok))
    if need_com and not com_ok:
        if com_check is not None:
            com_ok = bool(com_check())
        elif platform is not None and env:
            progid = env.get("comConnector") or com_progid(platform.bin)
            com_ok = bool(com.available(progid)[0])
    com_exec = not ec_off and server_auto and com_ok
    server_ok = ib_ok and ((com_exec and com_server) or (yaxunit_ok and yax_server))
    queries_ok = ib_ok and (yaxunit_ok or com_exec)
    possible = {
        "probes-server": enabled["probes-server"] and server_ok,
        "probes-client": enabled["probes-client"] and yax_ok,
        "queries": enabled["queries"] and queries_ok,
        "scenarios": enabled["scenarios"] and yax_ok,
        "smoke": enabled["smoke"] and yax_ok,
    }
    return [name for name in RUNTIME if possible.get(name)]


def db_config_changed(platform, progid):
    """КонфигурацияИзменена() через COM: основная конфигурация ИБ не применена к БД, и пробы исполнения проверили
    бы прежний код из БД. None — проверить не удалось (нет COM, вход, сбой подключения)."""
    try:
        import win32com.client
        auth = f'Usr="{platform.user}";Pwd="{platform.password}";' if platform.user else ""
        conn = win32com.client.Dispatch(progid).Connect(platform.com_connection() + auth)
        changed = bool(conn.КонфигурацияИзменена())
        del conn
        return changed
    except Exception:  # noqa: BLE001 - pywin32, коннектор, вход: судить нельзя
        return None


def _apply_db_config(ctx, session, runtime=RUNTIME):
    """Без загрузки ОТК (--vendor, рабочая база без loadProject) основную конфигурацию мог изменить разработчик, не
    обновив БД. Копия ИБ — /UpdateDBCfg (и когда проверить не удалось); рабочая база не меняется — перед пробами
    исполнения сверяется изменённый набор редакции проекта (revision_state по source_root, кроме --vendor) и что
    основная конфигурация к ней применена (КонфигурацияИзменена), иначе намеченные проверки исполнения (runtime)
    «не проверено». Возвращает примечание или None."""
    platform = ctx.platform
    platform.unlock()
    progid = ctx.env.get("comConnector") or com_progid(platform.bin)
    if not session:
        changed = db_config_changed(platform, progid)
        if changed is False:
            return None
        rc, sec, out = platform.update_db()
        if rc:
            raise InfraError(f"обновление конфигурации БД: rc={rc} {out[-500:]}", code="platform-failed")
        ctx.timings["update"] = sec
        why = "основная конфигурация не была применена к БД" if changed else "проверить применение не удалось (COM)"
        return f"конфигурация БД копии обновлена ({round(sec, 1)} c): {why}"
    # --vendor: head — выгрузка самой ИБ (статусы A/D — отличие от поставщика, не от базы): только КонфигурацияИзменена
    state = None if ctx.plan.get("vendor") else revision.revision_state(
        platform, ctx.source_root, ctx.plan, ctx.repo, ctx.run_dir)
    if state is not None and state.seconds:
        note = f"сверка редакции: частичная выгрузка из рабочей базы {round(state.seconds, 1)} c"
        ctx.timings["revisionDump"] = round(state.seconds, 1)
        ctx.notes.append(note)
        ctx.log(note)
    # проверка «применено к БД» — после выгрузки (остаточная гонка: сторонний Конфигуратор/EDT может менять базу);
    # при расхождении или неподтверждённой редакции её не выполняем: подключение к базе через COM (Connect) или
    # серверный тест YAxUnit могли бы исполнить стартовый код старой базы до блока
    confirmed = state is None or state.status == "present"
    via_yax = ctx.env.get("executors", {}).get("server") == "yaxunit"
    changed = None
    if confirmed and via_yax:
        started = time.perf_counter()
        if ctx.env.get("preinstalledTools") is True or platform.ibcmd_usable():
            ctx.ensure_tools()
            changed = yaxunit.application_changed(platform, ctx.run_dir)
        else:
            ctx.notes.append("допуск YAxUnit требует ibcmd для файловой ИБ или preinstalledTools = true")
        ctx.timings["admissionYax"] = round(time.perf_counter() - started, 3)
    elif confirmed:
        changed = db_config_changed(platform, progid)
    ctx.admission = {
        "provider": ("yaxunit" if via_yax else "com") if confirmed else None,
        "revision": state.status if state else "vendor",
        "application": ("not-checked" if not confirmed else "unknown" if changed is None
                        else "pending" if changed else "applied"),
        "compared": len(state.compared) if state else 0,
        "mismatched": len(state.mismatched) if state else 0,
        "unchecked": len(state.unchecked) if state else 0,
        "reasonCode": None,
    }
    if changed is False:
        return None
    if state is not None and not confirmed:
        if state.status == "mismatch":
            reason = ("база не содержит редакцию проекта (сравнены только изменённые файлы плана): "
                      f"{state.describe()}")
            note = "изменённые файлы проекта не совпали с рабочей базой: пробы исполнения не выполнялись"
        else:
            reason = ("редакция проекта не подтверждена (сравниваются только изменённые файлы плана): "
                      f"{state.describe()}")
            note = "изменённый набор проекта в рабочей базе не подтверждён: пробы исполнения не выполнялись"
        code = "revision-missing"
    elif changed is True:
        reason = ("основная конфигурация рабочей базы не применена к БД (КонфигурацияИзменена): "
                  "пробы исполнили бы прежний код — обновите конфигурацию базы данных")
        code = "base-not-applied"
        note = "конфигурация БД рабочей базы не обновлена: пробы исполнения не выполнялись"
    else:
        provider = "YAxUnit" if via_yax else "COM"
        reason = (f"применение конфигурации к БД не проверить ({provider}): пробы исполнили бы "
                  "неизвестный код — проверьте обновление базы и настройки подключения")
        code = "base-check-failed"
        note = (f"применение конфигурации рабочей базы к БД не проверено ({provider}): "
                "пробы исполнения не выполнялись")
    ctx.admission["reasonCode"] = code
    for name in runtime:
        ctx.gate.block(name, reason, code)
    return note


def _run(repo, plan, cfg, run_dir, tree_root, log=print, session=None, gate=None, *, _inputs_checked=False,
         parent_root=None):
    """Сборка копии ИБ, затем исполнители реестра executors.EXECUTORS по порядку: сначала каждый выбирает
    своё (решения реестра проверок — в порядке реестра), затем выполняет выбранное и переданное ему."""
    env = cfg["environment"]
    if not _inputs_checked:
        check_names(plan, cfg)
        parent_root = config.parent_dir(repo, cfg)
        changes_mod.verify_plan_inputs(repo, plan, parent=parent_root)
    run_dir = Path(run_dir)
    platform = session.platform if session else Platform(env, run_dir)
    extension = (cfg.get("project") or {}).get("extension")
    source_root = Path(tree_root) / plan["source"]
    parent_root = Path(parent_root) if parent_root is not None else None
    # parent (основная конфигурация) нужен только расширению; у основной конфигурации проверяется source_root
    uses_parent = bool(extension and parent_root)
    config_root = parent_root if uses_parent else source_root
    # выгрузка новее платформы не загрузится («Неизвестная версия формата»): сказать это до сборки копии ИБ
    ib_tools.require_format(config_root, getattr(platform, "bin", None))

    t = time.time()
    try:
        b = _build(repo, plan, cfg, run_dir, tree_root, platform, session)
    except build.LoadError as e:
        # выгрузка не загружается из-за ошибок в файлах: это находки; пробы без загруженной редакции невозможны
        results = [{"executor": "build", "kind": "load", "module": rel, "owner": rel, "context": "Designer",
                    "outcome": "compile-error", "message": message, "line": None} for rel, message in e.errors]
        _announce_results(gate, plan, results)
        log(f"сборка: ошибки загрузки выгрузки ({len(results)})")
        return {"timings": {"build": round(time.time() - t, 1)},
                "notes": ["пробы не выполнялись: выгрузка не загружается в копию ИБ"], "results": results,
                "extCheck": {"modules": [], "contexts": [], "coverage": []}}
    ctx = executors.RunContext(
        repo, plan, cfg, run_dir, tree_root, config_root, platform, gate or checks.Gate(cfg),
        install=lambda renames: install_tools(session, platform, run_dir, env, config_root, renames),
        session=session, log=log, designer_dump=None if uses_parent else b.get("dump"))
    ctx.timings["build"] = round(time.time() - t, 1)
    if "ibDump" in b:                     # модули EDT без экспорта
        ctx.timings["ibDump"] = b["ibDump"]
        edt_note = f", без экспорта EDT: выгрузка ИБ {b['ibDump']} c)"
    else:
        edt_note = f", экспорт EDT {b['export']} c)" if b.get("export") else ")"
    for key in ("edtNote", "loadNote"):
        if b.get(key):
            ctx.notes.append(b[key])
            log(f"сборка: {b[key]}")
    log(f"сборка: {b['action']} ({ctx.timings['build']} c" + edt_note)
    ctx.have.update({"ib": True, "yaxunit": has_yaxunit(env)})
    if plan.get("vendor") or (session and not extension and not env.get("loadProject")):
        def probe_com():
            if ctx.com_probe is None:
                progid = env.get("comConnector") or com_progid(platform.bin)
                ctx.com_probe = com.available(progid)
            return ctx.com_probe[0]

        targets = (runtime_targets(plan, ctx.gate, env, platform, ctx.have, probe_com) if session
                   else ())
        if not session or targets:           # без намеченных проверок исполнения сверка не нужна (и копия не меняется)
            note = _apply_db_config(ctx, session, targets)
            if note:
                ctx.notes.append(note)
                log(f"сборка: {note}")

    chosen = [(ex, ex.select(ctx)) for ex in executors.EXECUTORS]
    evidence = ext_evidence.active.get()
    if evidence and any(ex.name == "extcheck" and items for ex, items in chosen):
        started = time.perf_counter()
        evidence.prepare(ctx, b["action"])
        ctx.timings["extcheck.prepare"] = round(time.perf_counter() - started, 3)
    for ex, items in chosen:
        if not (items or ctx.handed.get(ex.name)):
            continue
        t = time.time()
        res, note = ex.run(ctx, items)
        _announce_results(ctx.gate, plan, res)
        ctx.results += res
        if note:
            ctx.notes.append(note)
        ctx.timings[ex.name] = round(ctx.timings.get(ex.name, 0) + time.time() - t, 1)

    for m in plan["modules"]:
        contexts = set(m.get("contexts", []))
        done = set(ctx.covered.get(m["path"]) or ())   # контексты, где канарейка доказала компиляцию

        for c in m.get("uncovered", []):
            # extcheck снимает запись только по своей паре «модуль × контекст»; запись «*» (модуль без пробы) —
            # если покрыты все контексты модуля (у модуля с неизвестными контекстами покрыть нечего)
            if c["context"] in done or c["context"] == "*" and contexts and contexts <= done:
                continue
            ctx.results.append({"executor": "plan", "kind": "uncovered", "module": m["path"], "owner": m["owner"],
                                "context": c["context"], "needs": c["needs"], "outcome": "skipped",
                                "message": c["reason"], "line": None})
    # extCheck — чем прогон закрыл «не покрыто»: без него report не отличит модули, проверенные расширенной
    # проверкой (у них нет ни результатов, ни записей), от непроверенных (--static-only). coverage — пары
    # «модуль × контекст»: канарейка в выводе Конфигуратора подтверждает компиляцию только своего режима
    return {**({"dbAdmission": ctx.admission} if ctx.admission else {}),
            "timings": ctx.timings, "notes": ctx.notes, "results": _normalize(ctx.results, plan["modules"]),
            "extCheck": {"modules": sorted(ctx.covered), "contexts": sorted(ctx.ext_contexts),
                         "coverage": [{"module": path, "contexts": sorted(found)}
                                      for path, found in sorted(ctx.covered.items())]}}
