"""Статические цепочки запросов с общим менеджером временных таблиц.

Доказываем пустой начальный текст, порядок вызовов и очистку после каждого шага.
В план попадает префикс из реальных литералов, без выполнения BSL из репозитория.
"""
import re
from collections import Counter

_LOOP = re.compile(
    r'(?P<q>\w+)\.текст="";(?P<items>\w+)=(?P<listing>\w+)\(\);'
    r'для каждого (?P<item>\w+) из (?P=items) цикл (?P<call>\w+)\((?P=q),(?P=item)(?:,\w+)*\);конеццикла;'
)
_LIST = re.compile(r'возврат стрразделить\("",символы\.пс\);')
_STEP = re.compile(r'(\w+)\.текст=\1\.текст\+""(?:\+"")*;(?:возврат истина;)?')
_SIDE_CALL = re.compile(r'(?:\w+=)?\w+\.\w+\([\w.,]*\)')


def _body(lines, method):
    text = " ".join(lines[method.header:method.end - 1]).lower()
    text = re.sub(r'"\s*"', '""', text)
    return re.sub(r"\s*([.,=+();])\s*", r"\1", " ".join(text.split()))


def _dispatch(method, body, values):
    if len(method.params) < 2:
        return False
    query, item = (p.name.lower() for p in method.params[:2])
    if [v.lower() for v in values] != [f"%1({query})", ""]:
        return False
    statements = body.split(";")
    sequence = [f'вычислить(стршаблон("",{item}))', f"{query}.выполнить()", f'{query}.текст=""']
    if statements[-1] or len(statements) < 4:
        return False
    # Допускаем служебные вызовы вне цепочки только без доступа к запросу и без записи в имя шага.
    operations = []
    for statement in statements[:-1]:
        if _SIDE_CALL.fullmatch(statement) and query not in re.findall(r"\w+", statement):
            if statement.startswith(item + "="):
                return False
            continue
        operations.append(statement)
    if operations and re.fullmatch(r"возврат \w+", operations[-1]):
        operations.pop()
    if not operations:
        return False
    if operations[0].startswith(query + "="):
        return False
    operations[0] = re.sub(r"^\w+=", "", operations[0])
    return operations == sequence


def _chain(methods, lines, literals, match):
    listing = methods.get(match["listing"])
    call = methods.get(match["call"])
    if not listing or not call or listing.params or not _LIST.fullmatch(_body(lines, listing)):
        return []
    if not _dispatch(call, _body(lines, call), [x.value for x in literals[call.header]]):
        return []
    names = literals[listing.header]
    if len(names) != 1:
        return []
    steps = [s.strip().lower() for s in names[0].value.split("\n")]
    return steps if len(set(steps)) == len(steps) else []


def _prefixes(names, methods, lines, literals, targets):
    parts, offsets = [], []
    number = 1
    for name in names:
        method = methods.get(name)
        if not method or len(method.params) != 1:
            break
        match = _STEP.fullmatch(_body(lines, method))
        if not match or match[1] != method.params[0].name.lower():
            break
        chunks = literals[method.header]
        if not chunks:
            break
        text = "".join(c.value for c in chunks)
        if not re.match(r"^\s*выбрать\b", text, re.I):
            break
        offsets.append([number, chunks[0].line])
        cursor = number
        for chunk in chunks:
            if chunk is not chunks[0] and "\n" in chunk.value:
                offsets.append([cursor + 1, chunk.line + 1])
            cursor += chunk.value.count("\n")
        parts.append(text)
        if chunks[0].line in targets:
            yield chunks[0].line, text, "".join(parts), offsets.copy()
        delimiter = "\n" if text.rstrip().endswith(";") else "\n;\n"
        parts.append(delimiter)
        number += text.count("\n") + delimiter.count("\n")


def resolve(module, queries):
    """Восстановить только однозначные префиксы для уже выбранных планом запросов."""
    targets = {q["line"] for q in queries if not q["complete"]}
    if not targets or "стрразделить" not in module.text.lower():
        return
    lines = module.sanitized.split("\n")
    counts = Counter(m.name.lower() for m in module.methods)
    methods = {key: m for key, m in module.by_name().items()
               if counts[key] == 1 and not module.conditions[m.header] and not m.annotations and not m.directive}
    literals = {m.header: [] for m in methods.values()}
    owners = iter(module.methods)
    owner = next(owners, None)
    for lit in module.literals:
        while owner and lit.line >= owner.end:
            owner = next(owners, None)
        if owner and owner.header < lit.line and owner.header in literals:
            if module.text.count("\n", lit.start, lit.end) != lit.value.count("\n"):
                # Пропуски строк в литерале требуют отдельного отображения координат.
                methods.pop(owner.name.lower(), None)
            literals[owner.header].append(lit)
    candidates = {}
    for method in methods.values():
        match = _LOOP.fullmatch(_body(lines, method))
        if not match or [c.value for c in literals[method.header]] != [""]:
            continue
        names = _chain(methods, lines, literals, match)
        for line, text, packet, offsets in _prefixes(names, methods, lines, literals, targets):
            candidates.setdefault(line, []).append((text, packet, offsets))
    for query in queries:
        options = candidates.get(query["line"], [])
        if query["complete"] or len(options) != 1 or query["text"] != options[0][0]:
            continue
        _, packet, offsets = options[0]
        query.update(text=packet, complete=True, reason=None, batchLines=offsets)
