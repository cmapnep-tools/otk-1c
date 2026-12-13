"""Advisory verification of saved BSL methods and their metadata dependencies."""
import hashlib
import json
import re
import time
import xml.etree.ElementTree as ET
from bisect import bisect_right
from pathlib import Path, PurePosixPath, PureWindowsPath

from .. import config
from ..gate import platform_api, query_fields, static
from ..profiles import catalog
from ..sources import bsl, index, layout
from .profile_run import policy_root

RULES = ("metadata-ref", "manager-method", "common-method", "form-name", "query-field",
         "undeclared-output-arg", "rollback-returns-false")
LIMITS = ["Синтаксис и компиляция BSL, вызовы без имени общего модуля и доступность API по контекстам.",
          "Составные запросы, разыменования, вычисляемые строки и типы значений во время исполнения.",
          "Обработчики и зависимости вне выбранных методов, внешние анализаторы и исполнение на платформе."]
DYNAMIC = re.compile(r"(?<![\w.])(?:Выполнить|Вычислить|Execute|Eval)\s*\(", re.I)
NAME_CALL = re.compile(r"(?<![\w.])(?:ПолучитьФорму|ОткрытьФорму(?:Модально)?|GetForm|OpenForm|"
                       r"ПредопределенноеЗначение|PredefinedValue)\s*\(\s*", re.I)
STATEMENT_CALL = re.compile(r"^\s*(?:(?:Возврат|Return)\s+)?([\w]+)\s*\(", re.I)
KEYWORDS = {"если", "иначеесли", "пока", "if", "elsif", "while", "возврат", "return"}



def portable_path(name):
    if not isinstance(name, str) or not name or "\\" in name or ":" in name or "\x00" in name:
        raise ValueError("Нужен относительный путь от корня Git с разделителем /")
    path = PurePosixPath(name)
    if path.is_absolute() or PureWindowsPath(name).anchor or ".." in path.parts:
        raise ValueError("Путь выходит за область проверки")
    return path


class Inputs:
    """Record exactly the files (including misses) consulted by one request."""
    def __init__(self, root):
        self.root = root
        self.values = {}
        self.hashes = {}

    def data(self, name):
        path = self.root / portable_path(name)
        if not path.resolve().is_relative_to(self.root):
            raise ValueError("Зависимость выходит из каталога исходников")
        try:
            return path.read_bytes()
        except FileNotFoundError:
            return None

    def read(self, name):
        if name not in self.values:
            data = self.data(name)
            self.hashes[name] = hashlib.sha256(data).hexdigest() if data is not None else None
            text = data.decode("utf-8-sig") if data is not None else None
            if text is not None and name.lower().endswith((".xml", ".mdo", ".form")):
                ET.fromstring(text)
            self.values[name] = text
        return self.values[name]

    def stable(self):
        for name, digest in self.hashes.items():
            data = self.data(name)
            if (hashlib.sha256(data).hexdigest() if data is not None else None) != digest:
                return False
        return True


def selected_lines(parsed, start, end):
    count = len(parsed.text.splitlines())
    if start < 1 or end < start or end > count:
        raise ValueError(f"Диапазон должен находиться между строками 1 и {count}")
    methods = [m for m in parsed.methods if start <= m.end and m.start <= end]
    lines = {n for n in parsed.code_lines if start <= n <= end}
    for method in methods:
        lines.update(range(method.start, method.end + 1))
    if not lines:
        raise ValueError("В диапазоне нет метода или исполняемого тела модуля")
    return methods, lines


def unresolved(context, query_results):
    gaps = [{"reason": "query-fields", "line": row["line"]} for row in query_results if row["partial"]]
    code = context.parsed.sanitized
    literals = {lit.start: lit for lit in context.parsed.literals}
    line_ends = [m.start() for m in re.finditer("\n", code)]
    for call in NAME_CALL.finditer(code):
        line = bisect_right(line_ends, call.start()) + 1
        literal = literals.get(call.end())
        if line in context.lines and (not literal or code[literal.end:].lstrip().startswith("+")):
            gaps.append({"reason": "computed-metadata-name", "line": line})
    declared = {m.name.lower() for m in context.parsed.methods}
    for n in sorted(context.lines):
        text = context.san_lines[n-1]
        call = STATEMENT_CALL.match(text)
        if (call and call[1].lower() not in declared and call[1].lower() not in KEYWORDS
                and not NAME_CALL.search(text) and not DYNAMIC.search(text)):
            gaps.append({"reason": "external-unqualified-call", "line": n})
        if DYNAMIC.search(text):
            gaps.append({"reason": "dynamic-execution", "line": n})
        for match in context.checker.re_call.finditer(text):
            receiver = match[1].lower()
            if receiver in context.locals or (receiver not in context.checker.by_manager
                                               and receiver not in context.index["commonModules"]):
                gaps.append({"reason": "unresolved-receiver", "line": n})
                break
            module = context.index["commonModules"].get(receiver)
            if module and module["flags"]["Global"]:
                gaps.append({"reason": "global-common-call", "line": n})
                break
    return sorted(gaps, key=lambda row: row["line"])


def inspect_module(inputs, cfg_project, rel, start, end):
    started = time.perf_counter()
    project = cfg_project["project"]
    lay = layout.detect_read(inputs.read)
    if lay is None:
        raise ValueError("Не найдена конфигурация в project.source")
    cfg = inputs.read(lay.config_file)
    document = ET.fromstring(cfg)
    if not any(element.tag.rpartition("}")[2].lower() == "configuration" for element in (document, *list(document))):
        raise ValueError("Некорректное описание конфигурации")
    props = lay.properties(cfg)
    if props.extension or project.get("parent") or project.get("extension"):
        raise ValueError("Для расширения требуется проверка с родительской конфигурацией")
    addr = lay.parse(rel)
    if not addr or not rel.lower().endswith(".bsl"):
        raise ValueError("Путь не соответствует BSL-модулю выгрузки")
    text = inputs.read(rel)
    if text is None or lay.protected(text):
        raise ValueError("Текст модуля недоступен")
    parsed = bsl.parse(text)
    methods, lines = selected_lines(parsed, start, end)
    parsed_at = time.perf_counter()
    ix = index.module_index(inputs.read, lay, cfg)
    owners = ix["commonModules"] if addr.collection == "CommonModules" else ix["objects"].get(addr.collection, {})
    if addr.collection and addr.name.lower() not in owners:
        raise ValueError("Владелец модуля отсутствует в составе конфигурации")
    checker = static.Checker(ix, props.variant, platform_api.platform_names(cfg_project.get("platformNames")))
    indexed_at = time.perf_counter()
    entry = {"path": rel, "kind": "CommonModule" if addr.collection == "CommonModules" else addr.kind}
    if addr.kind == "FormModule":
        form = lay.form_files(addr.collection, addr.name, addr.sub)[1]
        if inputs.read(form) is None:
            raise ValueError("Нет XML-содержимого формы. Для обычной формы в Form.bin нужна проверка платформой.")
        entry["loadWith"] = [form]
    findings = []

    def emit(rule, severity, line, message):
        findings.append({"rule": rule, "severity": severity, "line": line, "message": message,
                         "inRange": start <= line <= end})

    ctx = static.ModuleContext(entry, parsed, lines, parsed.sanitized.split("\n"),
                               static.module_locals(entry, parsed, ix, inputs.read, lay), emit, ix, checker,
                               inputs.read, lay)
    for check in (static.manager_refs, static.common_calls, static.strings,
                  static.rollback_returns_false, static.output_argument.check):
        check(ctx)
    query_results = query_fields.check(ctx)
    gaps = unresolved(ctx, query_results)
    rules = list(RULES)
    if addr.kind == "FormModule" and lay is layout.DESIGNER:
        # XML bindings belong to the form as a whole. A missing procedure has no BSL line.
        rules.append("handler")
        declared = {method.name.casefold() for method in parsed.methods}
        xml = ET.fromstring(inputs.read(form))
        handlers = {(event.text or "").strip() for event in xml.iterfind(".//{*}Events/{*}Event")}
        if any((action.text or "").strip() for action in xml.iterfind(".//{*}Command/{*}Action")):
            gaps.append({"reason": "form-command-action", "source": form, "line": 1})
        for handler in sorted(handlers - {""}):
            if handler.casefold() not in declared:
                findings.append({"rule": "handler", "severity": "error", "line": 1, "inRange": False,
                                 "source": form, "message": f"Обработчик из {form} не найден в модуле: {handler}"})

    findings.sort(key=lambda f: (f["severity"] != "error", not f["inRange"], f["line"]))
    errors = any(f["severity"] == "error" for f in findings)
    return {"code": 1 if errors else 2 if gaps else 0, "status": "findings" if errors else "partial" if gaps else "ok",
            "methods": [{"name": m.name, "startLine": m.start, "endLine": m.end} for m in methods],
            "timingsMs": {"module": round((parsed_at-started)*1000, 2),
                          "catalog": round((indexed_at-parsed_at)*1000, 2),
                          "rulesAndDependencies": round((time.perf_counter()-indexed_at)*1000, 2)},
            "queryFields": query_results, "checkedLines": len(lines), "moduleKind": entry["kind"], "rules": rules,
            "findings": findings[:100], "findingCount": len(findings), "gaps": gaps[:100], "gapCount": len(gaps)}


def check(repo, directory, args):
    started = time.perf_counter()
    result = {"schema": "otk.range-result.v1", "mandatory": False, "input": "worktree", "externalAnalyzers": [],
              "limitations": LIMITS}
    try:
        if not isinstance(args, dict) or set(args) != {"file", "startLine", "endLine"}:
            raise ValueError("Ожидаются file, startLine и endLine")
        start, end = args["startLine"], args["endLine"]
        if type(start) is not int or type(end) is not int:
            raise ValueError("Номера строк должны быть целыми")
        file = portable_path(args["file"])
        repo = Path(repo).resolve()
        policy = policy_root(repo, directory)
        allowed = [p["id"] for p in catalog(policy)["profiles"] if p["stage"] == "intermediate"
                   and any(c["id"] == "metadata" for c in p["checks"])]
        if not allowed:
            raise ValueError("Политика проекта не разрешает промежуточную проверку метаданных")
        settings = config.load(policy, defer_source=True)
        project = settings["project"]
        scope = config.source_rel(repo, project["source"])
        if project.get("sourceDetected", False) is None:
            scope = config.root_source(repo, scope) or scope
        source = repo / scope
        root = source.resolve(strict=True)
        if not root.is_relative_to(repo):
            raise ValueError("Каталог исходников находится вне проекта")
        rel = (repo / file).relative_to(source).as_posix()
        inputs = Inputs(root)
        result.update(file=file.as_posix(), startLine=start, endLine=end, authorizedByProfile=allowed[0])
        proof = inspect_module(inputs, settings, rel, start, end)
        verify_at = time.perf_counter()
        if source.resolve() != root or not inputs.stable():
            result.update(code=2, status="input-changed")
        else:
            proof["timingsMs"]["verifyInputs"] = round((time.perf_counter()-verify_at)*1000, 2)
            identity = hashlib.sha256(json.dumps(inputs.hashes, sort_keys=True).encode()).hexdigest()
            result.update(proof, inputId=identity, moduleSha256=inputs.hashes[rel], inputsRead=len(inputs.hashes))
    except (OSError, ValueError, ET.ParseError) as exc:
        result.update(code=2, status="unavailable", message=str(exc))
    result["verdict"] = {"ok": "Блокирующих находок по правилам участка нет", "findings": "Найдены ошибки",
                         "partial": "Часть конструкций не проверена", "input-changed": "Вход проверки изменился",
                         "unavailable": "Проверка недоступна"}[result["status"]]
    result["durationMs"] = round(1000 * (time.perf_counter() - started), 2)
    return result
