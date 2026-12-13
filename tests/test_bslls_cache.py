"""Cache contract across independent IDE and gate processes."""
import json
import multiprocessing
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from otk_1c import local_cache
from otk_1c.analyzers import result_cache
from otk_1c.sources import layout


def invoke(root, *, plan=None, modules=None, cfg=None, output=None, delay=0, rules=(), source="a"):
    repo = root / "repo"
    target = root / "private"
    modules = [{"path": "A.bsl"}] if modules is None else modules
    plan = {"headSha": "new", "baseSha": "old", "source": "."} if plan is None else plan

    def analyzer(*args, **kwargs):
        with (root / "calls").open("a") as stream:
            print("started", file=stream)
        time.sleep(delay)
        if output is not None:
            return output
        return [], {"modules": len(modules), "checkedModules": [m["path"] for m in modules], "criticalChecked": True}

    with (patch.dict(os.environ, {"OTK_BSLLS_CACHE": str(target)}, clear=True),
          patch.object(result_cache.gitdiff, "git", side_effect=lambda *args: args[-1])):
        return result_cache.run(analyzer, repo, plan, root / "tool/ls.exe", root, modules,
                                lambda _: source, lambda _: source,
                                timeout=10, config=cfg or repo / "settings.json", lay=layout.DESIGNER,
                                batch_bytes=100, help_dir=root / "help", critical_rules=rules)


def worker(root, queue):
    queue.put(invoke(root, delay=1)[1]["cache"])


class CacheTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for name in ("repo", "help", "tool/app", "tool/runtime"):
            (self.root / name).mkdir(parents=True)
        for name in ("tool/ls.exe", "tool/app/main.jar", "tool/runtime/modules", "help/shcntx_ru.hbk"):
            (self.root / name).write_bytes(b"v1")

    def test_batch_reuse_and_coverage(self):
        from otk_1c.analyzers import bsl_ls
        rel = "CommonModules/Sample/Ext/Module.bsl"
        calls = []
        old, new = {rel: "a = a;"}, {rel: "a = a;"}
        missing = False

        def analyze(exe, cfg, work, limit):
            side = work.name.split("-")[-1]
            calls.append(side)
            diag = dict(code="SelfAssign", message="self", range={"start": {"line": 0}})
            fi = dict(path=(work / "src" / side / rel).as_uri(), diagnostics=[diag, diag])
            return {"fileinfos": [] if missing else [fi]}, None

        def run():
            with (patch.dict(os.environ, {"OTK_BSLLS_CACHE": str(self.root / "cache")}, clear=True),
                  patch.object(result_cache.gitdiff, "git", side_effect=lambda *args: args[-1]),
                  patch.object(bsl_ls, "_analyze", side_effect=analyze)):
                return result_cache.run(bsl_ls.run, self.root / "repo",
                                        dict(source="src", headSha="head", baseSha="base"),
                                        self.root / "tool/ls.exe", self.root / str(len(calls)), [{"path": rel}],
                                        old.get, new.get, config=self.root / "repo/settings.json",
                                        lay=layout.DESIGNER, timeout=10, batch_bytes=100)

        self.assertEqual(run()[0], [])
        new[rel] = "b = b;"
        found, info = run()
        self.assertEqual(len(found), 2)
        self.assertEqual(info["cacheSides"], {"after": "miss", "before": "hit"})
        self.assertEqual(calls, ["after", "before", "after"])
        old[rel] = new[rel]
        found, info = run()
        self.assertEqual(found, [])
        self.assertEqual(info["cacheSides"], {"after": "hit", "before": "miss"})
        self.assertEqual(run()[1]["cacheSides"], {"after": "hit", "before": "hit"})
        old["Configuration.xml"] = "metadata"
        missing = True
        self.assertEqual(run()[1]["missingModules"], [rel])
        missing = False
        self.assertEqual(run()[1]["cacheSides"], {"after": "hit", "before": "miss"})
        self.assertEqual(calls[-3:], ["before"] * 3)

    def test_inputs(self):
        def status(**kw):
            return invoke(self.root, **kw)[1].get("cache")
        self.assertEqual(status(), "miss")
        self.assertEqual(status(), "hit")
        for file in ("tool/ls.exe", "tool/app/main.jar", "tool/runtime/modules", "help/shcntx_ru.hbk",
                     "help/shcntx_root.hbk", "help/shlang_ru.hbk", "help/shlang_root.hbk"):
            (self.root / file).write_bytes(b"v2")
            self.assertEqual(status(), "miss", file)
        (self.root / "help/shlang_ru.hbk").write_bytes(b"v3")
        self.assertEqual(status(), "miss")
        (self.root / "help/shlang_root.hbk").unlink()
        self.assertEqual(status(), "miss")
        self.assertEqual(status(source="b"), "miss")
        self.assertEqual(status(rules=["SelfAssign"]), "miss")
        self.assertEqual(status(modules=[{"path": "B.bsl"}]), "miss")
        plan = {"headSha": "new", "baseSha": "old", "source": "."}
        for key in ("headSha", "baseSha", "parentDigest", "source"):
            self.assertEqual(status(plan={**plan, key: "different"}), "miss", key)
        cfg = self.root / "repo/settings.json"
        cfg.write_text('{"language":"en"}')
        self.assertEqual(status(), "miss")
        cfg.write_text('{"externalConfiguration":"some-file"}')
        self.assertIsNone(status())

    def test_incomplete_and_corruption(self):
        for info in ({"checkedModules": []}, {"checkedModules": ["A.bsl"], "error": "failure"}):
            invoke(self.root, output=([], info))
        self.assertEqual(invoke(self.root)[1]["cache"], "miss")
        db = sqlite3.connect(self.root / "private/bslls-v1.sqlite")
        with db:
            db.execute("UPDATE entries SET payload=?", (b"[]",))
        db.close()
        self.assertEqual(invoke(self.root)[1]["cache"], "miss")
        self.assertEqual(invoke(self.root)[1]["cache"], "hit")

    def test_processes_and_prune_while_analyzing(self):
        ctx = multiprocessing.get_context("spawn")
        q = ctx.Queue()
        procs = [ctx.Process(target=worker, args=(self.root, q)) for _ in range(2)]
        directory = self.root / "private"
        try:
            for proc in procs:
                proc.start()
            until = time.monotonic() + 15
            while not (self.root / "calls").exists() and time.monotonic() < until:
                time.sleep(0.02)
            self.assertTrue((self.root / "calls").exists())
            with patch.object(local_cache.time, "time", return_value=10):
                local_cache.access(directory, "expired", b"123")
            self.assertIsNone(local_cache.access(directory, "expired"))
            for proc in procs:
                proc.join(20)
                self.assertEqual(proc.exitcode, 0)
            self.assertEqual(sorted(q.get(timeout=2) for _ in procs), ["hit", "miss"])
            self.assertEqual((self.root / "calls").read_text().splitlines(), ["started"])
        finally:
            for proc in procs:
                if proc.is_alive():
                    proc.terminate()
                    proc.join()
            q.close()

    def test_unusable_database_falls_back(self):
        directory = self.root / "private"
        directory.mkdir()
        (directory / "bslls-v1.sqlite").write_bytes(b"damaged SQLite header")
        for _ in range(2):
            found, info = invoke(self.root)
            self.assertEqual(found, [])
            self.assertEqual(info["checkedModules"], ["A.bsl"])
            self.assertNotEqual(info.get("cache"), "hit")
        self.assertEqual(len((self.root / "calls").read_text().splitlines()), 2)

    def test_collect_cache_rebinds_header_and_observes_changed_lines(self):
        from otk_1c.gate.collect import _cached_collect
        from otk_1c.sources.gitdiff import FileChange

        directory = self.root / "private"
        changes = [FileChange("M", "A.bsl", added_lines={10})]
        calls = []

        def collect(head):
            header = {"baseSha": "base", "headSha": head}
            def compute():
                calls.append(head)
                return {**header, "lines": sorted(changes[0].added_lines)}
            return _cached_collect(directory, self.root, header, changes, ".", ["Server"], False, (), compute)

        with patch.object(result_cache.gitdiff, "git", return_value="tree1\ntree2"):
            self.assertEqual(collect("first")["lines"], [10])
            self.assertEqual(collect("second")["headSha"], "second")
            changes[0].added_lines = {20}
            self.assertEqual(collect("third")["lines"], [20])
        self.assertEqual(calls, ["first", "third"])

    def test_storage_limits(self):
        directory = self.root / "private"
        with patch.object(local_cache, "MAX_BYTES", 32), patch.object(local_cache, "MAX_AGE", 5):
            with patch.object(local_cache.time, "time", return_value=10):
                local_cache.access(directory, "a", json.dumps("a" * 20).encode())
            with patch.object(local_cache.time, "time", return_value=11):
                local_cache.access(directory, "b", json.dumps("b" * 20).encode())
                self.assertIsNone(local_cache.access(directory, "a"))
                active = local_cache.access(directory, "b")
            with patch.object(local_cache.time, "time", return_value=17):
                self.assertIsNone(local_cache.access(directory, "b"))
            self.assertEqual(active, "b" * 20)
