"""Reparse paired Designer transcripts, never trust a cached verdict."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from otk_1c.probes import ext_evidence as cache
from otk_1c.probes.executors import extended_check as ext
from otk_1c.probes.platform import exe_name
from test_extcheck_forms import COMPILED, DUMP, FORM_BASE, FORM_HEAD, FORM_PATH, OBJ, OBJ_PATH, FakePlatform


class EvidenceTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.repo = root / "repo"
        self.source = self.repo / "cf"
        for name, text in DUMP.items():
            p = self.source / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text, encoding="utf8")
        self.run_dir = root / "runs" / "r1"
        self.run_dir.mkdir(parents=True)
        self.platform = FakePlatform(after=COMPILED, before=COMPILED)
        p = self.platform
        p.ib, p.bin, p.connection = root / "ib", root / "bin", None
        p.ib.mkdir()
        p.bin.mkdir()
        self.exe = p.bin / exe_name("1cv8")
        self.exe.write_bytes(b"tool")
        self.database = p.ib / "1Cv8.1CD"
        self.database.write_bytes(b"db")
        self.state = p.ib / "otk-state.json"
        self.state.write_text("{}", encoding="utf8")
        self.plan = {"strictCI": True, "inputMode": "revision",
                     "sourceFormat": "designer-xml", "headSha": "a" * 40, "baseSha": "b" * 40}
        self.ctx = SimpleNamespace(repo=self.repo, run_dir=self.run_dir, platform=p, plan=self.plan,
                                   cfg={"project": {}}, session=None)
        self.entries = [{"path": FORM_PATH, "owner": "Справочник.Товары.Форма.Форма", "kind": "FormModule"},
                        {"path": OBJ_PATH, "owner": "Справочник.Товары", "kind": "ObjectModule"}]
        for e in self.entries:
            e.update(contexts=["Server"], status="M")
        self.head = {FORM_PATH: FORM_HEAD, OBJ_PATH: OBJ}
        self.base = {FORM_PATH: FORM_BASE, OBJ_PATH: OBJ}
        self.admitted = patch.object(cache.workspace, "uses_checkout", return_value=True)
        self.admitted.start()
        self.addCleanup(self.admitted.stop)

    def prepare(self):
        ev = cache.Evidence()
        ev.prepare(self.ctx, "up-to-date")
        return ev

    def check(self, ev=None):
        ev = ev or self.prepare()
        token = cache.active.set(ev)
        self.platform.calls.clear()
        covered = {}
        try:
            findings, _ = ext.run(self.platform, self.run_dir, self.source, self.entries,
                                  lambda e: self.base[e["path"]], lambda e: self.head[e["path"]],
                                  lambda e: "", covered=covered)
        finally:
            cache.active.reset(token)
        return ev, covered, findings

    def seed(self):
        ev, covered, findings = self.check()
        self.assertTrue(ev.complete)
        self.assertFalse(findings)
        self.assertEqual(len(covered), 2)
        self.assertEqual(len(self.platform.calls), 5)
        ev.publish()
        return ev

    def test_replay_reparses_both_logs_and_never_touches_designer(self):
        self.seed()
        self.plan["profileExplanation"] = {"history": 42}
        with patch.object(ext, "parse", wraps=ext.parse) as parse:
            ev, covered, findings = self.check()
        self.assertTrue(ev.hit)
        self.assertFalse(self.platform.calls)
        self.assertEqual(parse.call_count, 2)
        self.assertEqual(set(covered), {FORM_PATH, OBJ_PATH})
        self.assertFalse(findings)

    def test_each_input_invalidates(self):
        self.seed()
        for obj, key in ((self.plan, "headSha"), (self.plan, "baseSha"), (self.head, FORM_PATH), (self.base, OBJ_PATH)):
            with patch.dict(obj, {key: obj[key] + "x"}):
                self.assertFalse(self.check()[0].hit)
        for path in self.exe, self.state, self.database:
            content = path.read_bytes()
            path.write_bytes(content + b"!")
            self.assertFalse(self.check()[0].hit)
            path.write_bytes(content)

    def test_miss_on_missing_side_or_invalid_payload(self):
        ev = self.seed()
        payload = ev.payload()
        del payload["logs"]["before"]
        for data in (payload, None, [], {"logs": {}, "created": 0}):
            with patch.object(cache.local_cache, "access", return_value=data):
                self.assertFalse(self.check()[0].hit)
                self.assertEqual(len(self.platform.calls), 5)

    def test_no_canary_no_coverage_and_no_republication(self):
        ev = self.seed()
        payload = ev.payload()
        payload["logs"]["before"][1] = "no compilation"
        with patch.object(cache.local_cache, "access", return_value=payload) as access:
            replay, covered, findings = self.check()
            replay.publish()
            self.assertEqual(access.call_count, 1)
        self.assertFalse(replay.complete)
        self.assertFalse(covered)
        self.assertTrue(findings)

    def test_missing_status_and_unsupported_build_bypass(self):
        self.seed()
        self.ctx.session = object()
        self.assertFalse(self.prepare().ready)
        self.ctx.session = None
        ev = cache.Evidence()
        ev.prepare(self.ctx, "full")
        self.assertFalse(ev.ready)
        self.state.unlink()
        self.assertFalse(self.prepare().ready)

    def test_cleanup_failure_does_not_seed(self):
        with patch.object(self.platform, "delete_extension", return_value=(1, 0, "failed")):
            with self.assertRaises(ext.Failed):
                self.check()
        self.assertFalse(self.check()[0].hit)

    def test_changed_tools_during_run_bypass(self):
        self.seed()
        ev = self.prepare()
        self.state.write_text(json.dumps({"tools": "new"}), encoding="utf8")
        self.assertFalse(self.check(ev)[0].hit)
        self.assertEqual(len(self.platform.calls), 5)

    def test_rejects_unverified_gate_and_non_ci_input(self):
        ev = self.prepare()
        with patch.object(ev, "publish") as publish:
            for summary in ({"code": 1}, {"code": 2}, {"code": 0, "infra": ["failed"]},
                            {"code": 0, "notChecked": ["gap"]}, {"code": 0, "uncovered": ["gap"]}):
                ev.finish(summary, False)
            ev.finish({"code": 0}, True)
            publish.assert_not_called()
            ev.finish({"code": 0}, False)
            publish.assert_called_once()
        for mode in ("worktree", "staged"):
            with patch.dict(self.plan, inputMode=mode):
                self.assertFalse(self.prepare().ready)

    def test_database_replaced_during_probes(self):
        self.seed()
        ev = self.prepare()
        self.database.rename(self.database.with_suffix(".old"))
        self.database.write_bytes(b"db")
        self.assertFalse(self.check(ev)[0].hit)
        self.assertEqual(len(self.platform.calls), 5)
