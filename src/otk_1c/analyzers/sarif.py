"""Validate analyzer completion before consuming either live or cached diagnostics."""


def completed_runs(report):
    runs = report.get("runs") if isinstance(report, dict) else None
    if not isinstance(runs, list) or not runs:
        raise ValueError("SARIF: отсутствует результат прогона")
    for i, run in enumerate(runs):
        if not isinstance(run, dict) or not isinstance(run.get("results"), list):
            raise ValueError(f"некорректный runs[{i}].results")
        invocations = run.get("invocations", [])
        if not isinstance(invocations, list):
            raise ValueError(f"некорректный runs[{i}].invocations")
        for j, invocation in enumerate(invocations):
            success = invocation.get("executionSuccessful") if isinstance(invocation, dict) else None
            if success is not True:
                location = f"runs[{i}].invocations[{j}].executionSuccessful"
                if success is False:
                    raise ValueError(f"анализатор сообщил об отказе ({location}=false)")
                raise ValueError(f"отсутствует или некорректен {location}")
    return runs
