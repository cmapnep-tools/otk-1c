"""SARIF cache regressions with the real comparison, mirror and SQLite storage."""
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from otk_1c import local_cache
from otk_1c.analyzers import bsl_analyzer as adapter, bsla_cache
from otk_1c.sources import workspace


class TestSarifCache(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.d = Path(temp.name).resolve()
        self.repo = self.d / "repo"
        self.root = self.repo / "src"
        self.rel = "CommonModules/Sample/Ext/Module.bsl"
        f = self.root / self.rel
        f.parent.mkdir(parents=True)
        f.write_text("a = 1;\nb = 2;", encoding="utf8")
        self.exe = self.d / "analyzer"
        self.exe.write_bytes(b"binary")
        self.cache = self.d / "cache"
        self.plan = dict(inputMode="revision", strictCI=True, source="src", baseSha="base", headSha="head")
        self.modules = [dict(path=self.rel, status="M")]
        self.env = {}
        self.calls = []
        self.clean = False
        self.failure = None
        self.iteration = 0
        self.admission = SimpleNamespace(root=self.root)
        self.addCleanup(workspace.verified_checkout.reset, workspace.verified_checkout.set(self.admission))
        for ctx in [
            patch.dict(os.environ, OTK_BSLLS_CACHE=str(self.cache)),
            patch.object(bsla_cache.gitdiff, "git", side_effect=lambda *args: args[-1]),
            patch.object(adapter, "rule_ids", return_value=["MagicNumber"]),
            patch.object(adapter, "_analyze", side_effect=self.analyze),
        ]:
            ctx.start()
            self.addCleanup(ctx.stop)

    def analyze(self, exe, tree, paths, cfg, cache, out, *args):
        self.calls.append(out.name)
        if self.failure == out.name:
            return None, "failed"
        out.mkdir(parents=True)
        results = []
        if not self.clean:
            for line in range(1, 3 if out.name == "out-after" else 2):
                loc = dict(artifactLocation=dict(uri=(tree / paths[0]).as_posix()), region=dict(startLine=line))
                results.append(dict(ruleId="MagicNumber", message=dict(text="number"),
                                    locations=[dict(physicalLocation=loc)]))
        run = dict(tool=dict(driver=dict(name="bsl-analyzer")), results=results,
                   properties=dict(baseline=dict(complete=True, state="disabled")))
        report = out / "bsl-analyzer.sarif"
        report.write_text(json.dumps(dict(version="2.1.0", runs=[run])), encoding="utf8")
        return adapter.parse_sarif(report, tree), None

    def gate(self, *, stale=False, critical=(), summary=None, parent=None):
        self.iteration += 1
        self.work = self.d / str(self.iteration)
        self.session = bsla_cache.Session(self.plan)
        token = bsla_cache.active.set(self.session)
        try:
            result = adapter.run(self.exe, self.work, self.work / "cache", self.root, self.modules,
                                 lambda _: "a = 1;", lambda _: "a = 1;\nb = 2;", self.env, self.repo,
                                 critical_rules=critical, parent=parent)
            self.session.finish(summary or {"code": 0}, stale)
            return result
        finally:
            bsla_cache.active.reset(token)

    def test_pair_rebased_and_compared(self):
        first, info = self.gate()
        self.assertEqual(info["cache"], "miss")
        second, info = self.gate()
        self.assertEqual(info["cache"], "hit")
        self.assertEqual(self.calls, ["out-after", "out-before"])
        self.assertEqual(first, second)
        self.assertEqual([i["line"] for i in second], [2])
        before = self.work / "bsla/out-before/bsl-analyzer.sarif"
        self.assertIn((self.work / "bsla/before").as_posix(), before.read_text(encoding="utf8"))

    def test_clean_single_side(self):
        self.clean = True
        self.gate()
        self.assertEqual(self.gate()[1]["cache"], "hit")
        self.assertEqual(self.calls, ["out-after"])

    def test_invalidate(self):
        self.gate()
        for change in [
            lambda: self.plan.update(baseSha="base2"),
            lambda: self.plan.update(headSha="head2"),
            lambda: self.modules[0].update(reason="changed"),
            lambda: self.exe.write_bytes(b"other"),
            lambda: self.env.update(minPlatform="8.3.23"),
            lambda: self.env.update(bslAnalyzerTimeout=100),
            lambda: (self.repo / ".bsl-language-server.json").write_bytes(b'{"language":"en"}'),
        ]:
            change()
            self.assertEqual(self.gate()[1]["cache"], "miss")
        with patch.dict(os.environ, BSL_ANALYZER_WORKERS="2"):
            self.assertEqual(self.gate()[1]["cache"], "miss")
        with patch.object(local_cache, "implementation", return_value="new"):
            self.assertEqual(self.gate()[1]["cache"], "miss")
        findings, info = self.gate(critical=["MagicNumber"])
        self.assertEqual(info["cache"], "miss")
        self.assertEqual(len(findings), 2)

    def test_bypass(self):
        self.gate()
        for mode in ("worktree", "staged"):
            with patch.dict(self.plan, inputMode=mode):
                self.assertEqual(self.gate()[1]["cache"], "bypass")
        with patch.dict(self.plan, strictCI=False):
            self.assertEqual(self.gate()[1]["cache"], "bypass")
        with patch.object(self.admission, "root", self.repo):
            self.assertEqual(self.gate()[1]["cache"], "bypass")
        self.assertNotIn("cache", self.gate(parent=self.root)[1])
        (self.repo / "bsl-analyzer.toml").write_bytes(b"")
        self.assertEqual(self.gate()[1]["cache"], "bypass")
        with patch.dict(os.environ, OTK_BSLLS_CACHE=str(self.repo)):
            self.assertEqual(self.gate()[1]["cache"], "bypass")

    def test_do_not_publish(self):
        for failure in ("out-before", "out-after"):
            self.failure = failure
            self.assertIn("error", self.gate()[1])
        self.failure = None
        self.gate(stale=True)
        for s in ({"code": 1}, {"code": 0, "infra": [1]}, {"code": 0, "notChecked": [1]},
                  {"code": 0, "uncovered": [1]}):
            self.assertEqual(self.gate(summary=s)[1]["cache"], "miss")
        self.assertEqual(self.gate()[1]["cache"], "miss")
        self.assertFalse(self.session.changed())
        self.exe.write_bytes(b"replaced")
        self.assertTrue(self.session.changed())

    def test_corruption_age_and_missing_side(self):
        self.gate()
        for mutation in [
            lambda rec: rec["reports"].pop("before"),
            lambda rec: rec["reports"]["after"]["runs"][0]["properties"]["baseline"].update(complete=False),
            lambda rec: rec.update(created=0),
            lambda rec: rec.update(root="unrelated"),
            lambda rec: rec.update(paths=[]),
        ]:
            key = self.session.key
            record = local_cache.access(self.cache, key, name=bsla_cache.NAME)
            mutation(record)
            local_cache.access(self.cache, key, json.dumps(record).encode(), name=bsla_cache.NAME)
            self.assertEqual(self.gate()[1]["cache"], "miss")
        db = sqlite3.connect(self.cache / (bsla_cache.NAME + ".sqlite"))
        with db:
            db.execute("UPDATE entries SET digest='bad'")
        db.close()
        self.assertEqual(self.gate()[1]["cache"], "miss")
