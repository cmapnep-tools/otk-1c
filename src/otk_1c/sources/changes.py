def changed_files(plan: dict) -> list[tuple[str, str]]:
    """Единый дифф collect для Git и каталогов. Зависимости статического анализа не меняют редакцию."""
    changes = [("R" if m.get("renamedFrom") else m["status"], m["path"]) for m in plan["modules"]
               if m.get("reason") != "dependent"]
    changes += [("D", m["path"]) for m in plan["removedModules"]]
    changes += [("R" if m.get("renamedFrom") else m["status"], m["path"]) for m in plan["metadata"]]
    return changes
