"""Full replacement may share cleanup, never compiler evidence."""
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from otk_1c.probes.executors import extended_check as ext
from test_extcheck_forms import DUMP, OBJ, OBJ_OBJ, OBJ_PATH, FakePlatform, canary

COMMON = "CommonModules/Первый/Ext/Module.bsl"
MODE = "Толстый клиент (обычное приложение)"


class Designer(FakePlatform):
    ib = "private"
    fault = None

    def designer(self, *args, label="", timeout=0):
        self.calls.append((args[0], label))
        if args[0] == "/LoadConfigFromFiles":
            if self.fault == "load" and label.endswith("after-1"):
                return 1, 0, "cannot import"
            text = next(Path(args[1]).rglob("*.bsl")).read_text("utf-8-sig")
            self.marker = re.search(ext.CANARY + r"(?:_[a-f0-9]{32})?", text).group(0)
            self.markers.append(self.marker)
        if args[0] == "/CheckModules":
            obj = "ОбщийМодуль.Первый.Модуль" if label.endswith("-0") else OBJ_OBJ
            marker = self.marker
            if label.endswith("before-1"):
                if self.fault == "stale":
                    marker = self.markers[-2]
                elif self.fault == "missing":
                    return 0, 0, ""
            output = canary(obj, MODE).replace(ext.CANARY, marker)
            if self.fault == "defect" and label.endswith("after-1"):
                output += canary(obj, MODE).replace(ext.CANARY, "ОшибкаВОбъекте")
            return 101, 0, output
        if args[0] == "/DeleteCfg" and self.fault == "cleanup":
            return 1, 0, "not deleted"
        return 0, 0, ""


class ReuseTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for rel, text in DUMP.items():
            f = self.root / rel
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(text, encoding="utf8")
        self.platform = Designer()
        self.platform.markers = []
        self.covered = {}

    def execute(self, reuse=True):
        entries = [dict(path=p, status="M", contexts=["OrdinaryClient"], owner=o, kind=k) for p, o, k in (
            (COMMON, "ОбщийМодуль.Первый", "Module"), (OBJ_PATH, "Справочник.Товары", "ObjectModule"))]

        def read(e):
            return "Процедура П()\nКонецПроцедуры" if e["path"] == COMMON else OBJ

        return ext.run(self.platform, self.root / "run", self.root, entries, read, read,
                       lambda _: '<CommonModule uuid="cm"><Global>true</Global></CommonModule>',
                       ordinary=True, covered=self.covered, reuse_extension=reuse)

    def test_isolated_loads_and_single_delete(self):
        self.assertFalse(self.execute()[0])
        self.assertEqual(len(set(self.platform.markers)), 4)
        self.assertEqual([x for x, _ in self.platform.calls], ["/LoadConfigFromFiles", "/CheckModules"] * 4
                         + ["/DeleteCfg"])
        for rel in (COMMON, OBJ_PATH):
            self.assertIn("OrdinaryClient", self.covered[rel])

    def test_legacy_is_default(self):
        self.execute(False)
        self.assertEqual(len(self.platform.calls), 10)

    def test_foreign_canary_aborts(self):
        self.platform.fault = "stale"
        with self.assertRaisesRegex(ext.Failed, "другой загрузки"):
            self.execute()
        self.assertEqual(self.platform.calls[-1][0], "/DeleteCfg")

    def test_missing_before_cannot_cover(self):
        self.platform.fault = "missing"
        self.execute()
        self.assertNotIn("OrdinaryClient", self.covered.get(OBJ_PATH, ()))

    def test_new_defect_in_second_group(self):
        self.platform.fault = "defect"
        findings, _ = self.execute()
        self.assertTrue(any("ОшибкаВОбъекте" in f["message"] for f in findings))

    def test_load_failure_still_deletes(self):
        self.platform.fault = "load"
        with self.assertRaisesRegex(ext.Failed, "cannot import"):
            self.execute()
        self.assertEqual(self.platform.calls[-1][0], "/DeleteCfg")

    def test_failed_cleanup_fails_run(self):
        self.platform.fault = "cleanup"
        with self.assertRaisesRegex(ext.Failed, "not deleted"):
            self.execute()

    def test_exception_preparing_next_group_cleans_up(self):
        with patch.object(ext, "objects_for", side_effect=[[], RuntimeError("interrupted")]):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                self.execute()
        self.assertEqual([x for x, _ in self.platform.calls].count("/DeleteCfg"), 1)
