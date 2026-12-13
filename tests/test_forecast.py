import json
import tempfile
import unittest
from pathlib import Path

from otk_1c.integrations import forecast


class ForecastTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def add(self, seconds, state="cold", **fields):
        folder = self.root / f"r{len(list(self.root.iterdir()))}"
        folder.mkdir()
        row = dict(workload=["a"], executionMode="ci", code=0, seconds=seconds, cacheState=state)
        row.update(fields)
        (folder / "profile-result.json").write_text(json.dumps(row), "utf8")

    def estimate(self, mode="ci", observations=()):
        return forecast.estimate(self.root, ["a"], ["bslls"], mode, observations)

    def test_no_cross_mode_or_pooled_median(self):
        for n in (92, 400, 87):
            self.add(n)
        self.add(10, "warm")
        self.add(31, "mixed")
        self.add(2, "warm", executionMode="local")
        ci = self.estimate()
        self.assertNotIn("seconds", ci)
        self.assertEqual(ci["samples"], 5)
        self.assertEqual(ci["scenarios"]["cold"], dict(samples=3, confidence="measured", seconds=92,
                                                       minSeconds=87, maxSeconds=400))
        self.assertEqual(ci["scenarios"]["warm"]["seconds"], 10)
        self.assertEqual(ci["scenarios"]["mixed"]["seconds"], 31)
        local = self.estimate("local")
        self.assertEqual(local["scenarios"]["warm"]["seconds"], 2)
        self.assertEqual(local["scenarios"]["warm"]["confidence"], "limited")
        self.assertNotIn("seconds", local["scenarios"]["cold"])
        self.assertIn("мало данных", forecast.describe(local))

    def test_broken_unclassified_legacy_and_nonpassing_history(self):
        for n in (-1, 0, True, float("nan"), float("inf"), 10**400):
            self.add(n)
        for code in (1, 2, False):
            self.add(4, code=code)
        self.add(30, workload=["other"])
        self.add(30, executionMode=None)
        self.add(30, None)
        self.add(30, "unknown")
        (self.root / "r0/profile-result.json").write_text("{", "utf8")
        manual = [{"condition": "other build", "minSeconds": 9, "maxSeconds": 17}]
        result = self.estimate(observations=manual)
        self.assertEqual(result["source"], "unknown")
        self.assertEqual(result["observations"], manual)
        self.assertNotIn("seconds", result)
        self.assertIn("нет истории", forecast.describe(result))

    def test_plan_and_all_sides_have_to_match(self):
        tools = ["bslls", "bsl-analyzer"]
        info = {"checkedModules": ["x"], "cache": "miss", "cacheSides": {"before": "hit", "after": "hit"}}
        artifact = {"plan": "p", "analyzerInfo": {"bslls": info}}
        self.assertEqual(forecast.observed(tools, artifact, "p"), "unknown")
        self.assertEqual(forecast.observed(tools[:1], artifact, "q"), "unknown")
        self.assertEqual(forecast.observed(tools[:1], artifact, "p"), "warm")
        artifact["analyzerInfo"]["bsl-analyzer"] = {"checkedModules": ["x"], "cache": "miss"}
        self.assertEqual(forecast.observed(tools, artifact, "p"), "mixed")
        info["cacheSides"]["after"] = "miss"
        self.assertEqual(forecast.observed(tools[:1], artifact, "p"), "mixed")
        info["cacheSides"]["before"] = "miss"
        self.assertEqual(forecast.observed(tools, artifact, "p"), "cold")
        info["cacheSides"]["before"] = "bypass"
        self.assertEqual(forecast.observed(tools, artifact, "p"), "unknown")
        self.assertEqual(forecast.observed([], {}, "p"), "plain")

    def test_extcheck_requires_complete_current_evidence(self):
        tools = ["bslls", "extcheck"]
        artifact = {"plan": "p", "analyzerInfo": {"bslls": {"checkedModules": ["x"], "cache": "hit"}}}
        def observed():
            return forecast.observed(tools, artifact, "p", self.root)
        self.assertEqual(observed(), "unknown")
        file = self.root / "extcheck-evidence.json"
        for payload, expected in [("{", "unknown"), ("[]", "unknown"),
                                  ('{"complete":false,"cache":"hit"}', "unknown"),
                                  ('{"complete":true,"cache":"miss"}', "mixed"),
                                  ('{"complete":true,"cache":"hit"}', "warm")]:
            file.write_text(payload, "utf8")
            self.assertEqual(observed(), expected)
        self.assertEqual(forecast.observed(tools, artifact, "old", self.root), "unknown")
