"""MCP-сервер консоли ИБ (stdio, JSON-RPC построчно; только стандартная библиотека + pywin32 для COM).

    otk mcp [--idle 120]

Вызовы COM идут из главного потока (STA); чтение stdin — в отдельном потоке, чтобы по простою
отпускать соединения с базами без запроса от клиента.
"""
import json
import queue
import subprocess
import sys
import threading
from datetime import datetime

from ..integrations import range_check
from ..integrations.profile_run import PHASE, policy_root
from ..profiles import catalog
from . import console, techlog
from .profile_jobs import ProfileJobs, verified_result

NAME, VERSION = "otk-console", "1.0.0"
_BASE = {"type": "string", "description": "Псевдоним базы из файла баз (ib_bases) или «/Fкаталог» / «/Sсервер\\база»"}
PROFILE_TOOL = {
    "name": "otk_profiles",
    "description": "Разрешённые профили ОТК для проекта сервера. Назначение, планируемое покрытие, "
                   "требования к инструментам и измеренное время, если есть замеры. Только чтение.",
    "inputSchema": {"type": "object", "properties": {"profile": {"type": "string", "minLength": 1,
                    "description": "Идентификатор одного профиля. Без параметра возвращается весь каталог."}},
                    "additionalProperties": False},
}
RANGE_TOOL = {
    "name": "otk_check_range",
    "description": "Предварительно проверить методы BSL, пересекающие диапазон строк сохранённого файла, "
                   "встроенными правилами метаданных ОТК. Возвращает находки, границы методов и пробелы покрытия.",
    "inputSchema": {"type": "object", "properties": {
        "file": {"type": "string", "minLength": 1, "description": "Файл .bsl от корня Git, разделитель /"},
        "startLine": {"type": "integer", "minimum": 1}, "endLine": {"type": "integer", "minimum": 1}},
        "required": ["file", "startLine", "endLine"], "additionalProperties": False},
}
RUN_TOOL = {
    "name": "otk_run_profile",
    "description": "Проверить изменения. Для worktree укажите профиль. Для staged и revision проект "
                   "выбирает обязательный профиль. Для быстрой проверки снимка передайте purpose=preview. "
                   "Код 0 — пройдено, 1 — находки, 2 — неполная проверка.",
    "inputSchema": {"type": "object", "properties": {"profile": {"type": "string", "minLength": 1},
                    "input": {"type": "string", "enum": list(PHASE)},
                    "purpose": {"type": "string", "enum": ["default", "preview"]},
                    "includeNew": {"type": "array", "items": {"type": "string"},
                                   "description": "Рабочее дерево: новые файлы от корня Git. Без отбора — все новые "
                                                  "в project.source. Изменённые tracked-файлы проверяются всегда."}},
                    "required": ["input"], "additionalProperties": False},
}


START_TOOL = {**RUN_TOOL, "name": "otk_start_profile",
              "description": "Запустить проверку. Вернёт runId для otk_profile_status."}
JOB_SCHEMA = {"type": "object", "properties": {"runId": {"type": "string"}},
              "required": ["runId"], "additionalProperties": False}
STATUS_TOOL = {"name": "otk_profile_status", "description": "Ход, первая блокирующая ошибка, итог и покрытие.",
               "inputSchema": JOB_SCHEMA}
CANCEL_TOOL = {"name": "otk_cancel_profile", "description": "Отменить проверку при ближайшей безопасной остановке.",
               "inputSchema": JOB_SCHEMA}


def _profile_command(repo, directory, args):
    if (not isinstance(args, dict) or set(args) - {"input", "profile", "includeNew", "purpose"}
            or args.get("input") not in tuple(PHASE) or args.get("purpose", "default") not in ("default", "preview")):
        raise console.ConsoleError("Ожидаются input и необязательное имя profile")
    cmd = [sys.executable, "-I", "-m", "otk_1c", "profile-run", "--repo", str(repo),
           "--profile-policy", str(directory), "--input", args["input"]]
    if "profile" in args:
        if not isinstance(args["profile"], str) or not args["profile"]:
            raise console.ConsoleError("Некорректное имя профиля")
        cmd += ["--profile=" + args["profile"]]
    if "includeNew" in args:
        paths = args["includeNew"]
        if args["input"] != "worktree" or not isinstance(paths, list) or not all(isinstance(p, str) for p in paths):
            raise console.ConsoleError("Отбор новых файлов допустим только для рабочего дерева")
        cmd += ["--include-new-json", json.dumps(paths)]
    if args.get("purpose") == "preview":
        cmd.append("--preview")
    return cmd


def _run_profile(repo, directory, args):
    cmd = _profile_command(repo, directory, args)
    # Keep child output (including platform tools) off the MCP stdout channel.
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, encoding="utf8", stdin=subprocess.DEVNULL)
    result = json.loads(proc.stdout)
    return verified_result(result, proc.returncode)


TOOLS = [
    PROFILE_TOOL,
    {"name": "ib_bases", "description": "Базы, описанные в файле баз пользователя, и состояние соединений.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "ib_query",
     "description": "Выполнить запрос (или пакет через «;») в копии ИБ, только чтение. Ответ — результаты пакета: "
                    "колонки, строки (до limit), всего строк. Ссылка — {repr, type, id}; type+id годятся в параметры.",
     "inputSchema": {"type": "object", "properties": {
         "base": _BASE, "text": {"type": "string", "description": "Текст запроса на языке запросов 1С"},
         "params": {"type": "object", "description": "Параметры: строка/число/булево/null, {date}, "
                                                     "{type, id} для ссылки или значения перечисления, список"},
         "limit": {"type": "integer", "description": "Строк на результат (по умолчанию 200, максимум 5000)"}},
         "required": ["base", "text"]}},
    {"name": "ib_check", "description": "Разобрать запрос платформой без выполнения: ошибки с позицией и параметры.",
     "inputSchema": {"type": "object", "properties": {"base": _BASE, "text": {"type": "string"}},
                     "required": ["base", "text"]}},
    {"name": "ib_metadata",
     "description": "Метаданные живой базы: коллекция («Справочники») — список объектов; полное имя "
                    "(«Справочник.Номенклатура», «РегистрНакопления.Остатки») — реквизиты, ТЧ, измерения, "
                    "ресурсы с типами.",
     "inputSchema": {"type": "object", "properties": {"base": _BASE, "name": {"type": "string"}},
                     "required": ["base", "name"]}},
    {"name": "ib_eventlog",
     "description": "Журнал регистрации копии ИБ (только чтение): кто, когда, что менял/проводил, ошибки. Выгрузка "
                    "идёт от начала периода вперёд — задавайте from. Без group_by — записи (до limit); с group_by — "
                    "подсчёт по полям среди первых scan записей (кто/что/сколько). Системные события: "
                    "_$Data$_.New|Update|Delete|Post|Unpost, "
                    "_$Session$_.Start|Finish|Authentication|AuthenticationError, "
                    "_$PerformError$_, _$Transaction$_.Begin|Commit|Rollback, _$InfoBase$_.ConfigUpdate; события "
                    "конфигурации — по их имени.",
     "inputSchema": {"type": "object", "properties": {
         "base": _BASE,
         "filter": {"type": "object", "description":
                    "from/to (ISO-дата), level (Информация|Предупреждение|Ошибка|Примечание, можно списком), "
                    "user (имя), "
                    "event (имя события, список), metadata (полное имя объекта, список), data ({type, id} — ссылка из "
                    "ib_query), dataPresentation, comment, session, application, computer, "
                    "transactionStatus (Зафиксирована|Отменена|НеЗавершена|НетТранзакции)"},
         "group_by": {"type": "array", "items": {"type": "string"}, "description":
                      "user | event | metadata | level | application | computer | session | status | "
                      "date:день | date:час"},
         "limit": {"type": "integer", "description": "Записей или групп (по умолчанию 200, максимум 5000)"},
         "scan": {"type": "integer",
                  "description": "Сколько записей просматривать при group_by (по умолчанию 100000)"}},
         "required": ["base"]}},
    {"name": "tj_report",
     "description": "Анализ технологического журнала 1С на диске (каталоги процессов rphost_*/ГГММДДЧЧ.log): агрегаты "
                    "сумма/количество/среднее/максимум по группам. Отчёты: calls — серверные вызовы по контексту "
                    "(value: duration|memory|memorypeak|inbytes|outbytes|cpu); queries — запросы СУБД, sdbl — запросы "
                    "платформы (mode: sql|sql+context|context); errors — EXCP и ошибки запросов QERR по описанию, "
                    "по количеству (mode: descr|descr+context); "
                    "locks — ожидания TLOCK с WaitConnections по пространству и контексту; "
                    "timeouts — TTIMEOUT/TDEADLOCK; "
                    "events — сводка по типам событий. Длительности — в микросекундах. Без базы и сети.",
     "inputSchema": {"type": "object", "properties": {
         "path": {"type": "string", "description": "Каталог ТЖ или файл .log (несколько — через ;)"},
         "report": {"type": "string", "enum": ["calls", "queries", "sdbl", "errors", "locks", "timeouts", "events"]},
         "mode": {"type": "string"}, "value": {"type": "string"},
         "sort": {"type": "string", "enum": ["sum", "count", "mean", "max"]},
         "top": {"type": "integer", "description": "По умолчанию 30"},
         "process": {"type": "string", "description": "Только процессы с этим началом имени (rphost)"},
         "from": {"type": "string"}, "to": {"type": "string"}},
         "required": ["path", "report"]}},
    {"name": "ib_disconnect", "description": "Отпустить соединение с базой (все — без base): перед загрузкой "
                                             "расширения или работой Конфигуратора с этой базой.",
     "inputSchema": {"type": "object", "properties": {"base": _BASE}}},
]


def call(con, name, a, *, repo=".", profiles_only=False, run_profiles=None):
    if run_profiles and name == RANGE_TOOL["name"]:
        return range_check.check(repo, run_profiles, a)
    if run_profiles and name == RUN_TOOL["name"]:
        return _run_profile(repo, run_profiles, a)
    if name == PROFILE_TOOL["name"]:
        if not isinstance(a, dict) or set(a) - {"profile"} or ("profile" in a and not isinstance(a["profile"], str)):
            raise console.ConsoleError("otk_profiles принимает только необязательную строку profile")
        try:
            return catalog(policy_root(repo, run_profiles) if run_profiles else repo, a.get("profile"))
        except (ValueError, OSError) as exc:
            raise console.ConsoleError(str(exc)) from None
    if profiles_only or run_profiles:
        raise console.ConsoleError("сервер предоставляет только каталог профилей ОТК")
    if name == "ib_bases":
        bases = console.load_bases() if con.bases is None else con.bases
        return {"file": str(console.bases_file()),
                "bases": {k: {"connection": v.get("connection"), "user": v.get("user", ""),
                              "connected": k in con.sessions and con.sessions[k].conn is not None}
                          for k, v in bases.items()}}
    if name == "tj_report":

        try:
            res = techlog.report([p for p in a["path"].split(";") if p], a["report"], a.get("mode"),
                                 a.get("value") or "duration", a.get("sort") or None,
                                 max(1, min(int(a.get("top") or 30), 500)), a.get("process"),
                                 datetime.fromisoformat(a["from"]) if a.get("from") else None,
                                 datetime.fromisoformat(a["to"]) if a.get("to") else None)
        except ValueError as e:
            raise console.ConsoleError(str(e)) from None
        for r in res["rows"]:
            if len(r["key"]) > 4000:
                r["key"] = r["key"][:4000] + "…"
        return res
    if name == "ib_disconnect":
        con.close(a.get("base"))
        return {"ok": True}
    s = con.session(a["base"])
    if name == "ib_query":
        return s.query(a["text"], a.get("params"), max(1, min(int(a.get("limit") or 200), 5000)))
    if name == "ib_check":
        return s.check(a["text"])
    if name == "ib_metadata":
        return s.metadata(a["name"])
    if name == "ib_eventlog":
        return s.eventlog(a.get("filter"), max(1, min(int(a.get("limit") or 200), 5000)), a.get("group_by") or None,
                          max(1, min(int(a.get("scan") or 100000), 1000000)))
    raise console.ConsoleError(f"неизвестный инструмент: {name}")


def dispatch(con, body, *, repo=".", profiles_only=False, run_profiles=None, jobs=None):
    method, rid, params = body.get("method"), body.get("id"), body.get("params") or {}
    if method == "initialize":
        return {"jsonrpc": "2.0", "id": rid, "result": {
            "protocolVersion": params.get("protocolVersion") or "2025-06-18",
            "capabilities": {"tools": {"listChanged": False}}, "serverInfo": {"name": NAME, "version": VERSION},
            "instructions": "Для участка BSL используйте otk_check_range, для профилей — otk_profiles и "
                            "otk_run_profile." if run_profiles else
                            "Каталог разрешённых профилей ОТК (otk_profiles)." if profiles_only else
                            "Каталог разрешённых профилей ОТК (otk_profiles). Консоль копии ИБ 1С: "
                            "запросы (только чтение), разбор запроса, метаданные, "
                            "журнал регистрации; "
                            "анализ технологического журнала на диске (tj_report). "
                            "Соединение держится между вызовами и отпускается по простою; перед загрузкой "
                            "расширения в ту же базу — ib_disconnect."}}
    if rid is None:
        return None
    if method == "ping":
        return {"jsonrpc": "2.0", "id": rid, "result": {}}
    if method == "tools/list":
        tools = [PROFILE_TOOL] if profiles_only else TOOLS
        if run_profiles:
            tools = [PROFILE_TOOL, RUN_TOOL, START_TOOL, STATUS_TOOL, CANCEL_TOOL, RANGE_TOOL]
        return {"jsonrpc": "2.0", "id": rid, "result": {"tools": tools}}
    if method == "tools/call":
        try:
            name, args = params.get("name"), params.get("arguments", {})
            if run_profiles and jobs is not None and name == START_TOOL["name"]:
                res = jobs.start(_profile_command(repo, run_profiles, args), args)
            elif run_profiles and jobs is not None and name in (STATUS_TOOL["name"], CANCEL_TOOL["name"]):
                if not isinstance(args, dict) or set(args) != {"runId"}:
                    raise console.ConsoleError("Ожидается runId")
                res = (jobs.status if name == STATUS_TOOL["name"] else jobs.cancel)(args["runId"])
            else:
                res = call(con, name, args, repo=repo, profiles_only=profiles_only, run_profiles=run_profiles)
            err = res.get("code", 0) != 0 if isinstance(res, dict) else False
        except (ValueError, console.ConsoleError) as e:
            res, err = {"error": str(e)}, True
        except Exception as e:                       # noqa: BLE001 — сбой не должен ронять сервер
            res, err = {"error": f"{type(e).__name__}: {e}"}, True
        return {"jsonrpc": "2.0", "id": rid, "result": {
            "content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}], "isError": err}}
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"метод не найден: {method}"}}


def _notify_pending(jobs, pending, send):
    rid, run, token, announced = pending
    state = jobs.status(run)
    if token is not None and state["firstBlocker"] and not announced:
        send({"jsonrpc": "2.0", "method": "notifications/progress",
              "params": {"progressToken": token, "progress": 1, "message": state["firstBlocker"]}})
        pending = (rid, run, token, True)
    if "code" in state:
        send({"jsonrpc": "2.0", "id": rid, "result": {"isError": state["code"] != 0,
              "content": [{"type": "text", "text": json.dumps(state, ensure_ascii=False)}]}})
        pending = None
    return pending


def serve(idle=120, stdin=None, stdout=None, *, repo=".", profiles_only=False, run_profiles=None):
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    for stream in (stdin, stdout):
        try:
            if stream is stdout:
                stream.reconfigure(encoding="utf-8", newline="\n")
            else:
                stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass
    lines = queue.Queue()

    def reader():
        for line in stdin:
            lines.put(line)
        lines.put(None)

    threading.Thread(target=reader, daemon=True).start()
    con = console.Console(idle=idle)
    jobs = ProfileJobs()
    pending = None

    def send(body):
        stdout.write(json.dumps(body, ensure_ascii=False) + "\n")
        stdout.flush()

    try:
        while True:
            if pending:
                pending = _notify_pending(jobs, pending, send)
            try:
                line = lines.get(timeout=0.1 if jobs.active else min(15, idle))
            except queue.Empty:
                jobs.refresh()
                con.release_idle()
                continue
            if line is None:
                break
            line = line.strip()
            if not line:
                continue
            try:
                body = json.loads(line)
                if not isinstance(body, dict) or not isinstance(body.get("params", {}), dict):
                    send({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}})
                    continue
                params = body.get("params") or {}
                if (pending and body.get("method") == "notifications/cancelled"
                        and params.get("requestId") == pending[0]):
                    jobs.cancel(pending[1])
                    continue
                if (run_profiles and body.get("method") == "tools/call" and body.get("id") is not None
                        and params.get("name") == RUN_TOOL["name"]):
                    args = params.get("arguments", {})
                    try:
                        if pending:
                            raise ValueError("Уже идёт проверка ОТК")
                        meta = params.get("_meta", {})
                        if not isinstance(meta, dict):
                            raise ValueError("Некорректное поле _meta")
                        job = jobs.start(_profile_command(repo, run_profiles, args), args)
                        pending = (body["id"], job["runId"], meta.get("progressToken"), False)
                        continue
                    except (OSError, ValueError, console.ConsoleError) as exc:
                        out = {"jsonrpc": "2.0", "id": body["id"], "result": {"isError": True,
                               "content": [{"type": "text", "text": str(exc)}]}}
                else:
                    out = dispatch(con, body, repo=repo, profiles_only=profiles_only, run_profiles=run_profiles,
                                   jobs=jobs)
            except json.JSONDecodeError as e:
                out = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"parse error: {e}"}}
            if out is not None:
                send(out)
            con.release_idle()
    finally:
        jobs.close()
        con.close()
