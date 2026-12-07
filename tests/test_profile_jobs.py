import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

from otk_1c.extras import mcp
from otk_1c.extras.profile_jobs import ProfileJobs, WorkerEvents, verified_result
from otk_1c.gate.runner import _announce_results


class ProfileJobsTest(unittest.TestCase):
    def setUp(self):
        self.jobs = ProfileJobs()
        self.addCleanup(self.jobs.close)

    def start(self, source):
        return self.jobs.start([sys.executable, "-c", source], {"input": "worktree", "profile": "quick"})["runId"]

    def test_crashed_worker_is_incomplete_and_can_be_retried(self):
        failed = self.start("print('bad json')")
        self.jobs.active[2].wait(timeout=10)
        result = self.jobs.status(failed)
        self.assertEqual((result["code"], result["verification"], result["bsllsCache"]), (2, None, "unknown"))
        self.assertIsNotNone(result["firstBlocker"])
        retry = self.start("print('no verdict')")
        self.assertNotEqual(retry, failed)
        with self.assertRaises(ValueError):
            self.jobs.cancel("unknown")
        self.assertEqual(self.jobs.status(failed), result)

    def test_success_without_evidence_is_rejected(self):
        for data in ({"code": 0}, {"schema": "otk.gate-result.v1", "code": 0, "verdict": "ok", "infra": []}):
            with self.assertRaises(ValueError):
                verified_result(data, 0)

    def test_progress_before_verdict_and_cooperative_cancel(self):
        run = self.start("""
import json, sys, time
from pathlib import Path
root = Path(sys.argv[-1])
(root/'plan').write_text(json.dumps('p1'), 'utf8')
(root/'static').write_text(json.dumps({'planId':'p1','verification':{'staticInputs':2},'bsllsCache':'hit'}), 'utf8')
(root/'blocker').write_text(json.dumps('first error'), 'utf8')
for attempt in range(500):
    if (root/'cancel').exists(): break
    time.sleep(.02)
print(json.dumps({'code':0,'verdict':'ok','infra':[]}))
""")
        with self.assertRaises(ValueError):
            self.start("raise AssertionError")
        sent = []
        pending = (1, run, 0, False)
        for _ in range(200):
            pending = mcp._notify_pending(self.jobs, pending, sent.append)
            if sent:
                break
            time.sleep(.02)
        self.assertEqual([item["params"]["message"] for item in sent], ["first error"])
        self.assertNotIn("code", self.jobs.status(run))
        mcp._notify_pending(self.jobs, pending, sent.append)
        self.assertEqual(len(sent), 1)
        self.jobs.cancel(run)
        if self.jobs.active:
            self.jobs.active[2].wait(timeout=10)
        self.assertIsNone(mcp._notify_pending(self.jobs, pending, sent.append))
        result = json.loads(sent[-1]["result"]["content"][0]["text"])
        self.assertTrue(sent[-1]["result"]["isError"])
        self.assertEqual((result["state"], result["code"], result["firstBlocker"]), ("cancelled", 2, "first error"))
        self.assertEqual((result["coverageSource"], result["verification"], result["bsllsCache"]),
                         ("completed-static", {"staticInputs": 2}, "hit"))
        self.assertEqual(self.jobs.cancel(run), result)

    def test_platform_downgraded_query_is_not_announced(self):
        class Gate:
            on_blocker = True

            def __init__(self):
                self.events = []

            def announce(self, message):
                self.events.append(message)
        gate = Gate()
        plan = {"source": "src", "queries": [{"id": "q", "module": "m", "line": 5, "unchanged": True}]}
        row = {"kind": "query", "executor": "COM", "outcome": "compile-error", "query": "q", "module": "m",
               "context": "Server", "line": 5, "message": "failure"}
        _announce_results(gate, plan, [row])
        self.assertEqual(gate.events, [])
        plan["queries"][0]["unchanged"] = False
        _announce_results(gate, plan, [row])
        self.assertIn("src/m:5", gate.events[0])

    def test_event_files_are_separate_from_stdout(self):
        with tempfile.TemporaryDirectory() as tmp:
            events = WorkerEvents(Path(tmp))
            events.selected("quick", "intermediate")
            events.planned("plan")
            events.blocker("failure")
            self.assertEqual(json.loads((Path(tmp)/"blocker").read_text("utf8")), "failure")
