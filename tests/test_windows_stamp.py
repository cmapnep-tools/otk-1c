"""Negative controls for verified NTFS checkouts and in-flight writes."""
import json
import os
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import test_verified_checkout as fixtures
from otk_1c.gate import pipeline, report
from otk_1c.sources import checkout

if os.name == "nt":
    from otk_1c.sources import windows_stamp as nt


@unittest.skipUnless(os.name == "nt", "Windows only")
class TestNativeScan(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / "input"
        self.root.mkdir()
        if not nt.device(self.root):
            self.skipTest("local NTFS stat unavailable")
        self.first = self.root / "a.xml"
        self.first.write_bytes(b"123")
        (self.root / "Я").mkdir()
        (self.root / "Я" / "x.bsl").write_bytes(b"abc")
        self.source = SimpleNamespace(files={"a.xml": b"", "Я/x.bsl": b""}, executables=set())
        self.before = checkout._stamp(self.root, self.source, self.root, initial=True)
        self.assertTrue(self.before)

    def stamp(self):
        return checkout._stamp(self.root, self.source, self.root)

    def test_stable_then_same_size_and_restored_mtime(self):
        self.assertEqual(self.before, self.stamp())
        st = self.first.stat()
        self.first.write_bytes(b"321")
        os.utime(self.first, ns=(st.st_atime_ns, st.st_mtime_ns))
        self.assertEqual(st.st_mtime_ns, self.first.stat().st_mtime_ns)
        self.assertNotEqual(self.before, self.stamp())

    def test_same_tick_keeps_watch_until_clock_advances(self):
        with (patch.object(nt, "_file_time", side_effect=[10, 10, 11]),
              patch.object(nt, "_wait", return_value=258) as wait):
            self.assertEqual(self.stamp(), self.before)
        self.assertEqual([call.args[1] for call in wait.call_args_list], [1, 0])

    def test_same_tick_event_prevents_acceptance(self):
        with (patch.object(nt, "_file_time", return_value=10),
              patch.object(nt, "_wait", return_value=0)):
            self.assertIsNone(self.stamp())

    def test_clock_stalled_or_reversed_rejects_stamp(self):
        with (patch.object(nt, "_file_time", return_value=10),
              patch.object(nt.time, "monotonic", side_effect=[1.0, 1.3])):
            self.assertIsNone(self.stamp())
        with patch.object(nt, "_file_time", side_effect=[10, 9]):
            self.assertIsNone(self.stamp())

    def test_replacement_even_with_equal_bytes(self):
        other = self.root.parent / "other"
        other.write_bytes(self.first.read_bytes())
        st = self.first.stat()
        os.utime(other, ns=(st.st_atime_ns, st.st_mtime_ns))
        other.replace(self.first)
        self.assertNotEqual(self.before, self.stamp())

    def test_changed_behind_scan_cursor(self):
        query = nt._query
        calls = 0

        def mutate(*args):
            nonlocal calls
            calls += 1
            status = query(*args)
            if calls == 3:
                self.first.write_bytes(b"abc")
            return status

        with patch.object(nt, "_query", side_effect=mutate):
            self.assertIsNone(self.stamp())
        self.assertEqual(calls, 3)

    def test_added_after_enumeration(self):
        scan = nt._scan
        native = scan(self.root, self.source, nt.device(self.root))
        self.assertTrue(native)

        def add(*args):
            result = scan(*args)
            self.assertEqual(result, native)
            (self.root / "ignored.tmp").touch()
            return result

        with patch.object(nt, "_scan", side_effect=add):
            self.assertIsNone(self.stamp())

    def test_extra_empty_directory_name_case_and_missing(self):
        folder = self.root / "extra"
        folder.mkdir()
        self.assertIsNone(self.stamp())
        folder.rmdir()
        middle = self.root / "tmp"
        self.first.rename(middle)
        middle.rename(self.root / "A.xml")
        self.assertIsNone(self.stamp())
        self.first.unlink()
        self.assertIsNone(self.stamp())

    def test_hardlink_and_junction(self):
        link = self.root.parent / "link"
        os.link(self.first, link)
        self.assertIsNone(self.stamp())
        link.unlink()
        folder = self.root / "Я"
        outside = self.root.parent / "other"
        folder.rename(outside)
        subprocess.run(["cmd", "/d", "/c", "mklink", "/J", str(folder), str(outside)], capture_output=True, check=True)
        try:
            self.assertIsNone(self.stamp())
        finally:
            folder.rmdir()

    def test_unavailable_or_failed_query(self):
        with patch.object(nt, "_query", None):
            self.assertTrue(self.stamp())
        with patch.object(nt, "_query", return_value=-1):
            self.assertIsNone(self.stamp())
        with patch.object(nt, "_wait", return_value=-1):
            self.assertIsNone(self.stamp())
        with patch.object(nt, "_notify", return_value=nt.c.c_void_p(-1).value):
            self.assertIsNone(self.stamp())


class TestParallelScan(TestNativeScan):
    def setUp(self):
        self.enterContext(patch.object(nt, "_THRESHOLD", 0))
        super().setUp()

    def test_digest_order_and_missing_branch(self):
        for i in range(20):
            folder = self.root / str(i)
            folder.mkdir()
            (folder / "test").write_bytes(b"test")
            self.source.files[f"{i}/test"] = b""
        with patch.object(nt, "_WORKERS", 1):
            expected = checkout._stamp(self.root, self.source, self.root, initial=True)
        self.assertTrue(expected)
        self.assertEqual(self.stamp(), expected)
        self.source.files["missing/test"] = b""
        self.assertIsNone(self.stamp())

    def test_write_after_branch_completed_invalidates_full_scan(self):
        branch = nt._branch

        def change(*args):
            block = branch(*args)
            path = self.root / "Я" / "x.bsl"
            st = path.stat()
            path.write_bytes(b"xyz")
            os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
            return block

        with patch.object(nt, "_branch", side_effect=change):
            self.assertIsNone(self.stamp())

    def test_worker_inherits_cancellation_and_does_not_hide_failure(self):
        owner = threading.get_ident()

        def cancel():
            if threading.get_ident() != owner:
                raise InterruptedError("worker cancelled")

        token = nt.cancellation.active.set(cancel)
        try:
            with self.assertRaisesRegex(InterruptedError, "worker cancelled"):
                self.stamp()
        finally:
            nt.cancellation.active.reset(token)
        self.assertEqual(self.stamp(), self.before)

    def test_branch_failed_query_rejects_checkout(self):
        query = nt._query
        owner = threading.get_ident()

        def fail(*args):
            return query(*args) if threading.get_ident() == owner else -1

        with patch.object(nt, "_query", side_effect=fail):
            self.assertIsNone(self.stamp())


class TestMutationGate(unittest.TestCase):
    setUp = fixtures.TestCheckout.setUp
    gate = fixtures.TestCheckout.gate

    def test_same_size_restored_mtime_invalidates_warm_gate(self):
        opts = pipeline.GateOptions(base="HEAD", staged=True, exclusive_checkout=True)
        path, _ = self.gate(opts)
        self.assertEqual(path, self.repo)
        module = self.src / self.module

        def edit():
            st = module.stat()
            data = module.read_bytes()
            module.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
            os.utime(module, ns=(st.st_atime_ns, st.st_mtime_ns))

        with patch.object(checkout, "_raw_matches", side_effect=AssertionError("expected warm checkout")):
            path, result = self.gate(opts, edit)
        self.assertEqual(path, self.repo)
        self.assertEqual(result["code"], 2)
        self.assertEqual(result["infra"][-1]["reasonCode"], "input-changed")
        self.assertFalse(json.loads((self.run_dir / "input-check.json").read_bytes())["valid"])
        self.assertEqual(report.from_files(self.run_dir)["code"], 2)
        self.assertNotEqual(self.gate(opts)[0], self.repo)
