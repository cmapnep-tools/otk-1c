"""Named verification for editors, pre-commit hooks and CI jobs."""
import hashlib
import json
import time
from pathlib import Path

from .. import config, model
from ..checks import BY_NAME
from ..gate import output, pipeline, reasons, report, verification
from ..profiles import catalog
from ..sources import checkout, gitdiff, workspace
from . import forecast
from .platform_tools import select_new_inputs

PHASE = {"worktree": "intermediate", "staged": "pre-commit", "revision": "ci"}
STATIC = {"metadata", "platform-api", "analyzers"}


def policy_root(repo, directory):
    root = Path(directory).resolve(strict=True)
    if root.is_relative_to(Path(repo).resolve()) or not (root / "otk.profiles.toml").is_file():
        raise ValueError("Нужен каталог политики оператора вне проверяемого рабочего дерева с otk.profiles.toml")
    for name in ("otk.profiles.toml", "otk.toml", "otk.local.toml"):
        if (root / name).resolve().is_relative_to(Path(repo).resolve()):
            raise ValueError("Настройки оператора ссылаются внутрь проверяемого дерева")
    return root


def select(policy, requested, input_kind, *, preview=False):
    if input_kind not in PHASE:
        raise ValueError("Неизвестный вход проверки")
    entries = {p["id"]: p for p in policy["profiles"]}
    if requested is not None and (not isinstance(requested, str) or requested not in entries):
        raise ValueError("Профиль неизвестен или не разрешён")
    if input_kind == "worktree" or preview:
        if requested is None or entries[requested]["stage"] not in ("intermediate", "before-load"):
            raise ValueError("Для предварительной проверки выберите промежуточный профиль или профиль перед загрузкой")
        return entries[requested]
    required = policy["required"].get(PHASE[input_kind])
    if required is None:
        raise ValueError(f"Не задан обязательный профиль для {PHASE[input_kind]}")
    return entries[required]


def explain_plan(entry, requested, phase, advisory, kind, policy_id, plan, root, designer, *, cache_tools=None):
    checks = [c["id"] for c in entry["checks"]]
    counts = {key: len(plan.get(key, [])) for key in ("modules", "queries", "forms", "smoke", "scenarios", "metadata")}
    shape = [(m["path"], m.get("contexts"), [v.get("name") for v in m.get("changedMethods", [])])
             for m in plan.get("modules", [])]
    scope = hashlib.sha256(json.dumps(shape, sort_keys=True).encode()).hexdigest()
    workload = [policy_id, entry["id"], phase, kind, advisory, designer, checks, counts,
                scope, plan.get("sourceFormat"), plan.get("parentDigest")]
    tools = sorted(name for check in entry["checks"] if check["id"] == "analyzers"
                   for group in check["requiresOneOf"] for name in group)
    workload.extend([tools, plan.get("source")])
    mode = "ci" if kind == "revision" and not advisory else "local"
    if cache_tools is None:
        cache_tools = tools
    estimate = forecast.estimate(root, workload, cache_tools, mode, entry["duration"]["observations"])
    estimate["cacheTools"] = sorted(cache_tools)
    reason = (f"Предварительная проверка по запросу {requested}" if advisory else
              f"Политика проекта required.{phase} требует {entry['id']}")
    duration = forecast.describe(estimate)
    omitted = list(entry["omittedChecks"])
    executors = {"metadata": "ОТК", "platform-api": "ОТК / справка платформы",
                 "probes-server": "COM или YAxUnit", "probes-client": "YAxUnit",
                 "queries": "COM или YAxUnit", "extcheck": "Конфигуратор", "scenarios": "YAxUnit", "smoke": "YAxUnit"}
    planned = []
    for check in entry["checks"]:
        executor = executors.get(check["id"]) or ", ".join(v for group in check["requiresOneOf"] for v in group)
        planned.append({**check, "executor": executor})
    uncovered = [{"module": m["path"], **gap} for m in plan.get("modules", []) for gap in m.get("uncovered", [])]
    no_targets = [c for c in ("queries", "smoke", "scenarios") if c in checks and not counts[c]]
    actions = ", ".join(f"{c['id']} ({c['executor']})" for c in planned if c["id"] not in no_targets)
    summary = (f"{reason}. Проверки: {actions}. Вне профиля: {', '.join(omitted) or 'нет'}. "
               f"Без целей: {', '.join(no_targets) or 'нет'}. Оценка: {duration}.")
    return {"profile": entry["id"], "requested": requested, "reason": reason, "purpose": entry["purpose"],
            "checks": planned, "withoutTargets": no_targets, "contextRequirements": uncovered,
            "coverageLost": [BY_NAME[name].loses for name in omitted], "omittedChecks": omitted,
            "limitations": entry["limitations"],
            "targets": counts, "duration": estimate, "workload": workload, "summary": summary}


def execute(repo, directory, requested, input_kind, *, base=None, designer=False, include_new=None, log=print,
            preview=False, events=None):
    started = time.monotonic()
    repo = Path(repo).resolve()
    if Path(gitdiff.git(repo, "rev-parse", "--show-toplevel").strip()).resolve() != repo:
        raise ValueError("Нужен корень рабочего дерева Git")
    root = policy_root(repo, directory)
    entry = select(catalog(root), requested, input_kind, preview=preview)
    advisory = preview or input_kind == "worktree"
    phase = entry["stage"] if advisory else PHASE[input_kind]
    if events:
        events.selected(entry["id"], phase)
    cfg = config.load(root, defer_source=True)
    env = cfg["environment"]
    checks = {c["id"]: c for c in entry["checks"]}
    cfg["checks"] = {key: "on" if key in checks else "off" for key in BY_NAME}
    tools = []
    if analyzer := checks.get("analyzers"):
        tools = [name for group in analyzer["requiresOneOf"] for name in group]
        env["analyzer"] = "both" if len(tools) == 2 else tools[0]
    static = set(checks) <= STATIC
    worktree = input_kind == "worktree"
    staged = input_kind == "staged"
    if static:
        # Strict static profiles still need a complete gate report, but have no database work.
        env.update(ib="", connection="")

    if input_kind == "revision":
        base = base or cfg.get("hook", {}).get("base")
        if not base:
            raise ValueError("Для CI задайте базовую ревизию в задании или hook.base политики")
        base = gitdiff.rev(repo, base)
    else:
        base = "HEAD"
    # Use the same source detection in the immutable revision and in discovery of untracked files.
    source = pipeline.git_plan_source(repo, gitdiff.rev(repo, "HEAD"), cfg["project"], None)[1] if worktree else None
    if include_new is not None:
        if not worktree or not isinstance(include_new, list) or any(not isinstance(p, str) for p in include_new):
            raise ValueError("includeNew допустим только в рабочем дереве и содержит пути новых файлов")
        selected = tuple(include_new)
        checkout.validate_selection(repo, source, selected)
    else:
        selected = select_new_inputs(repo, source, None) if worktree else ()
    if advisory and static:
        env["requiredContexts"] = []
    run_dir = workspace.new_run(cfg, repo)
    policy_id = hashlib.sha256(json.dumps(cfg, default=str, sort_keys=True).encode()).hexdigest()

    # Only the external runner policy can grant single-writer access to a CI checkout.
    exclusive = (input_kind == "revision" and not advisory and env.get("ciExclusiveCheckout") is True
                 and env.get("analyzer") in ("both", "bsl-analyzer") and "analyzers" in checks)
    cache_tools = [tool for tool in tools if tool != "bsl-analyzer" or
                   (exclusive and env.get("ciBslAnalyzerCache") is True)]
    if "extcheck" in checks and exclusive and env.get("ciExtCheckCache") is True:
        cache_tools.append("extcheck")

    def explain(plan):
        return explain_plan(entry, requested, phase, advisory, input_kind, policy_id, plan, run_dir.parent,
                            designer, cache_tools=cache_tools)

    opts = pipeline.GateOptions(base, exclusive_checkout=exclusive, worktree=worktree, staged=staged,
                                verify_worktree=worktree,
                                reuse_bsla=exclusive and env.get("ciBslAnalyzerCache") is True,
                                reuse_extcheck=exclusive and env.get("ciExtCheckCache") is True,
                                include_new=selected, all_new_selected=worktree and include_new is None,
                                static_only=advisory and static, strict_ci=not advisory, designer=designer,
                                on_blocker=events.blocker if events else None,
                                on_plan=events.planned if events else None,
                                check_cancelled=events.check_cancelled if events else None,
                                explain_profile=explain, on_static=events.static_done if events else None)
    log(f"ОТК {phase}: {entry['id']}, вход {input_kind}")
    summary = pipeline.gate_run(repo, cfg, run_dir, opts, log=log)
    plan = json.loads((run_dir / "otk.json").read_text(encoding="utf8"))
    if worktree and include_new is None and select_new_inputs(repo, source, None) != selected:
        report.reject_stale_input(summary)
        (run_dir / "input-check.json").write_text(json.dumps({"plan": model.plan_id(plan), "valid": False}), "utf8")
        output.write(summary, run_dir, repo)
    result = reasons.gate_result(summary, run_dir)
    result.update(requestedProfile=requested, effectiveProfile=entry["id"], input=input_kind,
                  phase=phase, mandatory=not advisory,
                  planId=model.plan_id(plan), base=plan["baseSha"], head=plan["headSha"],
                  scope=plan["source"], verification=summary["verification"])
    if advisory and result["code"] == 0 and result["status"] != "nothing":
        result["verdict"] = "предварительная проверка пройдена"
    # Read cache provenance only from this plan's own static artifact.
    static_path = run_dir / "static.json"
    artifact = json.loads(static_path.read_text("utf8")) if static_path.is_file() else {}
    result.update(verification.bslls_result(artifact if artifact.get("plan") == result["planId"] else {}))
    evidence = {k: result[k] for k in ("requestedProfile", "effectiveProfile", "phase", "input",
                                       "planId", "head", "base", "code", "mandatory", "bsllsCache")}
    explanation = plan.get("profileExplanation")
    if explanation:
        result["profileExplanation"] = explanation
        result["cacheState"] = forecast.observed(cache_tools, artifact, result["planId"], run_dir)
        evidence.update(executionMode=explanation["duration"]["mode"], cacheState=result["cacheState"])
        if (result["code"] == 0 and result["status"] != "nothing"
                and not any(result.get(k) for k in ("infra", "uncovered", "notChecked"))):
            evidence.update(workload=explanation["workload"], seconds=round(time.monotonic()-started, 3))
    (run_dir / "profile-result.json").write_text(json.dumps(evidence) + "\n", encoding="utf8")
    return result
