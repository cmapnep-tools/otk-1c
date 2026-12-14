"""Единый дифф collect и сверка входов сохранённого плана: список изменённых файлов и отпечаток их содержимого."""
import dataclasses
import hashlib
import json
import os
import stat
from pathlib import Path

from ..errors import InfraError
from . import dirdiff, gitdiff, layout


def changed_files(plan: dict) -> list[tuple[str, str]]:
    """Единый дифф collect для Git и каталогов. Зависимости статического анализа не меняют редакцию."""
    changes = [("R" if m.get("renamedFrom") else m["status"], m["path"]) for m in plan["modules"]
               if m.get("reason") != "dependent"]
    changes += [("D", m["path"]) for m in plan["removedModules"]]
    changes += [("R" if m.get("renamedFrom") else m["status"], m["path"]) for m in plan["metadata"]]
    return changes


def _strip(path, prefix):
    return path[len(prefix):] if prefix and path.startswith(prefix) else path


def relative_changes(changes, prefix):
    """Изменения с путями от корня выгрузки: префикс source снимается ровно один раз (контракт путей плана и
    diff — модули, metadata, inputPaths и строки отпечатка относительно корня выгрузки)."""
    if not prefix:
        return list(changes)
    return [dataclasses.replace(c, path=_strip(c.path, prefix),
                                old_path=_strip(c.old_path, prefix) if c.old_path else None)
            for c in changes]


def _file_hash(path):
    """Отпечаток содержимого обычного файла; отсутствие — пустая строка, необычный файл (каталог, FIFO,
    устройство, сокет, symlink на не-обычный файл) — маркер типа без открытия: чтение FIFO/устройства
    зависает. Symlink на обычный файл читается по цели (как layout.read_text и filecmp)."""
    p = Path(path)
    try:
        st = os.stat(p)
    except FileNotFoundError:
        return ""
    except OSError as e:
        return f"unreadable:{e.errno}"
    if not stat.S_ISREG(st.st_mode):
        return f"special:{stat.S_IFMT(st.st_mode):#o}"
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


class ReadSet:
    """Храним только SHA-256 байтов, переданных парсеру, включая отсутствие файла."""

    def __init__(self):
        self.seen = {}

    def _record(self, path, digest):
        # Не схлопывать имена в чувствительных к регистру каталогах Windows.
        if self.seen.setdefault(str(path), digest) != digest:
            raise InfraError("вход изменился во время collect: повторите проверку", code="input-changed")
        return digest

    def read(self, root, rel):
        path = Path(root) / rel
        try:
            try:
                mode = path.stat().st_mode
            except FileNotFoundError:
                self._record(path, "")
                return None
            if not stat.S_ISREG(mode):
                self._record(path, f"special:{stat.S_IFMT(mode):#o}")
                return None
            raw = path.read_bytes()
        except OSError as exc:
            raise InfraError("не удалось прочитать вход collect", code="input-changed") from exc
        self._record(path, hashlib.sha256(raw).hexdigest())
        return layout.decode(raw)

    def fingerprint(self, path):
        try:
            return self._record(path, _file_hash(path))
        except OSError as exc:
            raise InfraError("не удалось подтвердить вход collect", code="input-changed") from exc


def _input_paths(plan: dict):
    """Список путей-входов плана (относительно корня выгрузки) или None — поле отсутствует/непригодно."""
    paths = plan.get("inputPaths")
    if not isinstance(paths, list) or not all(isinstance(p, str) and p for p in paths):
        return None
    return paths


def _digest(kind, rows, inputs=(), **extra):
    payload = json.dumps({"kind": kind, **extra, "rows": sorted(rows), "inputs": sorted(inputs)},
                         ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(b"otk-input-v1\0" + payload).hexdigest()


def worktree_digest(repo, base_sha, prefix, changes, inputs=(), *, fingerprint=_file_hash):
    """Отпечаток содержимого рабочего дерева по изменённым файлам и прочитанным collect входам (описания
    объектов, конфигурация; плюс baseSha и пути со статусами): повторная правка уже изменённого файла и
    правка файла метаданных вне диффа меняют отпечаток при том же списке путей. Пути changes и inputs — от
    корня выгрузки; prefix только задаёт каталог выгрузки в репозитории для чтения файлов."""
    root = Path(repo) / prefix
    rows = []
    for c in changes:
        rel = c.path
        old = c.old_path or ""
        head_hash = "" if c.status == "D" else fingerprint(root / rel)
        rows.append([c.status, rel, old, head_hash])
    deps = [[rel, fingerprint(root / rel)] for rel in sorted(set(inputs))]
    return _digest("worktree", rows, deps, baseSha=base_sha)


def parent_inputs_digest(parent, paths, *, fingerprint=_file_hash):
    """Отпечаток прочитанных collect входов основной конфигурации (родителя расширения) по её текущему
    содержимому: описание модуля или конфигурация родителя могут измениться отдельно от диффа расширения."""
    root = Path(parent)
    rows = [[rel, fingerprint(root / rel)] for rel in sorted(set(paths))]
    return _digest("parent", rows)


def dirs_digest(base_dir, head_dir, changes, inputs=(), *, fingerprint=_file_hash):
    """Отпечаток содержимого обоих каталогов по изменённым файлам и прочитанным collect входам (статус, пути,
    содержимое «было» и «стало»)."""
    rows = []
    for c in changes:
        base_hash = fingerprint(Path(base_dir) / c.path) if base_dir and c.status in ("M", "D") else ""
        head_hash = fingerprint(Path(head_dir) / c.path) if c.status in ("A", "M") else ""
        rows.append([c.status, c.path, c.old_path or "", base_hash, head_hash])
    deps = [[rel,
             fingerprint(Path(base_dir) / rel) if base_dir else "",
             fingerprint(Path(head_dir) / rel)] for rel in sorted(set(inputs))]
    return _digest("dirs", rows, deps)


def _require_dir(path, label):
    p = Path(path)
    try:
        with os.scandir(p) as entries:
            next(entries, None)
    except OSError as e:
        raise OSError(f"каталог {label} недоступен: {p} ({e})") from e


def _current_inputs(repo, plan: dict):
    """(список (статус, путь), отпечаток содержимого) текущих входов или None — входы не пересчитываются
    (снимок headSha, синтетический план, выгрузки --vendor — их готовит сам прогон)."""
    if plan.get("vendor"):
        return None
    if "headDir" in plan and "baseDir" in plan and plan.get("headSha") is None:
        head = plan.get("headDir")
        if not head:
            return None
        base = plan.get("baseDir")
        _require_dir(head, "проверяемой выгрузки")
        if base:
            _require_dir(base, "выгрузки «было»")
        entries = dirdiff.changes(base, head, lambda rel: False)
        paths = _input_paths(plan) or []
        return ([(c.status, c.path) for c in entries], dirs_digest(base, head, entries, paths))
    if "headSha" in plan and plan["headSha"] is None and plan.get("baseSha") and not plan.get("headDir"):
        prefix = gitdiff.source_prefix(plan.get("source"))
        current = relative_changes(gitdiff.changes(repo, plan["baseSha"], gitdiff.WORKTREE, prefix), prefix)
        entries = [(c.status, c.path) for c in current]
        paths = _input_paths(plan) or []
        return entries, worktree_digest(repo, plan["baseSha"], prefix, current, paths)
    return None


def current_changes(repo, plan: dict):
    """Текущий дифф входов плана в виде changed_files(plan) или None — входы не пересчитываются (снимок
    headSha, синтетический план)."""
    inputs = _current_inputs(repo, plan)
    return None if inputs is None else inputs[0]


_PARENT_FIELDS = ("parentDir", "parentPaths", "parentInputDigest")
_UNSET = object()


def _same_dir(left, right) -> bool:
    """Идентичность существующих каталогов по файловой системе (samefile), а не по строке пути с normcase:
    на Windows каталог NTFS может быть чувствителен к регистру, и Main с main — разные выгрузки. Несуществующий
    или недоступный путь — не совпадение (вызывающий отвечает отказом input-changed)."""
    try:
        return os.path.samefile(left, right)
    except OSError:
        return False


def _verify_parent_binding(plan: dict, parent) -> None:
    """Привязка плана к каталогу основной конфигурации (родителя расширения) из настроек запуска: один и тот же
    разрешённый каталог проверяется здесь и используется исполнением. План расширения без полей родителя при
    настроенном родителе (старый план), план без родителя при настроенном родителе и наоборот отклоняются
    до открытия базы и проб — иначе пробы пошли бы по чужой основной конфигурации."""
    fields = [key for key in _PARENT_FIELDS if key in plan]
    expected = plan.get("parentDir")
    if parent is None:
        if expected is not None:
            raise InfraError(f"план собран с основной конфигурацией ({expected}), а запуск без основной "
                             "конфигурации: пересчитайте план (otk collect) или запустите gate",
                             code="input-changed")
        if fields:
            raise InfraError("план сохранён без отпечатка входов основной конфигурации: пересчитайте план "
                             "(otk collect)", code="input-changed")
        return
    if not fields:
        raise InfraError("план сохранён без отпечатка входов основной конфигурации, а запуск с основной "
                         f"конфигурацией ({parent}): пересчитайте план (otk collect) или запустите gate",
                         code="input-changed")
    if not isinstance(expected, str) or not expected:
        raise InfraError("план сохранён без отпечатка входов основной конфигурации: пересчитайте план "
                         "(otk collect)", code="input-changed")
    if not _same_dir(expected, parent):
        raise InfraError(f"входы основной конфигурации: каталог запуска {parent} не совпадает с parentDir плана "
                         f"({expected}) — пересчитайте план (otk collect) или запустите gate",
                         code="input-changed")


def _verify_parent_inputs(plan: dict, parent=_UNSET) -> None:
    """Сверка прочитанных collect входов основной конфигурации (родителя расширения) с её текущим состоянием.
    Снимок parent, снятый gate (parentDigest), проверяет сам gate; для отдельного плана collect входы родителя
    сверяются здесь — иначе старый план не назначил бы серверные пробы после изменения флагов в родителе.
    parent — разрешённый каталог запуска (тот же, что пойдёт исполнителю): отпечаток считается по нему, а не по
    строке parentDir плана; без него (старые вызовы) — по parentDir плана."""
    if plan.get("parentDigest"):
        return
    planned = plan.get("parentDir")
    if parent is _UNSET:
        parent = planned
    if parent is None:
        if planned is not None or "parentPaths" in plan or "parentInputDigest" in plan:
            raise InfraError("план сохранён без отпечатка входов основной конфигурации: пересчитайте план "
                             "(otk collect)", code="input-changed")
        return
    paths = plan.get("parentPaths")
    expected = plan.get("parentInputDigest")
    if (not isinstance(planned, str) or not planned or not isinstance(paths, list)
            or not all(isinstance(p, str) and p for p in paths)
            or not isinstance(expected, str) or not expected):
        raise InfraError("план сохранён без отпечатка входов основной конфигурации: пересчитайте план "
                         "(otk collect)", code="input-changed")
    try:
        _require_dir(parent, "основной конфигурации")
        digest = parent_inputs_digest(parent, paths)
    except OSError as e:
        raise InfraError(f"входы основной конфигурации недоступны: {e} — пересчитайте план: otk collect",
                         code="input-changed") from e
    if digest != expected:
        raise InfraError("входы основной конфигурации изменились после collect: пересчитайте план (otk collect)",
                         code="input-changed")


def verify_plan_inputs(repo, plan: dict, *, parent=_UNSET) -> None:
    """Сверка входов сохранённого плана с текущим состоянием: план, посчитанный по прежнему диффу (рабочее
    дерево git или каталоги «было»/«стало»), прежнему содержимому изменённых файлов или входов основной
    конфигурации (родителя расширения), не допускает проб по старому коду. План без отпечатка входов не
    пропускается молча — нужно пересчитать collect. parent — разрешённый каталог основной конфигурации из
    настроек запуска (None — её нет): он сверяется с привязкой плана и дальше используется исполнением."""
    if parent is not _UNSET:
        _verify_parent_binding(plan, parent)
    try:
        inputs = _current_inputs(repo, plan)
    except (gitdiff.GitError, OSError) as e:
        raise InfraError(f"входы плана недоступны: {e} — пересчитайте план: otk collect",
                         code="input-changed") from e
    if inputs is None:
        _verify_parent_inputs(plan, parent)
        return
    current, digest = inputs
    if sorted(changed_files(plan)) != sorted(current):
        raise InfraError("входы плана изменились после collect: пересчитайте план (otk collect)",
                         code="input-changed")
    expected = plan.get("inputDigest")
    if not isinstance(expected, str) or not expected or _input_paths(plan) is None:
        raise InfraError("план сохранён без отпечатка входов: пересчитайте план (otk collect)",
                         code="input-changed")
    if expected != digest:
        raise InfraError("содержимое входов плана изменилось после collect: пересчитайте план (otk collect)",
                         code="input-changed")
    _verify_parent_inputs(plan, parent)
