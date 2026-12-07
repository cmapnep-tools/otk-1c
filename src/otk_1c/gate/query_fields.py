"""Field references in statically bound 1C queries. Unsupported scopes are reported as gaps."""
import re

from ..sources import queries

START = re.compile(r"^\s*(?:выбрать|select)\b", re.I)
WORD = r"[^\W\d]\w*"
TOKEN = re.compile(r"""//[^\n]*|"(?:[^"]|"")*"|'(?:[^']|'')*'|&[^\W\d]\w*|\w+|[^\s]""")
COLLECTION = {"справочник": "Catalogs", "catalog": "Catalogs", "документ": "Documents", "document": "Documents",
              "регистрсведений": "InformationRegisters", "informationregister": "InformationRegisters",
              "регистрнакопления": "AccumulationRegisters", "accumulationregister": "AccumulationRegisters"}
# A superset: configuration settings can disable some standard fields.
STANDARD = set("""ссылка ref пометкаудаления deletionmark код code наименование description родитель parent
    владелец owner этогруппа isfolder предопределенный predefined имяпредопределенныхданных predefineddataname
    представление presentation версияданных dataversion дата date номер number проведен posted моментвремени
    pointintime период period регистратор recorder активность active номерстроки linenumber виддвижения
    recordtype периоддействия validityperiod областьданных dataseparation""".split())
ALWAYS = {
    "Catalogs": {"ref", "ссылка", "deletionmark", "пометкаудаления"},
    "Documents": {"ref", "ссылка", "date", "дата", "deletionmark", "пометкаудаления"},
    "InformationRegisters": set(),
    "AccumulationRegisters": {"period", "период", "recorder", "регистратор"},
}
FROM = {"из", "from"}
AS = {"как", "as"}
CLAUSE = {"где", "where", "сгруппировать", "group", "упорядочить", "order", "имеющие", "having"}
JOIN = {"соединение", "join"}
JOIN_MODIFIERS = {"левое", "left", "правое", "right", "внутреннее", "inner", "полное", "full", "внешнее", "outer"}
ON = {"по", "on"}
UNSUPPORTED = {"объединить", "union", "поместить", "into", "итоги", "totals",
               "выразить", "cast", "иерархии", "hierarchy", "{", "}", "%", "[", "]", "#", "|", "\x60"}
KEYWORDS = {x.lower() for x in queries.QUERY_KEYWORDS} | CLAUSE | JOIN_MODIFIERS | JOIN | ON | {
    "по", "by", "не", "not", "есть", "is", "null", "возр", "asc", "убыв", "desc", "различные", "distinct",
    "неопределено", "undefined", "между", "between", "подобно", "like",
    "конец", "end", "выбор", "case", "когда", "when", "иначе", "else",
}
DIRECT = re.compile(r"(?:\b(?:новый\s+запрос|new\s+query)\s*\(\s*|\b("
                    + WORD + r")\s*\.\s*(?:текст|text)\s*=\s*)$", re.I)
TRANSFORM = re.compile(r"\b(?:стрзаменить|strreplace|стршаблон|strtemplate)\s*\(", re.I)


def direct_literal(ctx, lit, bounds):
    """Accept query constructors and text assignments to a locally constructed Query."""
    code = ctx.parsed.sanitized
    begin, end = bounds
    previous = code.rfind(";", begin, lit.start) + 1
    bound = DIRECT.search(code[max(begin, previous):lit.start])
    if not bound or TRANSFORM.search(code, begin, end):
        return False
    receiver = bound[1]
    if receiver is None:
        if not re.match(r"\s*\)", code[lit.end:end]):
            return False
        return not re.search(r"\.\s*(?:текст|text)\s*=", code[lit.end:end], re.I)
    if not re.match(r"\s*;", code[lit.end:end]):
        return False
    ident = re.escape(receiver)
    assigns = list(re.finditer(r"(?<![\w.])" + ident + r"\s*=\s*", code[begin:lit.start], re.I))
    if not assigns or not re.match(r"(?:новый\s+запрос|new\s+query)\b", code[begin+assigns[-1].end():], re.I):
        return False
    # Reading or rewriting the assigned text can turn the initial literal into a template.
    return not re.search(r"\b" + ident + r"\s*\.\s*(?:текст|text)\b", code[lit.end:end], re.I)


def bindings(t):
    """Bind physical FROM/JOIN operands in one SELECT scope, including physical tabular sections."""
    if (t.count("выбрать") + t.count("select") != 1 or sum(v in FROM for v in t) != 1
            or any(v in UNSUPPORTED or v == ";" for v in t)):
        return None
    source = next(i for i, v in enumerate(t) if v in FROM)
    clause = next((i for i in range(source+1, len(t)) if t[i] in CLAUSE), len(t))
    if "," in t[source:clause]:
        return None
    tables = {}
    spans = {}
    for i, value in enumerate(t):
        if value not in FROM | JOIN:
            continue
        if i + 3 >= len(t) or t[i+1] not in COLLECTION or t[i+2] != "." or not t[i+3].isidentifier():
            return None
        end = i + 4
        section = None
        if t[end:end+1] == ["."]:
            if end+1 >= len(t) or not t[end+1].isidentifier():
                return None
            section = t[end+1]
            end += 2
        alias = section or t[i+3]
        if end < len(t) and t[end] not in CLAUSE | ON | JOIN | JOIN_MODIFIERS:
            if t[end] in AS:
                end += 1
            if end >= len(t) or not t[end].isidentifier():
                return None
            alias = t[end]
            end += 1
        if alias in tables or (end < len(t) and t[end] not in CLAUSE | ON | JOIN | JOIN_MODIFIERS):
            return None
        tables[alias] = (i, section)
        spans[i] = end
    return tables, spans, source


def field_schemas(index, t, tables):
    schemas = {}
    for alias, (pos, section) in tables.items():
        obj = index["objects"].get(COLLECTION[t[pos+1]], {}).get(t[pos+3])
        if not obj or not obj.get("querySchema"):
            return None
        if section:
            fields = next((v for k, v in obj["tabular"].items() if k.lower() == section), None)
            if fields is None:
                return None
        else:
            fields = [*obj["fields"], *obj["tabular"]]
        standard = {"ref", "ссылка", "linenumber", "номерстроки"} if section else ALWAYS[COLLECTION[t[pos+1]]]
        schemas[alias] = standard.union(v.lower() for v in fields if v)
    return schemas


def inspect_literal(ctx, lit):
    tokens = [m for m in TOKEN.finditer(lit.value) if not m.group().startswith("//")]
    t = [m.group().lower() for m in tokens]
    if t[-1:] == [";"]:
        t.pop()
    bound = bindings(t)
    if bound is None or "queryCommonFields" not in ctx.index:
        return None
    tables, spans, source = bound
    schemas = field_schemas(ctx.index, t, tables)
    if schemas is None:
        return None
    labels = {t[j+1] for j in range(source-1) if t[j] in AS}
    order = next((j for j, token in enumerate(t[source:], source) if token in ("order", "упорядочить")), len(t))
    physical = [lit.line] + [lit.line+n for n, row in enumerate(ctx.parsed.text[lit.start:lit.end].split("\n")[1:], 1)
                             if row.lstrip().startswith("|")]
    checked, partial, i = 0, False, 1
    while i < len(t):
        if i in spans:
            i = spans[i]
            continue
        value = t[i]
        # Platform constants are values, not table field paths.
        if value in ("значение", "value") and t[i+1:i+2] == ["("] and ")" in t[i+2:]:
            i = t.index(")", i+2) + 1
            continue
        if value in AS and i+1 < len(t):
            i += 2
            continue
        field = None
        if value in tables and t[i+1:i+2] == ["."] and i+2 < len(t) and t[i+2].isidentifier():
            i += 2
            field = t[i]
            alias = value
        elif (len(tables) == 1 and i < source and value.isidentifier() and value not in KEYWORDS and
              t[i-1] in ("выбрать", "select", ",", "distinct", "различные", "разрешенные", "allowed")
              and (t[i+1] in AS | FROM | {","})):
            field = value
            alias = next(iter(tables))
        elif value == ".":
            # A dereference on an expression/field has an unknown result type.
            partial = True
            i += 1
            if i < len(t) and t[i].isidentifier():
                i += 1
            continue
        elif (len(tables) == 1 and i > source and value.isidentifier() and value not in KEYWORDS
              and t[i-1] in {"где", "where", "и", "and", "или", "or"} and t[i+1:i+2] in (["="], ["<"], [">"])):
            field = value
            alias = next(iter(tables))
        elif (value.isidentifier() and value not in KEYWORDS and t[i+1:i+2] != ["("]
              and not (i > order and value in labels)):
            partial = True
        elif value == "*" and t[i-1] in ("select", "выбрать", ",", "."):
            partial = True
        if field is not None:
            if field not in schemas[alias] and (field in STANDARD or field in ctx.index["queryCommonFields"]):
                partial = True
                i += 1
                continue
            checked += 1
            if field not in schemas[alias]:
                pos, section = tables[alias]
                table = f"{tokens[pos+1].group()}.{tokens[pos+3].group()}"
                if section:
                    table += f".{tokens[pos+5].group()}"
                position = lit.value.count("\n", 0, tokens[i].start())
                ctx.emit("query-field", "error", physical[position],
                         f"Нет поля {tokens[i].group()} в {table}")
        i += 1
    return checked, partial


def check(ctx):
    rows = []
    candidates = [lit for lit in ctx.parsed.literals if lit.line in ctx.lines and START.match(lit.value)]
    if not candidates:
        return rows
    code = ctx.parsed.sanitized
    offsets = [0, *(m.end() for m in re.finditer("\n", code)), len(code)]
    for lit in candidates:
        method = next((m for m in ctx.parsed.methods if m.start <= lit.line <= m.end), None)
        bounds = (offsets[method.start-1], offsets[method.end]) if method else (0, len(code))
        result = inspect_literal(ctx, lit) if direct_literal(ctx, lit, bounds) else None
        checked, partial = result if result is not None else (0, True)
        rows.append({"line": lit.line, "checkedFields": checked, "partial": partial})
    return rows
