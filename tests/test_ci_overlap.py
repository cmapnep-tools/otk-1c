"""Concurrency contract for mandatory CI revision gates."""
import dataclasses
import threading
import unittest
from contextvars import ContextVar
from unittest.mock import Mock, patch

from otk_1c import checks
from otk_1c.gate import pipeline
from otk_1c.sources import checkout, workspace


class TestOverlap(unittest.TestCase):
    def setUp(self):
        self.cfg = {"project": {}, "environment": {"ciOverlapPlatform": True, "ib": "test"},
                    "checks": {"analyzers": "on", "extcheck": "on"}}
        self.gate = checks.Gate(self.cfg)
        self.opts = pipeline.GateOptions("base", strict_ci=True, exclusive_checkout=True)
        self.plan = dict(inputMode="revision", sourceFormat="designer-xml", modules=[dict(reason="changed")])

    def test_opt_in_only(self):
        def allowed(**changes):
            return pipeline._allow_overlap(dataclasses.replace(self.opts, **changes), self.cfg, self.plan, self.gate)
        self.assertFalse(allowed())
        token = workspace.verified_checkout.set(Mock(spec=checkout.Admission))
        self.addCleanup(workspace.verified_checkout.reset, token)
        self.assertTrue(allowed())
        for flag in ("fast", "worktree", "staged", "static_only", "managed_checkout", "vendor"):
            self.assertFalse(allowed(**{flag: True}))
        self.assertFalse(allowed(strict_ci=False))
        self.assertFalse(allowed(exclusive_checkout=False))
        for change in (dict(inputMode="staged"), dict(parentDigest="parent"), dict(sourceFormat="edt"),
                       dict(scenarioExtensions=["X"]), dict(modules=[])):
            with patch.dict(self.plan, change):
                self.assertFalse(allowed())
        for change in (dict(ciOverlapPlatform=False), dict(ib=""), dict(connection="user")):
            with patch.dict(self.cfg["environment"], change):
                self.assertFalse(allowed())
        self.gate.blocked.add("analyzers")
        self.assertFalse(allowed())

    def test_parallel_isolated_errors_and_single_blocker(self):
        barrier = threading.Barrier(2, timeout=5)
        messages, done, times = [], [], {}
        self.gate.on_blocker = messages.append
        caller = threading.get_ident()
        marker = ContextVar("marker")
        marker.set("lease")

        def finish():
            self.assertEqual(marker.get(), "lease")
            self.assertNotEqual(threading.get_ident(), caller)
            barrier.wait()
            self.gate.failed("analyzers", "static failure")
            return self.gate.take()

        def platform(other):
            self.assertEqual(threading.get_ident(), caller)
            barrier.wait()
            other.failed("extcheck", "platform failure")
            self.assertIn("platform failure", other.take()["infra"][0]["message"])
            return False, "failed"

        result, status = pipeline._concurrent_steps(self.cfg, self.gate, finish, done.append, platform, times)
        self.assertEqual(done, [result])
        self.assertEqual(len(result["infra"]), 1)
        self.assertIn("static failure", result["infra"][0]["message"])
        self.assertEqual(status, (False, "failed"))
        self.assertEqual(len(messages), 1)
        self.assertIn("overlap", times)

    def test_failure_in_either_step_never_returns_success(self):
        def fail(*args):
            raise RuntimeError("broken")
        for static, platform in ((fail, lambda other: (True, None)), (lambda: {}, fail)):
            with self.assertRaisesRegex(RuntimeError, "broken"):
                pipeline._concurrent_steps(self.cfg, self.gate, static, lambda _: None, platform, {})

    def test_cancellation_drains_worker(self):
        done = threading.Event()
        release = threading.Event()

        def finish():
            self.assertTrue(release.wait(5))
            done.set()
            return {}

        def cancel(other):
            release.set()
            raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            pipeline._concurrent_steps(self.cfg, self.gate, finish, lambda _: None, cancel, {})
        self.assertTrue(done.is_set())
