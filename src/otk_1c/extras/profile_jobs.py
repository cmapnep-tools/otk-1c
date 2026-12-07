"""Session-owned profile workers. Only the MCP thread reads or changes job state."""
import json
import subprocess
import tempfile
import time
import uuid
from pathlib import Path

from ..errors import InfraError
from ..gate import reasons, verification
from ..public import public_text


class WorkerEvents:
    def __init__(self, directory):
        self.directory = directory

    def publish(self, key, value):
        target = self.directory / key
        pending = target.with_suffix(".tmp")
        pending.write_text(json.dumps(value), encoding="utf8")
        pending.replace(target)

    def check_cancelled(self):
        if (self.directory / "cancel").exists():
            raise InfraError("Проверка отменена клиентом", code="cancelled")

    def selected(self, profile, phase):
        self.publish("selection", {"effectiveProfile": profile, "phase": phase})
        self.check_cancelled()

    def planned(self, plan_id):
        self.publish("plan", plan_id)
        self.check_cancelled()

    def static_done(self, artifact):
        self.publish("static", {"planId": artifact["plan"], "verification": verification.evidence(artifact, {}),
                                **verification.bslls_result(artifact)})
        self.check_cancelled()

    def blocker(self, message):
        self.publish("blocker", public_text(message)[:4096])


def client_result(data):
    """Keep locations, diagnostic messages and evidence, omit artifacts and source excerpts."""
    result = {key: value for key, value in data.items() if key not in ("runDir", "summaryPath", "notes")}
    result.update(runDir=None, summaryPath=None, notes=[])
    result["findings"] = [{k: v for k, v in row.items() if k not in ("text", "sources")}
                          for row in result.get("findings", [])]
    return result


def verified_result(data, returncode):
    if (not isinstance(data, dict) or data.get("schema") != "otk.gate-result.v1"
            or returncode not in (0, 1, 2) or type(data.get("code")) is not int or data["code"] != returncode
            or not isinstance(data.get("infra"), list) or not isinstance(data.get("verdict"), str)):
        raise ValueError("Процесс ОТК не подтвердил вердикт")
    if returncode != 2 and not (data.get("planId") and isinstance(data.get("verification"), dict)):
        raise ValueError("Отсутствует идентификатор плана или отчёт о покрытии")
    return client_result(data)


def first_problem(result):
    if result["code"]:
        for key in ("findings", "infra", "notChecked", "uncovered"):
            for row in result.get(key, []):
                if key == "findings" and row.get("severity") != "error":
                    continue
                where = row.get("file") or row.get("module") or ""
                message = row.get("message") or row.get("reason") or row.get("what") or result["verdict"]
                return f"{where}:{row.get('line', 1)} {message}" if where else message
        return result["verdict"]
    return None


class ProfileJobs:
    """At most one writer to the project's validation base per MCP session."""
    def __init__(self):
        self.jobs = {}
        self.active = None

    def start(self, cmd, args):
        self.refresh()
        if self.active:
            raise ValueError("Уже идёт проверка ОТК")
        temp = tempfile.TemporaryDirectory(prefix="otk-mcp-")
        directory = Path(temp.name)
        try:
            with (directory / "result").open("wb") as output:
                proc = subprocess.Popen([*cmd, "--events-dir", str(directory)], stdin=subprocess.DEVNULL,
                                        stdout=output)
        except BaseException:
            temp.cleanup()
            raise
        run = uuid.uuid4().hex
        self.active = (run, temp, proc, time.monotonic())
        if len(self.jobs) >= 16:
            del self.jobs[next(iter(self.jobs))]
        mandatory = args["input"] != "worktree" and args.get("purpose") != "preview"
        self.jobs[run] = {"runId": run, "input": args["input"], "requestedProfile": args.get("profile"),
                          "mandatory": mandatory, "state": "running", "firstBlocker": None}
        return dict(self.jobs[run])

    def refresh(self):
        if not self.active:
            return
        run, temp, proc, started = self.active
        directory = Path(temp.name)
        state = self.jobs[run]
        rc = proc.poll()
        for file, key in (("selection", "effectiveProfile"), ("plan", "planId"), ("blocker", "firstBlocker")):
            path = directory / file
            if not state.get(key) and path.is_file():
                value = json.loads(path.read_text("utf8"))
                if file == "selection":
                    state.update(value)
                else:
                    state[key] = value
        state["durationSeconds"] = round(time.monotonic() - started, 2)
        if rc is None:
            return
        cancelled = state["state"] == "cancelling"
        try:
            data = json.loads((directory / "result").read_text("utf8"))
            result = verified_result(data, rc)
        except (OSError, ValueError, TypeError):
            result = client_result(reasons.gate_error("Процесс ОТК не подтвердил вердикт", "internal"))
        if cancelled:
            cancellation = client_result(reasons.gate_error("Проверка отменена клиентом", "cancelled"))
            result["infra"] = [r for r in result["infra"] if r.get("reasonCode") != "cancelled"] + cancellation["infra"]
            result["code"] = 2
            result["status"] = "cancelled"
            result["verdict"] = "отменено"
        result["coverageSource"] = "summary" if result.get("verification") is not None else "unknown"
        if result.get("verification") is None and (directory / "static").is_file():
            partial = json.loads((directory / "static").read_text("utf8"))
            if partial["planId"] == state.get("planId"):
                result.update(partial, coverageSource="completed-static")
        result.setdefault("verification", None)
        result.setdefault("bsllsCache", "unknown")
        state.update(result)
        if not cancelled and not state["firstBlocker"]:
            state["firstBlocker"] = first_problem(result)
        state["state"] = "cancelled" if cancelled else "finished"
        self.active = None
        temp.cleanup()

    def status(self, run):
        self.refresh()
        if not isinstance(run, str) or run not in self.jobs:
            raise ValueError("Неизвестный runId в этой сессии")
        return dict(self.jobs[run])

    def cancel(self, run):
        state = self.status(run)
        if state["state"] == "running":
            (Path(self.active[1].name) / "cancel").touch()
            self.jobs[run]["state"] = "cancelling"
        return self.status(run)

    def close(self):
        if self.active:
            self.cancel(self.active[0])
        if self.active:
            self.active[2].wait()
            self.refresh()
