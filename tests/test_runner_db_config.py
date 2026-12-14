"""Шаг run без загрузки ОТК (--vendor, рабочая база): основная конфигурация, не применённая к БД, и
подтверждение редакции проекта в рабочей базе."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from _fs import rmtree_force
from otk_1c import checks
from otk_1c.errors import InfraError
from otk_1c.gate import report, runner
from otk_1c.probes.platform import ConfigOps
from otk_1c.probes.revision import RevisionState

BIN = "C:/Program Files/1cv8/8.5.1.1529/bin"
RUNTIME = ("probes-server", "probes-client", "queries", "scenarios", "smoke")
MODULE = "CommonModules/М/Ext/Module.bsl"


class Platform(ConfigOps):
    bin = Path(BIN)
    user = password = ""

    def __init__(self, rc=0, files=None):
        self.calls, self.files, self.rc = [], files or {}, rc

    def unlock(self):
        self.calls.append("unlock")

    def designer(self, *args, timeout=3600, label=""):
        self.calls.append(args[0])
        if args[0] == "/DumpConfigToFiles":
            if self.rc:
                return self.rc, 12.34, "сбой"
            target = Path(args[1])
            for rel, data in self.files.items():
                path = target / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))
            return 0, 12.34, ""
        return self.rc, 12.34, "сбой" if self.rc else ""


class Ctx:
    def __init__(self, platform, tmp=None):
        tmp = tmp or Path(".")
        self.platform, self.env, self.timings = platform, {}, {}
        self.gate = checks.Gate({"checks": {}})
        self.notes, self.log = [], lambda *args: None
        self.repo, self.config_root, self.source_root, self.run_dir = tmp, tmp, tmp, tmp / "run"
        self.plan = {"base": "a", "head": "b", "source": ".", "sourceFormat": "designer-xml",
                     "headDir": str(tmp), "modules": [{"path": MODULE, "status": "M", "reason": "changed"}],
                     "queries": [], "scenarios": [], "smoke": [], "removedModules": [], "metadata": [],
                     "contextsAvailable": ["Server"], "requiredContexts": []}


class DbConfigTest(unittest.TestCase):
    def apply(self, changed, session=None, rc=0, matches="present", state=None):
        ctx = Ctx(Platform(rc))
        state = state or RevisionState(matches, compared=[MODULE] if matches == "present" else [],
                                       mismatched=[MODULE] if matches == "mismatch" else [],
                                       unchecked=[{"path": MODULE, "reason": "метаданные не сравниваются"}]
                                       if matches == "unknown" else [])
        with mock.patch("otk_1c.gate.runner.db_config_changed", lambda platform, progid: changed), \
                mock.patch("otk_1c.gate.runner.revision.revision_state", lambda *args: state):
            note = runner._apply_db_config(ctx, session, RUNTIME)
        return ctx, note

    def test_applied(self):
        ctx, note = self.apply(False)
        self.assertIsNone(note)
        self.assertEqual(ctx.platform.calls, ["unlock"])

    def test_copy_updated(self):
        ctx, note = self.apply(True)
        self.assertEqual(ctx.platform.calls, ["unlock", "/UpdateDBCfg"])
        self.assertIn("(12.3 c)", note)
        self.assertIn("не была применена", note)
        self.assertEqual(ctx.timings["update"], 12.34)

    def test_copy_unknown_updated(self):
        """COM не ответил — копию всё равно обновить: пробы по прежнему коду хуже лишних секунд."""
        ctx, note = self.apply(None)
        self.assertEqual(ctx.platform.calls[-1], "/UpdateDBCfg")
        self.assertIn("проверить применение не удалось", note)

    def test_copy_update_failed(self):
        with self.assertRaises(InfraError):
            self.apply(True, rc=1)

    def test_session_matrix(self):
        """RUNTIME-пробы идут только при applied is False и matches == present."""
        for applied in (True, False, None):
            for matches in ("present", "mismatch", "unknown"):
                with self.subTest(applied=applied, matches=matches):
                    ctx, note = self.apply(applied, session=object(), matches=matches)
                    self.assertNotIn("/UpdateDBCfg", ctx.platform.calls)
                    self.assertTrue(ctx.gate.enabled("extcheck"))
                    if applied is False and matches == "present":
                        self.assertIsNone(note)
                        self.assertEqual(ctx.gate.not_checked, [])
                        self.assertTrue(all(ctx.gate.enabled(n) for n in RUNTIME))
                        continue
                    self.assertIsNotNone(note)
                    self.assertEqual({n["check"] for n in ctx.gate.not_checked}, set(RUNTIME))
                    self.assertFalse(any(ctx.gate.enabled(n) for n in RUNTIME))
                    reasons = [n["reason"] for n in ctx.gate.not_checked]
                    if matches == "mismatch":
                        self.assertTrue(all("база не содержит редакцию проекта" in r for r in reasons))
                        self.assertTrue(all("сравнены только изменённые файлы плана" in r for r in reasons))
                    elif matches == "unknown":
                        self.assertTrue(all("редакция проекта не подтверждена" in r for r in reasons))
                        self.assertTrue(all("сравниваются только изменённые файлы плана" in r for r in reasons))
                    if matches != "present":
                        self.assertEqual({n.get("reasonCode") for n in ctx.gate.not_checked}, {"revision-missing"})
                    elif applied is True:
                        self.assertTrue(all("КонфигурацияИзменена" in r for r in reasons))
                        self.assertIn("не обновлена", note)
                        self.assertEqual({n.get("reasonCode") for n in ctx.gate.not_checked}, {"base-not-applied"})
                    else:
                        self.assertTrue(all("применение конфигурации к БД не проверить (COM)" in r for r in reasons))
                        self.assertIn("COM", note)
                        self.assertEqual({n.get("reasonCode") for n in ctx.gate.not_checked}, {"base-check-failed"})

    def test_session_dump_before_com_check(self):
        events = []
        ctx = Ctx(Platform())

        def fake_revision(*args):
            events.append("revision")
            return RevisionState("present", compared=[MODULE])

        def fake_changed(platform, progid):
            events.append("com")
            return False

        with mock.patch("otk_1c.gate.runner.revision.revision_state", fake_revision), \
                mock.patch("otk_1c.gate.runner.db_config_changed", fake_changed):
            note = runner._apply_db_config(ctx, session=object(), runtime=RUNTIME)
        self.assertIsNone(note)
        self.assertEqual(events, ["revision", "com"])

    def test_session_bad_revision_skips_db_config_changed(self):
        """Расхождение/неподтверждённая редакция: КонфигурацияИзменена() через COM не вызывается — её Connect
        мог бы исполнить стартовый код базы до блока; блок — revision-missing."""
        for matches in ("mismatch", "unknown"):
            for applied in (False, True, None):
                with self.subTest(matches=matches, applied=applied):
                    ctx = Ctx(Platform())
                    state = RevisionState(
                        matches, compared=[],
                        mismatched=[MODULE] if matches == "mismatch" else [],
                        unchecked=[{"path": MODULE, "reason": "метаданные"}]
                        if matches == "unknown" else [])
                    calls = []

                    def fake_changed(platform, progid, _calls=calls, _applied=applied):
                        _calls.append(progid)
                        return _applied

                    with mock.patch("otk_1c.gate.runner.db_config_changed", fake_changed), \
                            mock.patch("otk_1c.gate.runner.revision.revision_state",
                                       lambda *args, _state=state: _state):
                        note = runner._apply_db_config(ctx, object())
                    self.assertEqual(calls, [])
                    self.assertIsNotNone(note)
                    self.assertEqual({n.get("reasonCode") for n in ctx.gate.not_checked}, {"revision-missing"})
                    self.assertFalse(any(ctx.gate.enabled(n) for n in runner.RUNTIME))

    def test_vendor_skips_revision_check(self):
        """--vendor: head — выгрузка самой ИБ, статус A — отличие от поставщика; сверка редакции не выполняется."""
        ctx = Ctx(Platform())
        ctx.plan["vendor"] = {"changed": 1}
        ctx.plan["modules"] = [{"path": MODULE, "status": "A", "reason": "changed"}]
        ctx.plan["metadata"] = [{"path": "Catalogs/Новый.xml", "status": "A"}]
        with mock.patch("otk_1c.gate.runner.db_config_changed", lambda platform, progid: False), \
                mock.patch("otk_1c.gate.runner.revision.revision_state",
                           side_effect=AssertionError("revision_state не должен вызываться для --vendor")):
            note = runner._apply_db_config(ctx, session=object(), runtime=RUNTIME)
        self.assertIsNone(note)
        self.assertEqual(ctx.gate.not_checked, [])
        self.assertTrue(all(ctx.gate.enabled(n) for n in RUNTIME))
        self.assertEqual(ctx.platform.calls, ["unlock"])

    def test_report_base_block_is_code_2_and_applied_is_0(self):
        """Статика чистая: блок проб рабочей базы даёт код 2 и вердикт про пробы; present + applied — код 0."""
        static = {"checked": [MODULE], "findings": []}
        for applied, matches, marker in ((False, "mismatch", "не содержит"),
                                         (False, "unknown", "не подтверждена"),
                                         (True, "present", "КонфигурацияИзменена"),
                                         (None, "present", "COM")):
            with self.subTest(applied=applied, matches=matches):
                ctx, note = self.apply(applied, session=object(), matches=matches)
                run = {"results": [], "notes": [note], **ctx.gate.take()}
                summary = report.build(ctx.plan, static, run, {})
                self.assertEqual(summary["code"], 2)
                self.assertIn("пробы исполнения не выполнялись", summary["verdict"])
                self.assertIn("баз", summary["verdict"])
                self.assertTrue(any(marker in item["reason"] for item in summary["notChecked"]))
        ctx, _ = self.apply(False, session=object(), matches="present")
        run = {"results": [], "notes": [], **ctx.gate.take()}
        summary = report.build(ctx.plan, static, run, {})
        self.assertEqual((summary["code"], summary["verdict"]), (0, "можно отправлять"))

    def test_static_error_beats_base_block(self):
        """Ошибка статики важнее блока проб: итог 1, находка видна; блок не затирает её кодом 2."""
        ctx, note = self.apply(False, session=object(), matches="mismatch")
        static = {"checked": [MODULE], "findings": [
            {"check": "metadata-ref", "severity": "error", "module": MODULE, "line": 1, "message": "Ошибка"}]}
        run = {"results": [], "notes": [note], **ctx.gate.take()}
        summary = report.build(ctx.plan, static, run, {})
        self.assertEqual((summary["code"], summary["verdict"]), (1, "есть ошибки — не отправлять"))
        self.assertTrue(any(f["severity"] == "error" for f in summary["findings"]))

    def test_revision_infra_error_is_not_revision_missing(self):
        """Сбой выгрузки (база занята, тайм-аут) — наружу, а не «не проверено» с revision-missing."""
        ctx = Ctx(Platform())
        with mock.patch("otk_1c.gate.runner.db_config_changed", lambda platform, progid: False), \
                mock.patch("otk_1c.gate.runner.revision.revision_state",
                           side_effect=InfraError("база занята", code="ib-busy")):
            with self.assertRaises(InfraError) as raised:
                runner._apply_db_config(ctx, session=object(), runtime=RUNTIME)
        self.assertEqual(raised.exception.code, "ib-busy")
        self.assertEqual(ctx.gate.not_checked, [])

    def test_revision_dump_time_noted(self):
        ctx = Ctx(Platform())
        with mock.patch("otk_1c.gate.runner.db_config_changed", lambda platform, progid: False), \
                mock.patch("otk_1c.gate.runner.revision.revision_state",
                           lambda *args: RevisionState("present", compared=[MODULE], seconds=2.5)):
            note = runner._apply_db_config(ctx, session=object(), runtime=RUNTIME)
        self.assertIsNone(note)
        self.assertEqual(ctx.timings["revisionDump"], 2.5)
        self.assertIn("2.5 c", ctx.notes[-1])

    def test_on_mode_block_is_code_2_with_reason(self):
        """checks.probes-server = "on": блок по состоянию базы — отдельный исход (не infra), код 2 с reasonCode."""
        ctx = Ctx(Platform())
        ctx.gate = checks.Gate({"checks": {"probes-server": "on"}})
        with mock.patch("otk_1c.gate.runner.db_config_changed", lambda platform, progid: False), \
                mock.patch("otk_1c.gate.runner.revision.revision_state",
                           lambda *args: RevisionState("mismatch", mismatched=[MODULE])):
            runner._apply_db_config(ctx, session=object(), runtime=["probes-server"])
        run = {"results": [], "notes": [], **ctx.gate.take()}
        summary = report.build(ctx.plan, {"checked": [MODULE], "findings": []}, run, {})
        self.assertEqual(summary["code"], 2)
        self.assertIn("пробы исполнения не выполнялись", summary["verdict"])
        self.assertEqual(summary["infra"], [])
        self.assertEqual([i["reasonCode"] for i in summary["notChecked"]], ["revision-missing"])

    def test_on_mode_static_error_beats_base_block(self):
        """В on ошибка статики тоже важнее блока базы: код 1, находка и reasonCode блока видны."""
        ctx = Ctx(Platform())
        ctx.gate = checks.Gate({"checks": {"probes-server": "on"}})
        with mock.patch("otk_1c.gate.runner.db_config_changed", lambda platform, progid: False), \
                mock.patch("otk_1c.gate.runner.revision.revision_state",
                           lambda *args: RevisionState("mismatch", mismatched=[MODULE])):
            runner._apply_db_config(ctx, session=object(), runtime=["probes-server"])
        static = {"checked": [MODULE], "findings": [
            {"check": "metadata-ref", "severity": "error", "module": MODULE, "line": 1, "message": "Ошибка"}]}
        run = {"results": [], "notes": [], **ctx.gate.take()}
        summary = report.build(ctx.plan, static, run, {})
        self.assertEqual((summary["code"], summary["verdict"]), (1, "есть ошибки — не отправлять"))
        self.assertEqual(summary["infra"], [])
        self.assertTrue(any(f["severity"] == "error" for f in summary["findings"]))
        self.assertEqual([i["reasonCode"] for i in summary["notChecked"]], ["revision-missing"])

    def test_revision_uses_source_root_not_config_root(self):
        """Сверка получает source_root (tree_root/source), а не config_root/parent."""
        ctx = Ctx(Platform())
        tmp = Path("C:/tmp")
        ctx.repo, ctx.config_root, ctx.source_root = tmp / "old", tmp / "old", tmp / "new"
        seen = []
        with mock.patch("otk_1c.gate.runner.db_config_changed", lambda platform, progid: False), \
                mock.patch("otk_1c.gate.runner.revision.revision_state",
                           lambda platform, root, *args: seen.append(root) or RevisionState("present")):
            runner._apply_db_config(ctx, session=object(), runtime=RUNTIME)
        self.assertEqual(seen, [ctx.source_root])

    def test_blocks_only_planned_checks(self):
        """Блокируются только намеченные проверки исполнения, остальные RUNTIME остаются доступны."""
        ctx = Ctx(Platform())
        with mock.patch("otk_1c.gate.runner.db_config_changed", lambda platform, progid: False), \
                mock.patch("otk_1c.gate.runner.revision.revision_state",
                           lambda *args: RevisionState("mismatch", mismatched=[MODULE])):
            runner._apply_db_config(ctx, session=object(), runtime=["probes-server"])
        self.assertEqual({n["check"] for n in ctx.gate.not_checked}, {"probes-server"})
        self.assertFalse(ctx.gate.enabled("probes-server"))
        self.assertTrue(all(ctx.gate.enabled(n) for n in ("probes-client", "queries", "scenarios", "smoke")))

    def test_infra_error_beats_static_error(self):
        """Самостоятельный сбой инфраструктуры (restore-failed) важнее ошибки статики: код 2."""
        ctx = Ctx(Platform())
        static = {"checked": [MODULE], "findings": [
            {"check": "metadata-ref", "severity": "error", "module": MODULE, "line": 1, "message": "Ошибка"}]}
        run = {"results": [], "notes": [], "notChecked": [],
               "infra": [{"message": "РАБОЧАЯ БАЗА НЕ ВОССТАНОВЛЕНА ПОЛНОСТЬЮ", "reasonCode": "restore-failed"}]}
        summary = report.build(ctx.plan, static, run, {})
        self.assertEqual((summary["code"], summary["verdict"]), (2, "сбой инфраструктуры"))
        self.assertEqual([i["reasonCode"] for i in summary["infra"]], ["restore-failed"])

    def test_session_unknown_applied_blocks(self):
        """Сбой проверки применения (COM None) теперь тоже блокирует пробы исполнения."""
        ctx, note = self.apply(None, session=object(), matches="present")
        self.assertIn("COM", note)
        self.assertFalse(any(ctx.gate.enabled(n) for n in RUNTIME))
        self.assertTrue(ctx.gate.enabled("extcheck"))

    def test_working_base_run_only_dumps(self):
        """За прогон рабочая база только выгружается: ни загрузки, ни UpdateDBCfg, ни операций с расширениями."""
        tmp = Path(tempfile.mkdtemp(prefix="otk-ub-"))
        self.addCleanup(rmtree_force, tmp)
        source = tmp / "tree"
        (source / MODULE).parent.mkdir(parents=True)
        (source / MODULE).write_text("новый код\n", encoding="utf-8")
        platform = Platform(files={MODULE: "старый код\n"})
        plan = Ctx(platform, tmp).plan
        plan.update({"headDir": str(source), "baseSha": None, "headSha": None,
                     "modules": [{"path": MODULE, "status": "M", "reason": "changed", "kind": "CommonModule",
                                  "owner": "ОбщийМодуль.М", "contexts": ["Server"], "changedMethods": [],
                                  "removedMethods": [], "probe": {"strategy": "missing-method"},
                                  "uncovered": []}],
                     "queries": [], "scenarios": [], "forms": [], "smoke": [],
                     "contextsAvailable": ["Server", "ThinClient", "ExternalConnection"], "requiredContexts": []})
        cfg = {"environment": {"connection": "/Fбаза", "comConnector": "V85.COMConnector"},
               "project": {}, "checks": {name: "off" for name in checks.BY_NAME}}
        cfg["checks"]["probes-server"] = "auto"
        gate = checks.Gate(cfg)

        class Session:
            def __init__(self, platform):
                self.platform, self.dir, self.unrestored = platform, tmp / "userbase", []
                self.guarded, self.keep_tools = [], False

            def load_project_extension(self, *args):
                raise AssertionError("расширение проекта не должно загружаться")

            def install_tools(self, *args):
                raise AssertionError("инструменты не должны устанавливаться")

            def restore(self):
                return "рабочая база восстановлена"

        # Для этой проверки важна выполнимая цель независимо от установки COM на машине; при расхождении
        # редакции КонфигурацияИзменена() не вызывается вовсе.
        with mock.patch("otk_1c.probes.executors.com.available", return_value=(True, "")), (
            mock.patch("otk_1c.gate.runner.db_config_changed", side_effect=AssertionError("нет совпадения"))
        ):
            runner._run(tmp, plan, cfg, tmp / "run", source, log=lambda *a: None, session=Session(platform),
                        gate=gate)
        designer_calls = [call for call in platform.calls if call != "unlock"]
        self.assertEqual(designer_calls, ["/DumpConfigToFiles"])
        self.assertEqual(platform.calls.count("unlock"), 2)
        blocked = {n["check"]: n for n in gate.not_checked}
        self.assertIn("probes-server", blocked)
        self.assertIn("база не содержит редакцию проекта", blocked["probes-server"]["reason"])
        self.assertEqual(blocked["probes-server"]["reasonCode"], "revision-missing")


if __name__ == "__main__":
    unittest.main()
