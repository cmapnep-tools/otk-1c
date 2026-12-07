"""Read-only, project-scoped descriptions for MCP clients."""
import math
import re
import tomllib
from pathlib import Path

from .checks import BY_NAME, missing_keys

VERSION = 1
BUILTIN = {
    "quick": {
        "purpose": "Промежуточная проверка изменённых модулей и метаданных.",
        "stage": "intermediate",
        "checks": ["metadata", "platform-api"],
    },
}
STAGES = ("intermediate", "before-load", "pre-commit", "ci")
ANALYZERS = ("bslls", "bsl-analyzer")
PROFILE_KEYS = {"purpose", "stage", "checks", "analyzers", "limitations", "timings"}


def _fields(value, allowed, where):
    if not isinstance(value, dict) or set(value) - allowed:
        raise ValueError(f"{where}: ожидается таблица с поддерживаемыми ключами {', '.join(sorted(allowed))}")


def _text(value, where):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{where}: ожидается непустая строка")
    return value


def _names(value, where, choices=None):
    if not isinstance(value, list):
        raise ValueError(f"{where}: ожидается массив строк")
    for name in value:
        _text(name, where)
        if choices is not None and name not in choices:
            raise ValueError(f"{where}: неизвестное значение {name}")
    if len(set(value)) != len(value):
        raise ValueError(f"{where}: повторяющиеся значения")
    return value


def _duration(rows):
    if not isinstance(rows, list):
        raise ValueError("timings: ожидается массив замеров")
    observations = []
    for row in rows:
        _fields(row, {"condition", "source", "seconds"}, "timings")
        condition = _text(row.get("condition"), "timings.condition")
        source = _text(row.get("source"), "timings.source")
        samples = row.get("seconds")
        if not isinstance(samples, list) or not samples or any(
            type(n) not in (int, float) or not 0 < n < math.inf for n in samples
        ):
            raise ValueError("timings.seconds: ожидаются измеренные длительности больше нуля в секундах")
        observations.append({"condition": condition, "source": source, "samples": len(samples),
                             "minSeconds": min(samples), "maxSeconds": max(samples)})
    return {"status": "measured" if observations else "unknown", "observations": observations}


def _describe(name, raw):
    _fields(raw, PROFILE_KEYS, name)
    purpose = _text(raw.get("purpose"), f"{name}.purpose")
    stage = raw.get("stage")
    if stage not in STAGES:
        raise ValueError(f"{name}.stage: допустимы {', '.join(STAGES)}")
    checks = _names(raw.get("checks"), f"{name}.checks", BY_NAME)
    analyzers = _names(raw.get("analyzers", []), f"{name}.analyzers", ANALYZERS)
    if ("analyzers" in checks) != bool(analyzers):
        raise ValueError(f"{name}: для проверки analyzers укажите конкретные анализаторы")
    coverage = []
    for check in checks:
        # Each inner list is a choice of alternatives. Outer lists are cumulative.
        needs = [list(group) for group in missing_keys(check, {"analyzer": True})]
        if check == "extcheck":
            needs.append(["platform"])
        if check == "analyzers":
            needs.extend([tool] for tool in analyzers)
        coverage.append({"id": check, "description": BY_NAME[check].title, "requiresOneOf": needs})
    return {"id": name, "purpose": purpose, "stage": stage, "checks": coverage,
            "omittedChecks": [key for key in BY_NAME if key not in checks],
            "limitations": _names(raw.get("limitations", []), f"{name}.limitations"),
            "duration": _duration(raw.get("timings", []))}


def catalog(repo, profile=None):
    """Read a complete allowlist on every request. Invalid policy must never widen the list."""
    repo = Path(repo)
    if not repo.is_dir():
        raise ValueError("каталог проекта ОТК недоступен")
    path = repo / "otk.profiles.toml"
    try:
        with path.open("rb") as stream:
            data = tomllib.load(stream)
    except FileNotFoundError:
        if path.is_symlink():
            raise ValueError("ссылка на каталог профилей повреждена") from None
        data = None
    if data is None:
        entries = [_describe(name, raw) for name, raw in BUILTIN.items()]
    else:
        _fields(data, {"version", "allowed", "profiles", "required"}, "otk.profiles.toml")
        if type(data.get("version")) is not int or data["version"] != VERSION:
            raise ValueError("неподдерживаемая версия otk.profiles.toml (ожидается version = 1)")
        definitions = data.get("profiles", {})
        if not isinstance(definitions, dict):
            raise ValueError("profiles: ожидается таблица профилей")
        for name, raw in definitions.items():
            if not re.fullmatch(r"[a-z][a-z0-9-]{0,63}", name):
                raise ValueError(f"недопустимый идентификатор профиля {name}")
            _fields(raw, PROFILE_KEYS, name)
        allowed = _names(data.get("allowed"), "allowed", BUILTIN.keys() | definitions.keys())
        entries = [_describe(name, {**BUILTIN.get(name, {}), **definitions.get(name, {})}) for name in allowed]
    required = data.get("required", {}) if data else {}
    _fields(required, {"pre-commit", "ci"}, "required")
    by_name = {entry["id"]: entry for entry in entries}
    for phase, name in required.items():
        if not isinstance(name, str) or name not in by_name or by_name[name]["stage"] not in ("pre-commit", "ci"):
            raise ValueError(f"required.{phase}: нужен разрешённый профиль обязательной проверки")
    if profile is not None:
        profile = _text(profile, "profile")
        entries = [entry for entry in entries if entry["id"] == profile]
        if not entries:
            raise ValueError("профиль неизвестен или не разрешён проектом")
    return {"version": VERSION, "source": "builtin" if data is None else path.name,
            "profiles": entries, "required": required}
