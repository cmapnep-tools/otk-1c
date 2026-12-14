"""Сверка редакции проекта с рабочей базой (probes/revision): present/mismatch/unknown и детали."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from _fs import rmtree_force
from otk_1c.errors import InfraError
from otk_1c.probes import revision
from otk_1c.probes.platform import ConfigOps
from otk_1c.sources.gitdiff import FileChange

BOM = b"\xef\xbb\xbf"
MODULE = "CommonModules/М/Ext/Module.bsl"
FORM_XML = "Catalogs/Товары/Forms/ФормаЭлемента/Ext/Form.xml"
DB_FROM_EDT = "Catalogs/Товары/Forms/ФормаЭлемента/Ext/Form/Module.bsl"
EDT_MODULE = "Catalogs/Товары/Forms/ФормаЭлемента/Module.bsl"


def put(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))


class FakePlatform(ConfigOps):
    """Только частичная выгрузка /DumpConfigToFiles: пишет заданные файлы выгрузки."""
    bin = Path("C:/Program Files/1cv8/8.5.1.1529/bin")
    user = password = ""

    def __init__(self, files=None, rc=0, empty=False, error=None):
        self.files, self.rc, self.empty, self.error = files or {}, rc, empty, error
        self.calls, self.lists = [], []

    def unlock(self):
        self.calls.append("unlock")

    def designer(self, *args, timeout=3600, label=""):
        self.calls.append(args[0])
        if args[0] != "/DumpConfigToFiles":
            raise AssertionError(f"неожиданная операция с базой: {args[0]}")
        if self.error is not None:
            raise self.error
        if self.rc:
            return self.rc, 1.0, "сбой выгрузки"
        if "-listFile" in args:
            names = Path(args[args.index("-listFile") + 1])
            self.lists.append([line for line in names.read_text(encoding="utf-8").splitlines() if line])
        if not self.empty:
            target = Path(args[1])
            for rel, data in self.files.items():
                put(target / rel, data)
        return 0, 0.5, ""


def make_plan(modules=(), metadata=(), removed=(), source_format="designer-xml", head_dir=True):
    plan = {"source": ".", "sourceFormat": source_format, "baseSha": None, "headSha": None,
            "modules": [{"path": path, "status": status, "reason": "changed"} for path, status in modules],
            "metadata": [{"path": path, "status": status} for path, status in metadata],
            "removedModules": [{"path": path} for path in removed]}
    if not head_dir:
        plan.pop("sourceFormat", None)
        plan["sourceFormat"] = source_format
        plan["source"] = "src/cf"
        plan["baseSha"], plan["headSha"] = "a", "b"
    else:
        plan["headDir"] = "yes"
    return plan


class RevisionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="otk-revision-"))
        self.addCleanup(rmtree_force, self.tmp)
        self.src, self.run_dir = self.tmp / "src", self.tmp / "run"
        self.src.mkdir()

    def check(self, plan, files=None, **kwargs):
        platform = FakePlatform(files, **kwargs)
        state = revision.revision_state(platform, self.src, plan, self.tmp, self.run_dir)
        return state, platform

    def test_present_normalizes_bom_and_crlf(self):
        put(self.src / MODULE, "Процедура П()\nКонецПроцедуры\n")
        state, platform = self.check(make_plan([(MODULE, "M")]),
                                     {MODULE: BOM + "Процедура П()\r\nКонецПроцедуры\r\n".encode()})
        self.assertEqual(state.status, "present")
        self.assertEqual(state.compared, [MODULE])
        self.assertEqual((state.mismatched, state.unchecked), ([], []))
        self.assertEqual(state.seconds, 0.5)
        self.assertEqual(platform.calls, ["/DumpConfigToFiles"])
        self.assertEqual(platform.lists, [["CommonModule.М"]])

    def test_mismatch(self):
        put(self.src / MODULE, "новый код\n")
        state, _ = self.check(make_plan([(MODULE, "M")]), {MODULE: "старый код\n"})
        self.assertEqual(state.status, "mismatch")
        self.assertEqual(state.compared, [MODULE])
        self.assertEqual(state.mismatched, [MODULE])
        self.assertIn("отличается от базы", state.describe())

    def test_empty_dump_is_unknown(self):
        put(self.src / MODULE, "код\n")
        state, platform = self.check(make_plan([(MODULE, "M")]), {MODULE: "код\n"}, empty=True)
        self.assertEqual(state.status, "unknown")
        self.assertIn("пуста", state.detail)
        self.assertEqual(platform.calls, ["/DumpConfigToFiles"])

    def test_dump_infra_error_propagates(self):
        """Сбой выгрузки — инфраструктура с настоящей причиной, а не revision-missing."""
        put(self.src / MODULE, "код\n")
        for kwargs in ({"rc": 1}, {"error": InfraError("Конфигуратор не завершился", code="timeout")}):
            with self.subTest(**kwargs):
                with self.assertRaises(InfraError):
                    self.check(make_plan([(MODULE, "M")]), {MODULE: "код\n"}, **kwargs)

    def test_missing_dump_file_is_unknown(self):
        put(self.src / MODULE, "код\n")
        state, _ = self.check(make_plan([(MODULE, "M")]), {"Другой/файл.txt": "x"})
        self.assertEqual(state.status, "unknown")
        self.assertIn("нет в выгрузке базы", state.describe())

    def test_dump_read_error_is_unknown(self):
        put(self.src / MODULE, "код\n")
        real = Path.read_bytes

        def flaky(path):
            if "dump" in path.parts and path.name == "Module.bsl":
                raise OSError("Диск недоступен")
            return real(path)

        with mock.patch.object(Path, "read_bytes", flaky):
            state, _ = self.check(make_plan([(MODULE, "M")]), {MODULE: "код\n"})
        self.assertEqual(state.status, "unknown")
        self.assertEqual(state.mismatched, [])
        self.assertIn("файл выгрузки базы не прочитан", state.describe())

    def test_service_file_ignored_with_module(self):
        put(self.src / MODULE, "код\n")
        plan = make_plan([(MODULE, "M")], metadata=[("ConfigDumpInfo.xml", "M")])
        state, platform = self.check(plan, {MODULE: "код\n"})
        self.assertEqual(state.status, "present")
        self.assertEqual(state.compared, [MODULE])
        self.assertEqual(state.unchecked, [])
        self.assertEqual(platform.calls, ["/DumpConfigToFiles"])

    def test_only_service_file_is_present(self):
        state, platform = self.check(make_plan(metadata=[("ConfigDumpInfo.xml", "M")]))
        self.assertEqual(state.status, "present")
        self.assertIn("служебные", state.detail)
        self.assertEqual(platform.calls, [])

    def test_full_tree_new_files_is_unknown(self):
        """Полный прогон --all/--dir без базы: все файлы новые — сверка неизвестна (ограничение)."""
        put(self.src / MODULE, "код\n")
        plan = make_plan([(MODULE, "A")], metadata=[("ConfigDumpInfo.xml", "A")])
        state, platform = self.check(plan, {MODULE: "код\n"})
        self.assertEqual(state.status, "unknown")
        self.assertTrue(state.unchecked)
        self.assertEqual(platform.calls, [])

    def test_designer_form_xml_compared(self):
        put(self.src / FORM_XML, "<Form/>\n")
        plan = make_plan(metadata=[(FORM_XML, "M")])
        state, platform = self.check(plan, {FORM_XML: "<Form/>\r\n".encode()})
        self.assertEqual(state.status, "present")
        self.assertEqual(platform.lists, [["Catalog.Товары.Form.ФормаЭлемента"]])
        state, _ = self.check(plan, {FORM_XML: "<Form>другая</Form>"})
        self.assertEqual(state.status, "mismatch")

    def test_edt_module_compared_with_db_designer_path(self):
        put(self.src / EDT_MODULE, "Процедура П()\nКонецПроцедуры\n")
        plan = make_plan([(EDT_MODULE, "M")], source_format="edt")
        state, platform = self.check(plan, {DB_FROM_EDT: BOM + "Процедура П()\r\nКонецПроцедуры\r\n".encode()})
        self.assertEqual(state.status, "present")
        self.assertEqual(state.compared, [EDT_MODULE])
        self.assertEqual(platform.lists, [["Catalog.Товары.Form.ФормаЭлемента"]])

    def test_edt_form_form_is_unknown(self):
        form = "Catalogs/Товары/Forms/ФормаЭлемента/Form.form"
        put(self.src / form, "<form/>")
        state, platform = self.check(make_plan(metadata=[(form, "M")], source_format="edt"))
        self.assertEqual(state.status, "unknown")
        self.assertIn("Form.form", state.unchecked[0]["reason"])
        self.assertEqual(platform.calls, [])

    def test_deleted_object_is_unknown(self):
        state, platform = self.check(make_plan(removed=[MODULE]))
        self.assertEqual(state.status, "unknown")
        self.assertIn("удалённый", state.unchecked[0]["reason"])
        self.assertEqual(platform.calls, [])

    def test_new_and_renamed_are_unknown(self):
        for status in ("A", "R"):
            with self.subTest(status):
                state, platform = self.check(make_plan(metadata=[(FORM_XML, status)]))
                self.assertEqual(state.status, "unknown")
                self.assertTrue(state.unchecked)
                self.assertEqual(platform.calls, [])

    def test_metadata_unknown_even_with_matching_module(self):
        put(self.src / MODULE, "код\n")
        plan = make_plan([(MODULE, "M")], metadata=[("Catalogs/Товары.xml", "M")])
        state, _ = self.check(plan, {MODULE: "код\n"})
        self.assertEqual(state.status, "unknown")
        self.assertEqual(state.compared, [MODULE])
        self.assertIn("метаданные не сравниваются", state.unchecked[0]["reason"])

    def test_git_plan_uses_gitdiff(self):
        change = FileChange("M", "src/cf/" + MODULE)
        put(self.src / MODULE, "код\n")
        with mock.patch("otk_1c.probes.revision.gitdiff.changes", return_value=[change]) as changes:
            state, _ = self.check(make_plan([(MODULE, "M")], head_dir=False), {MODULE: "код\n"})
        self.assertEqual(state.status, "present")
        changes.assert_called_once()
        self.assertEqual(changes.call_args.args[1:], ("a", "b", "src/cf/"))


if __name__ == "__main__":
    unittest.main()
