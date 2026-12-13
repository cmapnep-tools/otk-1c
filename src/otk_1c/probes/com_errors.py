"""Безопасные причины отказа COM для отчётов и журналов."""

LICENSE = "недоступна лицензия 1С"
DISPATCH = "COM недоступен: не удалось создать коннектор 1С, проверьте его регистрацию"


def license_error(text):
    value = text.casefold()
    return any(key in value for key in (
        "не найдена лицензия", "лицензия не найдена", "ключ защиты", "регистрационным номером",
        "программного лицензирования", "нет лицензии", "license not found", "licence not found",
        "no license", "no licence", "protection key", "license acquisition", "license limit",
    ))


def description(exc):
    info = getattr(exc, "excepinfo", None)
    return str(info[2] if info and len(info) > 2 and info[2] else exc)


def reason(text):
    """Only fixed categories may leave the connector. Even the first line can contain a licence number."""
    value = text.casefold()
    if license_error(value) or any(word in value for word in ("лиценз", "license", "licence")):
        return LICENSE
    if "несоответствие версий" in value or "version mismatch" in value:
        return "Несоответствие версий клиента и сервера"
    if any(key in value for key in ("аутентификац", "парол", "authentication", "password")):
        return "ошибка аутентификации в информационной базе"
    if "отказано в доступе" in value or "access denied" in value:
        return "отказано в доступе"
    return "проверьте доступность информационной базы и настройки подключения"
