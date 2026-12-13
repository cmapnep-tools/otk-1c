"""Detect a bare, unbound second argument to .Свойство / .Property in common and supported manager modules."""
import bisect
import re

from ..sources import index

_CALL = re.compile(r"\.\s*(?:Свойство|Property)\s*\(", re.I)
_OUTPUT = re.compile(r"\s*([^\W\d]\w*)\s*\)")
_NAME = r"[^\W\d]\w*"
_DECL = re.compile(r"\b(?:Перем|Var)\s+([^;]+);", re.I)
_ASSIGN = re.compile(
    rf"(?:^|;|\b(?:Тогда|Иначе|Цикл|Попытка|Исключение|Для|Then|Else|Do|Try|Except|For)\b)\s*({_NAME})\s*=",
    re.I | re.M,
)
_EACH = re.compile(rf"\b(?:Каждого|Each)\s+({_NAME})\s+(?:Из|In)\b", re.I)
_VALUES = set("истина ложь неопределено null true false undefined этотобъект thisobject "
              "кодировкатекста textencoding символы chars".split())


def _known(text):
    # Over-approximate declaration sites. A comparison can hide an error, never create one.
    names = {s.lower() for s in _ASSIGN.findall(text) + _EACH.findall(text)}
    for declaration in _DECL.findall(text):
        names.update(s.lower() for s in re.findall(_NAME, declaration))
    return names


def _argument(text, pos):
    """Sanitized strings and comments contain no separators. Skip nested calls and subscripts."""
    depth = 0
    for i in range(pos, len(text)):
        char = text[i]
        if char in "([":
            depth += 1
        elif char in ")]":
            if not depth:
                return None
            depth -= 1
        elif char == ";":
            return None
        elif char == "," and not depth:
            return _OUTPUT.match(text, i + 1)
    return None


def check(m):
    # Object and form modules can access attributes implicitly. Extensions can inherit names.
    manager = m.entry["kind"] == "ManagerModule" and m.entry["path"].startswith(("Documents/", "InformationRegisters/"))
    if (m.entry["kind"] != "CommonModule" and not manager) or m.read_parent is not None:
        return
    text = m.parsed.sanitized
    if not _CALL.search(text):
        return
    starts = [0, 0] + [x.end() for x in re.finditer("\n", text)] + [len(text)]
    shared = _known("\n".join(m.san_lines[n - 1] for n in sorted(m.parsed.code_lines)))
    shared.update(_VALUES)
    if manager:
        shared.update(("этотменеджер", "thismanager"))
    shared.update(m.index["commonModules"])
    shared.update(m.checker.by_manager)
    shared.update(m.checker.global_names)
    global_names = m.index.get("globalVars")
    for method in m.parsed.methods:
        begin, end = starts[method.header], starts[method.end + 1]
        body = text[begin:end]
        known = None
        for call in _CALL.finditer(body):
            arg = _argument(body, call.end())
            if not arg:
                continue
            line = bisect.bisect_right(starts, begin + arg.start(1)) - 1
            if line not in m.lines:
                continue
            if known is None:
                known = shared | _known(body) | {p.name.lower() for p in method.params}
            name = arg[1].lower()
            if name in known:
                continue
            # A range request has a lazy index. These reads participate in its final input check.
            if global_names is None:
                global_names = index.global_vars(m.read_head, m.lay)
            if name not in global_names and not (m.api and m.api.known_identifier(arg[1])):
                m.emit("undeclared-output-arg", "error", line,
                       f"Переменная «{arg[1]}» во втором аргументе Свойство не определена. "
                       "Объявите её через Перем или присвойте значение перед вызовом.")
