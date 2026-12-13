"""Speculation cannot supply evidence for a different set of modules."""
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from otk_1c import local_cache
from otk_1c.analyzers import bsl_ls, result_cache
from otk_1c.sources import layout


class ParallelRevisions(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.directory = self.root / "private"
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.exe = self.root / "tool/ls.exe"
        for name in ("app", "runtime"):
            (self.exe.parent / name).mkdir(parents=True)
        self.exe.write_bytes(b"ls")
        self.paths = [f"CommonModules/{m}/Ext/Module.bsl" for m in "AB"]
        self.base = dict.fromkeys(self.paths, "a = a;")
        self.head = self.base.copy()
        self.calls = []
        self.dirty = set(self.paths)
        self.fault = None
        self.barrier = None
        self.done = threading.Event()
        self.enterContext(patch.dict(os.environ, {"OTK_BSLLS_CACHE": str(self.directory)}, clear=True))
        self.enterContext(patch.object(result_cache.gitdiff, "git", side_effect=lambda *args: args[-1]))
        self.capacity = self.enterContext(patch.object(result_cache, "_capacity", return_value=True))
        self.enterContext(patch.object(bsl_ls, "_analyze", side_effect=self.analyze))

    def analyze(self, exe, cfg, work, limit):
        side = work.name.split("-")[-1]
        src = work / "src" / side
        paths = sorted(p.relative_to(src).as_posix() for p in src.rglob("*.bsl"))
        self.calls.append((side, paths))
        if self.barrier and work.name.startswith("probe"):
            self.barrier.wait(5)
        if self.fault == "cancel":
            if side == "after":
                raise KeyboardInterrupt
            threading.Event().wait(0.05)
            self.done.set()
        if self.fault == "change" and side == "after":
            (self.repo / "cfg.json").write_bytes(b"{}")
        if side == "before" and self.fault == "error":
            return None, "failed"
        diag = dict(code="SelfAssign", message="self", range={"start": {"line": 0}})
        files = [dict(path=(src / p).as_uri(), diagnostics=[diag] if p in self.dirty else []) for p in paths]
        if side == "before" and self.fault == "duplicate":
            files.append(files[0])
        if side == "before" and self.fault == "missing":
            files.pop()
        return {"fileinfos": files}, None

    def check(self, enabled=True):
        return result_cache.run(bsl_ls.run, self.repo, dict(source="src", headSha="new", baseSha="old"),
                                self.exe, self.root / "run", [{"path": p} for p in self.paths],
                                self.base.get, self.head.get, config=self.repo / "cfg.json",
                                lay=layout.DESIGNER, timeout=10, batch_bytes=1000, parallel_revisions=enabled)

    def test_overlap_pair_hit_and_each_side_hit(self):
        self.barrier = threading.Barrier(2)
        found, detail = self.check()
        self.assertEqual(found, [])
        self.assertEqual(detail["parallelRevisions"], "used")
        self.assertNotIn("parallelRevisions", self.check()[1])
        self.assertEqual(len(self.calls), 2)
        self.head[self.paths[0]] = "b = b;"
        found, detail = self.check()
        self.assertEqual(len(found), 1)
        self.assertEqual(detail["cacheSides"], {"after": "miss", "before": "hit"})
        self.assertNotIn("parallelRevisions", detail)
        self.base.update(self.head)
        self.assertEqual(self.check()[1]["cacheSides"], {"after": "hit", "before": "miss"})
        self.assertEqual(len(self.calls), 4)

    def test_subset_rebuilt_and_speculation_not_published(self):
        self.dirty.remove(self.paths[1])
        self.assertEqual(self.check()[1]["parallelRevisions"], "discarded")
        self.assertEqual(self.calls[-1], ("before", self.paths[:1]))
        self.assertEqual(len(self.calls), 3)
        self.head[self.paths[1]] = "b = b;"
        self.dirty.update(self.paths)
        self.assertEqual(self.check()[1]["cacheSides"]["before"], "miss")
        self.assertEqual(len(self.calls), 5)

    def test_unused_failure_and_required_failure(self):
        self.fault = "error"
        self.dirty.clear()
        _, detail = self.check()
        self.assertNotIn("error", detail)
        self.assertEqual(detail["cacheSides"], {"after": "miss"})
        self.dirty.update(self.paths)
        self.head[self.paths[0]] = "b = b;"
        self.assertIn("error", self.check()[1])
        for fault in ("duplicate", "missing"):
            self.fault = fault
            self.assertTrue(self.check()[1]["missingModules"])
        self.fault = None
        self.assertEqual(self.check()[1]["cacheSides"], {"after": "miss", "before": "miss"})

    def test_changed_input_invalidates_both_reports(self):
        self.fault = "change"
        _, detail = self.check()
        self.assertEqual(detail["missingModules"], self.paths)
        self.assertEqual(detail["checkedModules"], [])
        self.assertIn("error", detail)
        self.fault = None
        (self.repo / "cfg.json").unlink()
        self.assertEqual(self.check()[1]["cacheSides"], {"after": "miss", "before": "miss"})

    def test_cancel_drains_worker_and_releases_slot(self):
        self.fault = "cancel"
        self.barrier = threading.Barrier(2)
        with self.assertRaises(KeyboardInterrupt):
            self.check()
        self.assertTrue(self.done.is_set())
        self.assertFalse(list((self.root / "run/bslls").glob("probe*")))
        self.fault = None
        self.assertEqual(self.check()[1]["parallelRevisions"], "used")

    def test_slot_busy_no_capacity_disabled_and_new_files(self):
        self.dirty.clear()
        with local_cache.producer(self.directory, "rv", 0) as owned:
            self.assertTrue(owned)
            self.assertNotIn("parallelRevisions", self.check()[1])
        self.head[self.paths[0]] = "v2"
        self.capacity.return_value = False
        self.check()
        self.head[self.paths[0]] = "v3"
        self.capacity.return_value = True
        self.check(False)
        self.base.clear()
        self.head[self.paths[0]] = "v4"
        self.check()
        self.assertEqual([s for s, _ in self.calls], ["after"] * 4)
