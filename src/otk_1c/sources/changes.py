from ..errors import InfraError
from . import dirdiff, gitdiff


def changed_files(plan: dict) -> list[tuple[str, str]]:
    """Единый дифф collect для Git и каталогов. Зависимости статического анализа не меняют редакцию."""
    changes = [("R" if m.get("renamedFrom") else m["status"], m["path"]) for m in plan["modules"]
               if m.get("reason") != "dependent"]
    changes += [("D", m["path"]) for m in plan["removedModules"]]
    changes += [("R" if m.get("renamedFrom") else m["status"], m["path"]) for m in plan["metadata"]]
    return changes


def current_changes(repo, plan: dict):
    """Текущий дифф входов плана в виде changed_files(plan) или None — входы не пересчитываются (снимок
    headSha, синтетический план)."""
    if "headDir" in plan and "baseDir" in plan and plan.get("headSha") is None:
        head = plan.get("headDir")
        if not head:
            return None
        return [(c.status, c.path) for c in dirdiff.changes(plan.get("baseDir"), head, lambda rel: False)]
    if "headSha" in plan and plan["headSha"] is None and plan.get("baseSha") and not plan.get("headDir"):
        prefix = gitdiff.source_prefix(plan.get("source"))
        return [(c.status, c.path[len(prefix):])
                for c in gitdiff.changes(repo, plan["baseSha"], gitdiff.WORKTREE, prefix)]
    return None


def verify_plan_inputs(repo, plan: dict) -> None:
    """Сверка входов сохранённого плана с текущим состоянием: план, посчитанный по прежнему диффу (рабочее
    дерево git или каталоги «было»/«стало»), не допускает проб по старому коду."""
    try:
        current = current_changes(repo, plan)
    except (gitdiff.GitError, OSError) as e:
        raise InfraError(f"входы плана недоступны: {e} — пересчитайте план: otk collect",
                         code="input-changed") from e
    if current is not None and sorted(changed_files(plan)) != sorted(current):
        raise InfraError("входы плана изменились после collect: пересчитайте план (otk collect)",
                         code="input-changed")
