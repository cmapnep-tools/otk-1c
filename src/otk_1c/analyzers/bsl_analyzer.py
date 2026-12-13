"""bsl-analyzer до и после: новые замечания в изменённых модулях с моделью всей конфигурации.

В отличие от BSL LS (bslls.py: частичная раскладка) bsl-analyzer видит всё дерево редакции: «после» — само
дерево, разбор ограничен изменёнными модулями (`--changed-files`); «до» — зеркало того же дерева, где каталоги
неизменённых объектов — ссылки (junction), а изменённые объекты скопированы и их модули возвращены к базовой
редакции. Так старое семантическое замечание (неизвестный метод, поле) остаётся старым. Замер (20 модулей):
ERP — зеркало 6,5 с (жёсткие ссылки на 122 тыс. файлов — 171 с), прогон 73 с холодный / 32 с с кэшем `-w`;
12 тыс. файлов — 9 / 4 с. Замечание сравнивается так же, как у BSL LS: (правило, текст, строка без пробелов).

Родные настройки анализатора пишет адаптер во временный каталог: основа — bsl-analyzer.toml или
.bsl-language-server.json репозитория, поверх — настройки otk.toml (минимальная платформа, предупреждения
совместимости); своего файла нет — встроенный набор (критические правила BSL LS и семантика).

Формат EDT не поддерживается (0.4.6): метаданные .mdo не загружаются (объектов метаданных 0), в проект
попадают одни модули, а защищённый модуль (не UTF-8) обрывает прогон.
"""
import collections
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tomllib
from pathlib import Path
from urllib.parse import unquote

from ..sources import layout, workspace
from . import bsl_ls, bsla_cache, process, sarif

# Семантика по модели конфигурации — то, чего нет у BSL LS по частичной раскладке. Пока сверка на контрольных
# дефектах не показала, какие из них не дают ложных, — warn (FAIL_CODES — общие с BSL LS)
SEMANTIC = ("UnresolvedMethodCall", "UnresolvedBareCall", "MismatchedArgCount", "UnresolvedField",
            "UnknownFieldInQuery", "QueryToMissingMetadata", "UnavailableInEnvironment", "TypeMismatch",
            "PlatformMemberNewerThanMinVersion",
            "PlatformMemberHiddenByCompatibilityMode")
COMPAT_RULE = "PlatformMemberHiddenByCompatibilityMode"
# поля родного файла, которые задаёт адаптер (состав исходников — аргументами командной строки)
OWN_SECTIONS = ("source",)
TIMEOUT = 1800
CHANGED_FILES_MAX = 24000   # символов списка --changed-files: с путями и ключами — в пределах командной строки
_NOT_FOUND = re.compile(r"не найден[а-я]* у '([^']+)'")


def rule_ids(exe):
    """Правила анализатора: `rules list` -> [id]."""
    r = process.run([str(exe), "rules", "list"], timeout=120)
    return re.findall(r"^\s+(\w+)\s+\[(?:enabled|disabled)\]", r.stdout.decode("utf-8", "replace"), re.M)


def _toml_value(v):
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return repr(v)
    if isinstance(v, list):
        return "[" + ", ".join(_toml_value(x) for x in v) + "]"
    return json.dumps(str(v), ensure_ascii=False)     # строка JSON — допустимая базовая строка TOML


def dump_toml(data, prefix=""):
    """Словарь -> текст TOML (скаляры, списки, вложенные таблицы)."""
    lines, tables = [], []
    for k, v in data.items():
        key = k if re.fullmatch(r"[A-Za-z0-9_-]+", k) else json.dumps(k, ensure_ascii=False)
        (tables if isinstance(v, dict) else lines).append((key, v))
    out = [f"{k} = {_toml_value(v)}" for k, v in lines]
    for k, v in tables:
        name = f"{prefix}.{k}" if prefix else k
        out += ["", f"[{name}]", dump_toml(v, name)]
    return "\n".join(out).strip("\n")


def native_config(repo, env, rules):
    """Родные настройки: (словарь bsl-analyzer.toml, источники {настройка: откуда}). rules — все id анализатора."""
    repo = Path(repo)
    data, sources = {}, {}
    own_toml, own_json = repo / "bsl-analyzer.toml", repo / ".bsl-language-server.json"
    params = None
    if own_toml.exists():
        with open(own_toml, "rb") as f:
            data = {k: v for k, v in tomllib.load(f).items() if k not in OWN_SECTIONS}
        sources["основа"] = own_toml.name
    elif own_json.exists():
        try:
            legacy = json.loads(own_json.read_text(encoding="utf-8-sig")).get("diagnostics", {})
        except ValueError:
            legacy = {}
        given = legacy.get("parameters", {})
        # mode: only — включено только перечисленное; иначе перечисленное поверх умолчаний анализатора
        params = {r: False for r in rules} if legacy.get("mode") == "only" else {}
        params.update({k: v for k, v in given.items() if isinstance(v, (bool, dict))})
        sources["основа"] = f"{own_json.name} (diagnostics.parameters)"
    else:
        wanted = set(bsl_ls.CRITICAL) | set(SEMANTIC)
        params = {r: r in wanted for r in rules}
        sources["основа"] = "встроенный набор (критические правила и семантика)"
    problem = validate_diagnostics(data)
    if problem:
        raise ValueError(problem)
    if params is not None:
        data.setdefault("diagnostics", {})["parameters"] = params
    if env.get("minPlatform"):
        data["min_platform_version"] = str(env["minPlatform"])
        sources["min_platform_version"] = "otk.toml: environment.minPlatform"
    if env.get("compatWarnings", True) is False:
        data.setdefault("diagnostics", {}).setdefault("parameters", {})[COMPAT_RULE] = False
        sources[COMPAT_RULE] = "otk.toml: environment.compatWarnings = false"
    return data, sources


def _link_dir(src, dest):
    if sys.platform == "win32":
        import _winapi
        _winapi.CreateJunction(str(src), str(dest))
    else:
        os.symlink(src, dest, target_is_directory=True)


def _link_file(src, dest):
    # Creating and removing a hardlink changes the verified input's change time.
    if workspace.verified_checkout.get() is not None:
        shutil.copyfile(src, dest)
        return
    try:
        os.link(src, dest)
    except OSError:
        shutil.copyfile(src, dest)


def mirror(root, dest, owners, skip=()):
    """Зеркало дерева root в dest: каталоги объектов — ссылки, owners — {(коллекция, имя)} — копии, skip — такие же
    пары, которых в зеркале нет; файлы — жёсткие ссылки (в них не пишем). Возвращает dest."""
    root, dest = Path(root), Path(dest)
    dest.mkdir(parents=True)
    colls = {c for c, _ in owners} | {c for c, _ in skip}
    for e in os.scandir(root):
        target = dest / e.name
        if e.is_dir() and e.name in colls:
            target.mkdir()
            for o in os.scandir(e.path):
                if (e.name, o.name) in skip:
                    continue
                if (e.name, o.name) in owners:
                    (shutil.copytree if o.is_dir() else shutil.copyfile)(o.path, target / o.name)
                elif o.is_dir():
                    _link_dir(o.path, target / o.name)
                else:
                    _link_file(o.path, target / o.name)
        elif e.is_dir():
            _link_dir(e.path, target)
        else:
            _link_file(e.path, target)
    return dest


def is_link(path):
    """Ссылка на каталог (junction или символьная): Path.is_junction — только с Python 3.12."""
    st = os.lstat(path)
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0)
                                            & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


def remove_mirror(dest):
    """Удаляет зеркало: ссылки на каталоги снимаются, их цели не трогаются."""
    dest = Path(dest)
    if not dest.exists():
        return
    for e in os.scandir(dest):
        p = Path(e.path)
        if is_link(p):
            try:
                os.rmdir(p)     # junction и символьная ссылка на каталог (Windows) — без захода внутрь
            except OSError:
                p.unlink()
        elif e.is_dir(follow_symlinks=False):
            remove_mirror(p)
        else:
            p.unlink()
    dest.rmdir()


def _write(path, text):
    """Новый файл вместо прежнего: прежний мог быть жёсткой ссылкой на исходник."""
    if path.exists():
        path.unlink()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\xef\xbb\xbf" + text.encode("utf-8"))


def _uri_path(uri):
    p = unquote(uri)
    for pre in ("file://", "//?/", "\\\\?\\"):
        if p.startswith(pre):
            p = p[len(pre):]
    p = p.replace("\\", "/")
    return p[1:] if re.match(r"^/[A-Za-z]:/", p) else p


def _result_path(uri, base, selected):
    """Match live and replayed locations to the spelling in the plan."""
    invalid = "SARIF: невозможно разрешить URI результата"
    if not isinstance(uri, str):
        raise ValueError(invalid)
    raw = _uri_path(uri)
    if not Path(raw).is_absolute() and not re.match(r"^[A-Za-z]:/", raw):
        raise ValueError(invalid)
    path = Path(os.path.normpath(raw))
    rel = path.relative_to(base) if path.is_relative_to(base) else None
    if rel is not None and (not selected or rel in selected):
        return selected.get(rel, rel.as_posix())
    if os.name == "nt":
        # A Windows analyzer can report an 8.3 alias of the workspace or a module.
        try:
            path = path.resolve()
        except (OSError, RuntimeError, ValueError):
            raise ValueError(invalid) from None
        if path.is_relative_to(base):
            rel = path.relative_to(base)
    return selected.get(rel, rel.as_posix()) if rel is not None else None


def parse_sarif(report, root, rels=()):
    """SARIF -> {rel: [{code, message, line}]} для файлов под root."""
    base = Path(root).resolve()
    selected = {Path(rel): rel for rel in rels}
    if len(selected) != len(rels):
        raise ValueError("SARIF: неоднозначные пути модулей")
    out = {}
    data = json.loads(Path(report).read_text(encoding="utf-8"))
    for run in sarif.completed_runs(data):
        for r in run["results"]:
            loc = (r.get("locations") or [{}])[0].get("physicalLocation", {})
            rel = _result_path(loc.get("artifactLocation", {}).get("uri", ""), base, selected)
            if rel is None:
                continue
            out.setdefault(rel, []).append(
                {"code": r["ruleId"], "message": r.get("message", {}).get("text", ""),
                 "line": loc.get("region", {}).get("startLine", 1) - 1})
    return out


def _analyze(exe, root, rels, cfg_path, cache, out, extension=None, parent=None, timeout=TIMEOUT):
    """Один прогон по дереву root, ограниченный модулями rels: ({rel: [замечания]}, None) или (None, причина)."""
    shutil.rmtree(out, ignore_errors=True)
    cmd = [str(exe), "analyze", "-q", "--incremental", "-s", str(root), "-c", str(cfg_path),
           "-w", str(cache), "-r", "sarif", "-o", str(out)]
    workers = os.environ.get("BSL_ANALYZER_WORKERS")
    if workers:
        if not re.fullmatch(r"[1-9][0-9]*", workers):
            return None, "BSL_ANALYZER_WORKERS: ожидается положительное целое число"
        cmd += ["--workers", workers]
    changed = ",".join(rels)
    # Запятая в пути ломает список, а длинный список не помещается в командную строку Windows.
    if len(changed) <= CHANGED_FILES_MAX and all("," not in rel for rel in rels):
        cmd += ["--changed-files", changed]
    if extension:
        cmd += ["--extension", f"{extension}={root}"] + (["--configuration-root", str(parent)] if parent else [])
    else:
        cmd += ["--no-extensions", "--no-externals"]
    try:
        r = process.run(cmd, timeout=timeout, overrides={"BSL_MCP_BROKER": "0"})
    except subprocess.TimeoutExpired:
        return None, f"не уложился в {timeout} с (environment.bslAnalyzerTimeout)"
    report = Path(out) / "bsl-analyzer.sarif"
    if r.returncode or not report.exists():
        reason = "отчёт SARIF не создан"
        if r.returncode:
            reason = "анализатор завершился с ошибкой"
            oom = rb"(?im)^\s*(?:memory allocation (?:of \d+ bytes )?failed|out of memory)\s*$"
            if any(re.search(oom, stream) for stream in (r.stdout, r.stderr)):
                reason = "нехватка памяти (memory allocation failed)"
        log = Path(out).with_suffix(".log")
        try:
            log.parent.mkdir(parents=True, exist_ok=True)
            log.write_bytes(b"stdout:\n" + r.stdout + b"\nstderr:\n" + r.stderr)
        except OSError:
            detail = "локальный журнал записать не удалось"
        else:
            detail = f"локальный журнал {log}"
        return None, f"{reason}, код завершения {r.returncode}. {detail}"
    try:
        return parse_sarif(report, root, rels), None
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        return None, f"Некорректный отчёт SARIF: {exc}"


def protected_modules(root):
    """Имена общих модулей без исходников (Ext/Module.bin): вызовы их методов анализатор не разрешает."""
    common = Path(root) / "CommonModules"
    if not common.is_dir():
        return set()
    return {d.name.lower() for d in common.iterdir()
            if (d / "Ext" / "Module.bin").exists() and not (d / "Ext" / "Module.bsl").exists()}


def validate_diagnostics(data):
    diagnostics = data.get("diagnostics", {})
    if not isinstance(diagnostics, dict):
        return "Некорректная настройка diagnostics: ожидается таблица"
    if not isinstance(diagnostics.get("parameters", {}), dict):
        return "Некорректная настройка diagnostics.parameters: ожидается таблица"
    return None


def configure_critical(data, rules, required, complete):
    problem = validate_diagnostics(data)
    if problem:
        return problem
    if not required:
        return None
    unknown = set(required) - set(rules)
    if unknown or not complete:
        return "Недоступны правила или изменённые модули: " + ", ".join(sorted(unknown))
    params = data.setdefault("diagnostics", {}).setdefault("parameters", {})
    for rule in required:
        if not isinstance(params.get(rule), dict):
            params[rule] = True
    return None


def _has_profile_findings(after, selected, critical_rules, critical):
    return any((d["code"] in critical_rules) == critical
               for rel in selected for d in after.get(rel, []))


def _analyze_profiles(exe, tree, selected, cfg_path, critical_cfg, cache, work, side,
                      extension, parent, timeout, critical_rules, after):
    ordinary_needed = (side == "after" or critical_cfg is None
                       or _has_profile_findings(after, selected, critical_rules, False))
    critical_needed = side == "after" or _has_profile_findings(after, selected, critical_rules, True)
    found = {}
    if ordinary_needed:
        found, error = _analyze(exe, tree, selected, cfg_path, cache / side, work / ("out-" + side),
                                extension, parent, timeout)
        if error:
            return None, error
    if critical_cfg is None:
        return found, None
    critical = {}
    if critical_needed:
        critical, error = _analyze(exe, tree, selected, critical_cfg, cache / (side + "-critical"),
                                   work / ("out-" + side + "-critical"), extension, parent, timeout)
        if error:
            return None, f"критический профиль: {error}"
    merged = {}
    for rel in found.keys() | critical.keys():
        merged[rel] = ([d for d in found.get(rel, []) if d["code"] not in critical_rules]
                       + [d for d in critical.get(rel, []) if d["code"] in critical_rules])
    return merged, None


def _critical_profile(data, work, critical_rules):
    critical_cfg = None
    analysis = data.get("analysis", {})
    filters_authors = isinstance(analysis, dict) and "ignored_authors" in analysis
    if critical_rules and ("baseline" in data["diagnostics"] or filters_authors):
        # Базовая линия и список авторов действуют только для обычных замечаний.
        critical_data = {**data, "diagnostics": dict(data["diagnostics"])}
        critical_data["diagnostics"].pop("baseline", None)
        if filters_authors:
            critical_data["analysis"] = {k: v for k, v in analysis.items() if k != "ignored_authors"}
        critical_cfg = work / "bsl-analyzer-critical.toml"
        critical_cfg.write_text(dump_toml(critical_data) + "\n", encoding="utf-8")
    return critical_cfg


def _baseline(session, modules, root, work, rels, texts, had, analyze, after):
    if session and "before" in session.reports:
        if had != [m["path"] for m in modules if m.get("status") != "A"]:
            return None, "Missing baseline input for cached SARIF"
        if had:
            return analyze(work / "before", had, "before", after)
    if not had:
        return {}, None
    owners = {tuple(r.split("/")[:2]) if r.count("/") >= 2 else tuple(r.split("/")) for r in rels}
    mroot = mirror(root, work / "before", owners)
    try:
        for rel in rels:
            if texts.get(rel) is None:
                (mroot / rel).unlink(missing_ok=True)
            else:
                _write(mroot / rel, texts[rel])
        return analyze(mroot, had, "before", after)
    finally:
        remove_mirror(mroot)


def run(exe, work_dir, cache_dir, root, modules, read_base, read_head, env, repo, lay=layout.DESIGNER,
        extension=None, parent=None, excluded=None, critical_rules=()):
    """root — дерево проверяемой редакции (каталог выгрузки), modules — изменённые модули плана, read_base /
    read_head(rel) -> текст. extension — имя расширения (root — его выгрузка), parent — основная конфигурация.
    Возвращает (findings, info)."""
    if lay.format != layout.DESIGNER.format:
        return [], {"skipped": "формат EDT bsl-analyzer не поддерживает (метаданные .mdo не загружаются)"}
    excluded = excluded or (lambda rel: False)
    requested_paths = {m["path"] for m in modules}
    requested = len(modules)
    modules = [m for m in modules if not excluded(m["path"]) and (Path(root) / m["path"]).exists()]
    missing = sorted(requested_paths - {m["path"] for m in modules})
    coverage = {"checkedModules": [], "missingModules": sorted(requested_paths)}
    if not modules:
        return [], {"skipped": "нет модулей", **coverage}
    work = Path(work_dir) / "bsla"
    remove_mirror(work / "before")
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    rules = rule_ids(exe)
    try:
        data, sources = native_config(repo, env, rules)
    except (ValueError, OSError) as exc:
        return [], {"error": str(exc), **coverage}
    problem = configure_critical(data, rules, critical_rules, len(modules) == requested)
    if problem:
        return [], {"error": problem, **coverage}
    cfg_path = work / "bsl-analyzer.toml"
    cfg_path.write_text(dump_toml(data) + "\n", encoding="utf-8")
    critical_cfg = _critical_profile(data, work, critical_rules)
    key = hashlib.sha1(str(Path(root).resolve()).lower().encode("utf-8"), usedforsecurity=False).hexdigest()[:12]
    cache = Path(cache_dir) / "bsla" / key
    timeout = int(env.get("bslAnalyzerTimeout") or TIMEOUT)
    rels = [m["path"] for m in modules]
    info = {"modules": len(modules), "config": sources, **coverage}
    session = bsla_cache.active.get()
    if session and (critical_cfg or extension or parent or len(modules) != requested or not rules or session.ready):
        session = None
    if session:
        session.prepare(repo, root, exe, modules, cfg_path, critical_rules, timeout, info)

    def analyze(tree, selected, side, after=None):
        if session and side in session.reports:
            return session.replay(side, tree, work / ("out-" + side),
                                  lambda report, root: parse_sarif(report, root, selected))
        return _analyze_profiles(exe, tree, selected, cfg_path, critical_cfg, cache, work, side,
                                 extension, parent, timeout, critical_rules, after)

    after, error = analyze(root, rels, "after")
    if error:
        info["error"] = error
        return [], info
    texts = {}
    for m in modules:
        if m.get("status") != "A":
            texts[m["path"]] = read_base(m.get("renamedFrom") or m["path"])
    before = {}
    if any(after.get(r) for r in rels):
        had = [r for r in rels if texts.get(r) is not None]
        if session:
            session.baseline(rels, texts, had, work / "before", info)
        before, error = _baseline(session, modules, root, work, rels, texts, had, analyze, after)
        if error:
            return [], {**info, "error": f"редакция «до»: {error}"}
    hidden = protected_modules(parent or root) | protected_modules(root)
    findings, dropped = compare_findings(modules, texts, read_head, lay, before, after, hidden, critical_rules)
    info.update(checkedModules=sorted(rels), missingModules=missing)
    if session and session.ready:
        session.capture(work, root, rels, [r for r in rels if texts.get(r) is not None] if any(
            after.get(r) for r in rels) else [], info)
    if critical_rules:
        info["criticalChecked"] = True
    if dropped:
        info["dropped"] = dict(dropped)
    return findings, info


def compare_findings(modules, texts, read_head, lay, before, after, hidden, critical_rules):
    findings, dropped = [], collections.Counter()
    for m in modules:
        rel = m["path"]
        old = (texts.get(rel) or "").splitlines()
        new = (read_head(rel) or "").splitlines()
        kind = getattr(lay.parse(rel), "kind", None)
        seen = {}
        for d in before.get(rel, []):
            k = bsl_ls.diag_key({"code": d["code"], "message": d["message"], "range": {"start": {"line": d["line"]}}},
                                old)
            seen[k] = seen.get(k, 0) + 1
        for d in after.get(rel, []):
            k = bsl_ls.diag_key({"code": d["code"], "message": d["message"], "range": {"start": {"line": d["line"]}}},
                                new)
            existing = bool(seen.get(k))
            if existing:
                seen[k] -= 1
                if d["code"] not in critical_rules:
                    continue
            hit = _NOT_FOUND.search(d["message"]) if d["code"] == "UnresolvedMethodCall" else None
            if hit and hit.group(1).lower() in hidden:
                dropped["UnresolvedMethodCall (модуль без исходников)"] += 1
                continue
            # ЭтотОбъект — локальная переменная или параметр (общий модуль, менеджер): присваивание законно
            if d["code"] == "ThisObjectAssign" and not bsl_ls.this_object_property(kind, new, d["line"]):
                dropped["ThisObjectAssign"] += 1
                continue
            findings.append({"check": f"bsla:{d['code']}",
                             "severity": "error" if d["code"] in bsl_ls.FAIL_CODES else "warning",
                             "module": rel, "line": d["line"] + 1, "message": d["message"]})
            if d["code"] in critical_rules:
                findings[-1]["criticalOrigins"] = {findings[-1]["check"]: ["existing" if existing else "new"]}
    return findings, dropped
