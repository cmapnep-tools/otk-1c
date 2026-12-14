"""Единый дифф collect и сверка входов сохранённого плана: список изменённых файлов и отпечаток их содержимого."""
import hashlib
import json
import os
import stat
from pathlib import Path

from ..errors import InfraError
from . import dirdiff, gitdiff


def changed_files(plan: dict) -> list[tuple[str, str]]:
    """Единый дифф collect для Git и каталогов. Зависимости статического анализа не меняют редакцию."""
    changes = [("R" if m.get("renamedFrom") else m["status"], m["path"]) for m in plan["modules"]
               if m.get("reason") != "dependent"]
    changes += [("D", m["path"]) for m in plan["removedModules"]]
    changes += [("R" if m.get("renamedFrom") else m["status"], m["path"]) for m in plan["metadata"]]
    return changes


def _strip(path, prefix):
    return path[len(prefix):] if prefix and path.startswith(prefix) else path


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


def worktree_digest(repo, base_sha, prefix, changes, inputs=()):
    """Отпечаток содержимого рабочего дерева по изменённым файлам и прочитанным collect входам (описания
    объектов, конфигурация; плюс baseSha и пути со статусами): повторная правка уже изменённого файла и
    правка файла метаданных вне диффа меняют отпечаток при том же списке путей."""
    base = Path(repo)
    rows = []
    for c in changes:
        rel = _strip(c.path, prefix)
        old = _strip(c.old_path, prefix) if c.old_path else ""
        head_hash = "" if c.status == "D" else _file_hash(base / (prefix + rel))
        rows.append([c.status, rel, old, head_hash])
    deps = [[rel, _file_hash(base / (prefix + rel))] for rel in sorted(set(inputs))]
    return _digest("worktree", rows, deps, baseSha=base_sha)


def dirs_digest(base_dir, head_dir, changes, inputs=()):
    """Отпечаток содержимого обоих каталогов по изменённым файлам и прочитанным collect входам (статус, пути,
    содержимое «было» и «стало»)."""
    rows = []
    for c in changes:
        base_hash = _file_hash(Path(base_dir) / c.path) if base_dir and c.status in ("M", "D") else ""
        head_hash = _file_hash(Path(head_dir) / c.path) if c.status in ("A", "M") else ""
        rows.append([c.status, c.path, c.old_path or "", base_hash, head_hash])
    deps = [[rel,
             _file_hash(Path(base_dir) / rel) if base_dir else "",
             _file_hash(Path(head_dir) / rel)] for rel in sorted(set(inputs))]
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
        current = gitdiff.changes(repo, plan["baseSha"], gitdiff.WORKTREE, prefix)
        entries = [(c.status, _strip(c.path, prefix)) for c in current]
        paths = _input_paths(plan) or []
        return entries, worktree_digest(repo, plan["baseSha"], prefix, current, paths)
    return None


def current_changes(repo, plan: dict):
    """Текущий дифф входов плана в виде changed_files(plan) или None — входы не пересчитываются (снимок
    headSha, синтетический план)."""
    inputs = _current_inputs(repo, plan)
    return None if inputs is None else inputs[0]


def verify_plan_inputs(repo, plan: dict) -> None:
    """Сверка входов сохранённого плана с текущим состоянием: план, посчитанный по прежнему диффу (рабочее
    дерево git или каталоги «было»/«стало») или прежнему содержимому изменённых файлов, не допускает проб по
    старому коду. План без отпечатка входов не пропускается молча — нужно пересчитать collect."""
    try:
        inputs = _current_inputs(repo, plan)
    except (gitdiff.GitError, OSError) as e:
        raise InfraError(f"входы плана недоступны: {e} — пересчитайте план: otk collect",
                         code="input-changed") from e
    if inputs is None:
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
