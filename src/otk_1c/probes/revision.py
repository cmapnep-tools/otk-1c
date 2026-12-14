"""Подтверждение, что рабочая база содержит изменённый набор проверяемой редакции проекта.

Сверяется только изменённый набор плана (дифф), а не вся редакция целиком: модули `.bsl` (включая модули
форм) и содержимое форм `Form.xml` выгрузки Конфигуратора — побайтово после нормализации BOM и переводов
строк. Для исходников EDT модуль проекта сравнивается с модулем формы/объекта из базы; `Form.form` с
`Form.xml` базы не сравнивается. Метаданные (`.mdo`/`.xml`), новые, удалённые и переименованные объекты,
защищённые или неизвестные файлы, сбой/тайм-аут/пустая выгрузка — `unknown`: отсутствие файла в частичной
выгрузке не доказывает его отсутствия в базе. Служебные файлы выгрузки (`ConfigDumpInfo.xml`) в изменённом
наборе не сравниваются и не блокируют сверку. База только читается (частичная выгрузка объектов).
"""
from dataclasses import dataclass, field
from pathlib import Path

from ..sources import gitdiff, layout
from . import build, edt

BOM = b"\xef\xbb\xbf"
# служебные файлы выгрузки Конфигуратора: попадают в план как metadata, но объекта конфигурации не меняют
SERVICE_FILES = frozenset({"configdumpinfo.xml"})


@dataclass
class RevisionState:
    """Исход сверки изменённого набора редакции проекта с рабочей базой: present | mismatch | unknown и детали."""
    status: str
    compared: list[str] = field(default_factory=list)
    mismatched: list[str] = field(default_factory=list)
    unchecked: list[dict[str, str]] = field(default_factory=list)
    detail: str = ""

    def describe(self) -> str:
        """Краткое описание для причины «не проверено» и журнала."""
        parts: list[str] = []
        if self.detail:
            parts.append(self.detail)
        if self.mismatched:
            shown = ", ".join(self.mismatched[:3]) + (" …" if len(self.mismatched) > 3 else "")
            parts.append(f"отличается от базы: {shown}")
        elif self.compared:
            parts.append(f"сверено изменённых файлов: {len(self.compared)}")
        if self.unchecked:
            rows = [f"{item['path']} ({item['reason']})" for item in self.unchecked[:3]]
            if len(self.unchecked) > 3:
                rows.append(f"ещё {len(self.unchecked) - 3}")
            parts.append("не сравнено: " + "; ".join(rows))
        return "; ".join(parts)


def normalize(data: bytes) -> bytes:
    """Байты модуля без BOM и с переводами строк LF — для сравнения независимо от платформы."""
    if data.startswith(BOM):
        data = data[len(BOM):]
    return data.replace(b"\r\n", b"\n").replace(b"\r", b"\n")


def _service_file(rel: str) -> bool:
    """Служебный файл выгрузки (ConfigDumpInfo.xml): в план попадает как metadata, но сверке не подлежит."""
    return rel.rsplit("/", 1)[-1].casefold() in SERVICE_FILES


def _changes(repo: Path, plan: dict) -> list[tuple[str, str]]:
    """Изменённые файлы плана (статус, путь от корня исходников): plan для --dir, gitdiff для git."""
    if plan.get("headDir"):
        modules = [m for m in plan.get("modules", []) if m.get("reason") != "dependent"]
        return build._dir_changes({**plan, "modules": modules})
    base, head = plan.get("baseSha"), plan.get("headSha")
    if not base:
        raise gitdiff.GitError("в плане нет baseSha")
    prefix = gitdiff.source_prefix(plan.get("source", ""))
    out = []
    for change in gitdiff.changes(repo, base, head or gitdiff.WORKTREE, prefix):
        rel = change.path[len(prefix):] if prefix and change.path.startswith(prefix) else change.path
        out.append((change.status, rel))
    return out


def _object_name(a: layout.Addr) -> str | None:
    """Строка -listFile владельца модуля: Configuration для корня, иначе вид и имя объекта."""
    if not a.collection:
        return "Configuration"
    return edt.list_name(a.collection, a.name)


def _form_name(a: layout.Addr) -> str | None:
    """Строка -listFile формы объекта или общей формы."""
    if not a.collection:
        return None
    return edt.list_name(a.collection, a.name, a.sub if a.kind == "FormModule" else None)


def _targets(changes: list[tuple[str, str]], lay: layout.Layout
             ) -> tuple[list[dict[str, str]], list[dict[str, str]], list[str]]:
    """Изменения -> [(файл проекта, путь в выгрузке, строка -listFile, вид)], что не сравнивается, служебные."""
    targets: list[dict[str, str]] = []
    unchecked: list[dict[str, str]] = []
    ignored: list[str] = []
    for status, rel in changes:
        if _service_file(rel):
            ignored.append(rel)
            continue
        if status != "M":
            why = {"A": "новый объект не сравнивается", "D": "удалённый объект не сравнивается",
                   "R": "переименованный объект не сравнивается"}.get(status, "изменение не сравнивается")
            unchecked.append({"path": rel, "reason": why})
            continue
        if lay is layout.EDT and (rel == "Form.form" or rel.endswith("/Form.form")):
            unchecked.append({"path": rel, "reason": "форма EDT (Form.form) не сравнивается с Form.xml базы"})
            continue
        a = lay.parse(rel) if rel.endswith(".bsl") else None
        if a is not None:
            db_rel = lay.to_designer(rel)
            if db_rel is None:
                unchecked.append({"path": rel, "reason": "путь не пересчитывается в выгрузку Конфигуратора"})
                continue
            name = _form_name(a) if a.kind == "FormModule" else _object_name(a)
            if name is None:
                unchecked.append({"path": rel, "reason": "вид объекта неизвестен для -listFile"})
                continue
            targets.append({"source": rel, "dump": db_rel, "name": name, "kind": "module"})
            continue
        if lay is layout.DESIGNER and rel.endswith("/Ext/Form.xml"):
            module = lay.form_module(rel)
            a = lay.parse(module) if module else None
            name = _form_name(a) if a is not None and a.kind == "FormModule" else None
            if name:
                targets.append({"source": rel, "dump": rel, "name": name, "kind": "form"})
            else:
                unchecked.append({"path": rel, "reason": "форма не опознана для -listFile"})
            continue
        reason = ("метаданные не сравниваются" if rel.endswith((".xml", ".mdo", ".form", ".bin"))
                  else "файл не сравнивается")
        unchecked.append({"path": rel, "reason": reason})
    return targets, unchecked, ignored


def revision_state(platform, source_root, plan: dict, repo, run_dir) -> RevisionState:
    """Сверить изменённые модули и формы плана с частичной выгрузкой рабочей базы.

    Возвращает RevisionState: status present — все сравнимые изменённые файлы совпали и не осталось
    несравнённых; mismatch — есть отличающийся изменённый файл; unknown — сравнение невозможно или неполно
    (причина — в деталях). Вся редакция целиком не сверяется: только изменённый набор плана.
    """
    source_root, run_dir = Path(source_root), Path(run_dir)
    fmt = plan.get("sourceFormat")
    lay = layout.get(fmt) if fmt in layout.FORMATS else (layout.detect(source_root) or layout.DESIGNER)
    try:
        changes = _changes(Path(repo), plan)
    except Exception as exc:  # noqa: BLE001 - нет диффа плана: редакция не подтверждена
        return RevisionState("unknown", detail=f"не удалось получить изменения плана: {exc}")
    targets, unchecked, ignored = _targets(changes, lay)
    if not targets:
        if unchecked:
            return RevisionState("unknown", unchecked=unchecked,
                                 detail="в плане нет изменённых модулей и форм для сравнения")
        detail = ("изменены только служебные файлы выгрузки — сверять нечего" if ignored
                  else "изменённых модулей и форм в плане нет — сверять нечего")
        return RevisionState("present", detail=detail)
    names = sorted({target["name"] for target in targets})
    target_dir = run_dir / "revision"
    try:
        edt.from_ib(platform, source_root, target_dir / "dump", names, (), label="revision-dump")
    except Exception as exc:  # noqa: BLE001 - выгрузка не удалась, тайм-аут: редакция не подтверждена
        return RevisionState("unknown", unchecked=unchecked, detail=f"выгрузка из рабочей базы не удалась: {exc}")
    dump = target_dir / "dump"
    files = [p for p in dump.rglob("*") if p.is_file()] if dump.is_dir() else []
    if not files:
        return RevisionState("unknown", unchecked=unchecked, detail="выгрузка из рабочей базы пуста")
    compared: list[str] = []
    mismatched: list[str] = []
    for target in targets:
        source = source_root / target["source"]
        database = dump / target["dump"]
        try:
            source_bytes = source.read_bytes()
        except OSError as exc:
            unchecked.append({"path": target["source"],
                              "reason": f"файл проекта не прочитан: {exc.strerror or exc}"})
            continue
        if not database.is_file():
            unchecked.append({"path": target["source"], "reason": f"нет в выгрузке базы ({target['dump']})"})
            continue
        try:
            database_bytes = database.read_bytes()
        except OSError as exc:
            unchecked.append({"path": target["source"],
                              "reason": f"файл выгрузки базы не прочитан: {exc.strerror or exc}"})
            continue
        compared.append(target["source"])
        if normalize(source_bytes) != normalize(database_bytes):
            mismatched.append(target["source"])
    if mismatched:
        status = "mismatch"
    elif unchecked or not compared:
        if not unchecked:
            unchecked.append({"path": "*", "reason": "нечего сравнить"})
        status = "unknown"
    else:
        status = "present"
    return RevisionState(status, compared=compared, mismatched=mismatched, unchecked=unchecked)
