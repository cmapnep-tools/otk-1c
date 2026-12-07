"""A single owned source directory per checkout, leased for the entire gate."""
import shutil
import tempfile
import time
from contextlib import contextmanager, suppress
from pathlib import Path

from ..errors import InfraError
from ..filelock import try_lock
from . import checkout, workspace
from .git_source import GitSource


@contextmanager
def lease(repo, cfg):
    base = workspace.run_dir(cfg, repo).resolve()
    if base.is_relative_to(repo.resolve()):
        raise InfraError("--managed-checkout требует runDir вне репозитория", code="config-invalid")
    slot = base / "checkout-v1"
    owner = str(repo.resolve())
    # Publish the owner and the empty directory together. Never adopt an existing directory.
    try:
        if not slot.exists():
            with tempfile.TemporaryDirectory(dir=base) as temp:
                fresh = Path(temp) / "slot"
                fresh.mkdir()
                (fresh / "owner").write_text(owner, encoding="utf-8")
                try:
                    fresh.rename(slot)
                except OSError:
                    if not slot.exists():
                        raise
    except OSError as exc:
        raise InfraError(f"Не удалось подготовить служебный каталог {slot}: {exc}") from exc
    owner_path = slot / "owner"
    try:
        owned = checkout._directory(slot) and owner_path.is_file() and owner_path.read_text(encoding="utf-8") == owner
    except (OSError, UnicodeError) as exc:
        raise InfraError(f"Не удалось прочитать отметку владельца {owner_path}: {exc}", code="config-invalid") from exc
    if not owned:
        raise InfraError(f"Не удалось подтвердить владельца служебного каталога: {owner_path}", code="config-invalid")
    lease_path = slot / "lease"
    try:
        lock = lease_path.open("a+b")
    except OSError as exc:
        raise InfraError(f"Не удалось открыть файл блокировки {lease_path}: {exc}", code="config-invalid") from exc
    with lock:
        if not try_lock(lock):
            raise InfraError("Служебный каталог занят другим прогоном", code="checkout-busy")
        yield slot  # Git revisions are retained by the gate's common repository lease.


def prepare(repo, plan, run_dir, slot):
    src = plan["source"]
    if src == "." or plan.get("sourceFormat") != "designer-xml" or plan.get("scenarioExtensions"):
        return None
    source = GitSource.open(repo, plan["headSha"], src, run_dir)
    if source is None:
        return None
    tree = slot / "tree"
    root = tree / src
    ready = slot / "ready"
    stamp = None
    try:
        marker = ready.read_bytes()
        if marker.startswith((source.oid + " ").encode()):
            stamp = checkout._stamp(root, source, tree, initial=True)
    except OSError:
        marker = b""
    if not stamp or marker != f"{source.oid} {stamp}".encode():
        try:
            stamp = _rebuild(repo, plan, slot, tree, root, ready, source)
        except OSError as exc:
            raise InfraError(f"Не удалось восстановить служебный каталог {slot}: {exc}",
                             code="input-changed") from exc
    return checkout.Admission(repo, plan["headSha"], src, run_dir, source, stamp, tree=tree)


def _rebuild(repo, plan, slot, tree, root, ready, source):
    ready.unlink(missing_ok=True)
    if tree.exists() or tree.is_symlink():
        if not checkout._directory(tree) or tree.resolve().parent != slot:
            raise InfraError("Небезопасный путь служебного дерева", code="config-invalid")
        shutil.rmtree(tree)
    tree.mkdir()
    start = time.perf_counter()
    workspace._extract_blobs(repo, plan["headSha"], plan["source"], [], tree)
    times = workspace.materialization_times.get()
    if times is not None:
        times.append(time.perf_counter() - start)
    stamp = checkout._stamp(root, source, tree, initial=True)
    if not stamp or not checkout._raw_matches(root, source):
        raise InfraError("Служебный каталог не совпадает со снимком Git", code="input-changed")
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="ascii", dir=slot, prefix="ready-", delete=False) as stream:
            tmp = Path(stream.name)
            stream.write(f"{source.oid} {stamp}")
        tmp.replace(ready)
    finally:
        if tmp is not None:
            with suppress(OSError):
                tmp.unlink(missing_ok=True)
    return stamp
