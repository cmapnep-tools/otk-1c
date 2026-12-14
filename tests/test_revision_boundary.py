"""Границы сверки редакции рабочей базы: источник только tree_root/source (не parent), нет целей исполнения —
нет сверки, приоритет ошибки статики и сбоя инфраструктуры в auto и on."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from otk_1c import checks, config
from otk_1c.gate import pipeline, runner
from otk_1c.probes.executors import com, result, yaxunit
from test_collect import BASE_MODULE, CONFIG, FLAGS, write
from test_contracts import fill
from test_runner_db_config import MODULE, Platform

FORM_OLD = "&НаКлиенте\nПроцедура К()\n\tА = 1;\nКонецПроцедуры\n"
FORM_NEW = "&НаКлиенте\nПроцедура К()\n\tА = 2;\nКонецПроцедуры\n"
FORM_XML = ("<MetaDataObject><CommonForm><Properties><FormType>Managed</FormType></Properties>"
            "</CommonForm></MetaDataObject>")
FORM_DESC = "<Form/>"
PARENT_CONFIG = ('<MetaDataObject><Configuration><Properties><ScriptVariant>Russian</ScriptVariant></Properties>'
                 '<ChildObjects><Catalog>НетТакогоСправочника</Catalog></ChildObjects></Configuration></MetaDataObject>')
PARENT_CATALOG = ('<MetaDataObject><Catalog><Properties><Name>НетТакогоСправочника</Name></Properties></Catalog>'
                  '</MetaDataObject>')
PARENT_NEWER_CONFIG = ('<MetaDataObject version="2.23"><Configuration><Properties>'
                       '<ScriptVariant>Russian</ScriptVariant></Properties></Configuration></MetaDataObject>')
EC_FLAGS = ('<CommonModule><Properties><Global>false</Global><ClientManagedApplication>false</ClientManagedApplication>'
            '<Server>false</Server><ExternalConnection>true</ExternalConnection>'
            '<ClientOrdinaryApplication>false</ClientOrdinaryApplication><ServerCall>false</ServerCall>'
            '<Privileged>false</Privileged></Properties></CommonModule>')
GLOBAL_FLAGS = FLAGS.replace("<Global>false</Global>", "<Global>true</Global>")
EC_BRANCH_OLD = ("#Если НЕ ВнешнееСоединение Тогда\n"
                 "Процедура П() Экспорт\n\tА = 1;\nКонецПроцедуры\n#КонецЕсли\n")
EC_BRANCH_NEW = EC_BRANCH_OLD.replace("А = 1;", "А = 2;")


def module(path, kind, strategy, contexts, **extra):
    probe = {"strategy": strategy, "target": f"Т.{path}"}
    if strategy == "create-object":
        probe["method"] = "Создать"
    return {"path": path, "owner": f"ОбщийМодуль.{path}", "kind": kind, "probe": probe,
            "contexts": contexts, "reason": "changed", "status": "M", **extra}


class RevisionBoundaryTest(unittest.TestCase):
    def gate_run(self, *, parent=False, name="probes-server", mode="auto", rc=0, broken=False,
                 db_matches_source=False, form=False, query=False, contexts=None, yaxunit=None,
                 parent_config=None, parent_files=None, ec_only=False, root_ec=False,
                 server_mode=None, com_available=True, real_com_run=False):
        tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(tmp_dir.cleanup)
        tmp = Path(tmp_dir.name).resolve()
        repo = tmp / "repo"
        repo.mkdir()
        old, new = tmp / "old", tmp / "new"
        fill(old, BASE_MODULE)
        text = BASE_MODULE.replace("А = 1;", "А = 2;")
        if broken:
            text = BASE_MODULE.replace("А = 1;", "А = Справочники.НетТакогоСправочника.ПустаяСсылка();")
        elif query:
            text = BASE_MODULE.replace("А = 1;", 'Т = "ВЫБРАТЬ 1 КАК П";')
        fill(new, BASE_MODULE if root_ec else text)
        if ec_only:
            for d in (old, new):
                write(d, "CommonModules/М.xml", EC_FLAGS)
        if root_ec:
            for d, code in ((old, "Процедура К()\n\tА = 1;\nКонецПроцедуры\n"),
                            (new, "Процедура К()\n\tА = 2;\nКонецПроцедуры\n")):
                write(d, "Ext/ExternalConnectionModule.bsl", code)
        if form:
            for d, code in ((old, FORM_OLD), (new, FORM_NEW)):
                write(d, "CommonForms/Ф.xml", FORM_XML)
                write(d, "CommonForms/Ф/Ext/Form.xml", FORM_DESC)
                write(d, "CommonForms/Ф/Ext/Form/Module.bsl", code)
        cfg = config._merge(
            config.DEFAULTS,
            {
                "environment": {"connection": "/Ftest", "comConnector": "V85.COMConnector"},
                "checks": {n: "off" for n in checks.BY_NAME},
            },
        )
        cfg["checks"].update({"metadata": "auto", name: mode})
        cfg["checks"]["extcheck"] = "auto" if rc else "off"
        if contexts is not None:
            cfg["environment"]["contexts"] = contexts
        if yaxunit is True:
            cfe = tmp / "YAxUnit.cfe"
            cfe.write_text("")
            cfg["environment"]["yaxunit"] = str(cfe)
        elif yaxunit is not None:
            cfg["environment"]["yaxunit"] = yaxunit
        if server_mode is not None:
            cfg["environment"]["executors"] = {"server": server_mode}
        if parent_config is not None:
            parent_root = tmp / "parent"
            write(parent_root, "Configuration.xml", parent_config)
            for rel, body in (parent_files or {}).items():
                write(parent_root, rel, body)
            cfg["project"]["parent"] = str(parent_root)
        elif parent == "newer":
            parent_root = tmp / "parent"
            write(parent_root, "Configuration.xml", PARENT_NEWER_CONFIG)
            cfg["project"]["parent"] = str(parent_root)
        elif parent:
            cfg["project"]["parent"] = str(old)
        dump = new if db_matches_source else old
        platform = Platform(rc=rc, files={MODULE: (dump / MODULE).read_bytes()})
        changed_calls = []
        probe = mock.Mock()
        orig_run = com.Com.run

        def fake_changed(platform, progid):
            changed_calls.append(progid)
            return False

        def fake_com_run(self, ctx, items):
            probe.called = True
            if real_com_run:
                return orig_run(self, ctx, items)
            return (
                [{"executor": "com", "kind": "probe", "module": MODULE, "owner": "М",
                  "context": "ExternalConnection", "outcome": "ok", "message": "", "line": None}],
                None,
            )

        with (
            mock.patch.object(runner, "Platform", return_value=platform),
            mock.patch.object(runner, "db_config_changed", fake_changed),
            mock.patch.object(com, "available",
                              return_value=(True, "") if com_available else (False, "COM недоступен (тест)")),
            mock.patch.object(com.Com, "run", fake_com_run),
        ):
            res = pipeline.gate_run(repo, cfg, tmp / "run",
                                    pipeline.GateOptions(head_dir=new, base_dir=old), log=lambda *x: None)
        return res, probe.called, platform.calls, changed_calls

    def gate_real(self, *, files_old, files_new, checks_cfg=None, with_yaxunit=True,
                  server_mode="auto", com_available=True, db_matches_source=True):
        """gate_run с реальными Com.select/Com.run и Probes.select/run: подменён только запуск платформы
        (модульный com.run — COM Connect, yaxunit.run — клиент YAxUnit) и установка инструментов; вызовы
        попадают в platform.calls в одном списке с командами Конфигуратора."""
        tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(tmp_dir.cleanup)
        tmp = Path(tmp_dir.name).resolve()
        repo = tmp / "repo"
        repo.mkdir()
        old, new = tmp / "old", tmp / "new"
        for root, files in ((old, files_old), (new, files_new)):
            for rel, body in files.items():
                write(root, rel, body)
        cfg = config._merge(
            config.DEFAULTS,
            {"environment": {"connection": "/Ftest", "comConnector": "V85.COMConnector"},
             "checks": {n: "off" for n in checks.BY_NAME}},
        )
        cfg["checks"].update({"metadata": "auto", **(checks_cfg or {})})
        if with_yaxunit:
            cfe = tmp / "YAxUnit.cfe"
            cfe.write_text("")
            cfg["environment"]["yaxunit"] = str(cfe)
        cfg["environment"]["executors"] = {"server": server_mode}
        dump_root = new if db_matches_source else old
        dump_files = {rel: (dump_root / rel).read_bytes()
                      for rel in files_new if rel.endswith(".bsl") and (dump_root / rel).exists()}
        platform = Platform(files=dump_files)

        def fake_changed(platform, progid):
            platform.calls.append("db_config_changed")
            return False

        def fake_com_run(platform, plan, modules, queries, progid="V85.COMConnector"):
            platform.calls.append("com.run:" + ",".join(m["path"] for m in modules)
                                  + "|" + ",".join(q["id"] for q in queries))
            out = [result("com", "probe", m, "ExternalConnection", "ok") for m in modules]
            out += [{**result("com", "query", {"path": q["module"], "owner": q["id"]}, "Server", "ok"),
                     "query": q["id"]} for q in queries]
            return out, "примечание COM"

        def fake_yax_run(platform, items, run_dir, timeout=600):
            platform.calls.append("yaxunit.run:" + ",".join(
                f"{ctx}:{spec['kind']}:{spec['name']}" for _, ctx, spec in items))
            return [result("yaxunit", "query" if spec["kind"] == "query" else "probe", entry, ctx, "ok")
                    for entry, ctx, spec in items], "примечание YAxUnit"

        def fake_admission(platform, run_dir, timeout=90):
            platform.calls.append("admission.yax")
            return False

        with (
            mock.patch.object(runner, "Platform", return_value=platform),
            mock.patch.object(runner, "db_config_changed", fake_changed),
            mock.patch.object(runner, "install_tools", lambda *a, **k: "установлены"),
            mock.patch.object(platform, "ibcmd_usable", return_value=True),
            mock.patch.object(com, "available",
                              return_value=(True, "") if com_available else (False, "COM недоступен (тест)")),
            mock.patch.object(com, "run", fake_com_run),
            mock.patch.object(yaxunit, "run", fake_yax_run),
            mock.patch.object(yaxunit, "application_changed", fake_admission),
        ):
            res = pipeline.gate_run(repo, cfg, tmp / "run",
                                    pipeline.GateOptions(head_dir=new, base_dir=old), log=lambda *x: None)
        return res, platform.calls

    @staticmethod
    def first_call(calls, prefix):
        return next((i for i, call in enumerate(calls) if str(call).startswith(prefix)), None)

    def test_parent_stale_db_still_blocks(self):
        """Устаревший parent не подменяет проверяемую редакцию: новая правка отличается от базы — код 2."""
        for parent in (False, True):
            with self.subTest(parent=parent):
                res, called, calls, changed = self.gate_run(parent=parent)
                self.assertFalse(called)
                self.assertEqual(res["code"], 2)
                self.assertIn("/DumpConfigToFiles", calls)
                self.assertEqual(changed, [])
                self.assertEqual([i["reasonCode"] for i in res["notChecked"]], ["revision-missing"])

    def test_matching_source_with_stale_parent_is_present(self):
        """Новая редакция совпала с базой при устаревшем parent: сверка по source_root — present, пробы идут."""
        res, called, _, changed = self.gate_run(parent=True, db_matches_source=True)
        self.assertTrue(called)
        self.assertEqual(res["code"], 0)
        self.assertEqual(res["notChecked"], [])
        self.assertTrue(changed)

    def test_without_parent_stays_as_before(self):
        res, called, _, _ = self.gate_run(parent=False, db_matches_source=True)
        self.assertTrue(called)
        self.assertEqual(res["code"], 0)

    def test_empty_targets_skip_dump(self):
        """Пустые queries (off и auto), smoke, scenarios без целей: код 0, /DumpConfigToFiles и COM не вызываются."""
        for name, mode in (("queries", "off"), ("queries", "auto"), ("smoke", "auto"), ("scenarios", "auto")):
            with self.subTest(name=name, mode=mode):
                res, called, calls, changed = self.gate_run(name=name, mode=mode)
                self.assertEqual(res["code"], 0)
                self.assertFalse(called)
                self.assertNotIn("/DumpConfigToFiles", calls)
                self.assertEqual(changed, [])
                self.assertEqual(res["notChecked"], [])

    def test_error_beats_block_in_auto_and_on(self):
        for mode in ("auto", "on"):
            with self.subTest(mode=mode):
                res, called, _, _ = self.gate_run(broken=True, mode=mode)
                self.assertFalse(called)
                self.assertTrue(any(f.get("rule") == "metadata-ref" for f in res["findings"]))
                self.assertEqual(res["code"], 1)
                self.assertEqual(res["infra"], [])
                self.assertEqual([i["reasonCode"] for i in res["notChecked"]], ["revision-missing"])

    def test_on_mode_clean_static_block_is_code_2(self):
        res, called, _, _ = self.gate_run(mode="on")
        self.assertFalse(called)
        self.assertEqual(res["code"], 2)
        self.assertIn("пробы исполнения не выполнялись", res["verdict"])
        self.assertEqual(res["infra"], [])
        self.assertEqual([i["reasonCode"] for i in res["notChecked"]], ["revision-missing"])

    def test_dump_infra_error_beats_static_error(self):
        """InfraError частичной выгрузки — самостоятельный сбой инфраструктуры: код 2 даже при ошибке статики."""
        res, called, _, _ = self.gate_run(broken=True, rc=1)
        self.assertFalse(called)
        self.assertEqual((res["code"], res["verdict"]), (2, "сбой инфраструктуры"))
        self.assertEqual([i["reasonCode"] for i in res["infra"]], ["platform-failed"])
        self.assertTrue(any(f.get("severity") == "error" for f in res["findings"]))

    def test_no_dependencies_no_revision_check(self):
        """Цели есть, но проверить их нечем (нет YAxUnit) — сверка не запускается, остаётся штатное no-yaxunit."""
        cases = (
            ("form-smoke", {"form": True, "name": "smoke"}),
            ("query-without-ec", {"query": True, "name": "queries", "contexts": ["Server", "ThinClient"]}),
        )
        for case, opts in cases:
            for mode in ("auto", "on"):
                with self.subTest(case=case, mode=mode):
                    res, called, calls, changed = self.gate_run(mode=mode, **opts)
                    self.assertFalse(called)
                    self.assertNotIn("/DumpConfigToFiles", calls)
                    self.assertEqual(changed, [])
                    reasons = [i.get("reasonCode") for i in res["notChecked"] + res["infra"]]
                    self.assertNotIn("revision-missing", reasons)
                    self.assertNotIn("base-not-applied", reasons)
                    self.assertNotIn("base-check-failed", reasons)
                    if mode == "auto":
                        self.assertEqual(res["code"], 0, res)
                        self.assertIn("no-yaxunit", [i.get("reasonCode") for i in res["notChecked"]])
                        self.assertEqual(res["infra"], [])
                    else:
                        self.assertEqual((res["code"], res["verdict"]), (2, "сбой инфраструктуры"))
                        self.assertIn("no-yaxunit", [i.get("reasonCode") for i in res["infra"]])
                        self.assertEqual(res["notChecked"], [])

    def test_com_only_targets_skipped_by_yaxunit(self):
        """COM-only цель (EC-модуль / suitable с contexts == ["ExternalConnection"]) не исполняет YAxUnit:
        сверка и КонфигурацияИзменена() не вызываются, остаётся штатный skipped без блокировки."""
        for case, opts in (("ec-common", {"ec_only": True}), ("ec-root-module", {"root_ec": True})):
            for mode in ("auto", "on"):
                for label, setup in (
                    ("server-yaxunit", {"server_mode": "yaxunit", "yaxunit": True}),
                    ("auto-com-missing", {"server_mode": "auto", "yaxunit": True, "com_available": False}),
                ):
                    with self.subTest(case=case, mode=mode, setup=label):
                        res, _, calls, changed = self.gate_run(
                            mode=mode, real_com_run=True, **opts, **setup)
                        self.assertNotIn("/DumpConfigToFiles", calls)
                        self.assertEqual(changed, [])
                        reasons = [i.get("reasonCode") for i in res["notChecked"] + res["infra"]]
                        for bad in ("revision-missing", "base-not-applied", "base-check-failed"):
                            self.assertNotIn(bad, reasons)
                        skipped = [i for i in res["notChecked"]
                                   if "[com/ExternalConnection]" in str(i.get("what", ""))]
                        self.assertTrue(skipped, res["notChecked"])
                        self.assertTrue(all("теряется" in i["reason"] for i in skipped), skipped)

    def test_vendor_without_dependencies_skips_db_check(self):
        """--vendor в рабочей базе: без зависимостей у целей сверка и КонфигурацияИзменена() не вызываются."""
        for name, plan_extra in (
            ("queries", {"queries": [{"id": "q1", "module": MODULE, "line": 1, "text": "ВЫБРАТЬ 1 КАК П",
                                      "complete": True}],
                         "contextsAvailable": ["Server", "ThinClient"]}),
            ("smoke", {"smoke": [{"path": "Форма/Form.xml", "form": "Форма"}]}),
        ):
            for mode in ("auto", "on"):
                with self.subTest(name=name, mode=mode):
                    tmp_dir = tempfile.TemporaryDirectory()
                    self.addCleanup(tmp_dir.cleanup)
                    tmp = Path(tmp_dir.name).resolve()
                    platform = Platform()
                    plan = {
                        "source": ".", "sourceFormat": "designer-xml", "base": "a", "head": "b",
                        "headDir": str(tmp), "baseSha": None, "headSha": None,
                        "modules": [], "queries": [], "scenarios": [], "smoke": [], "forms": [],
                        "removedModules": [], "metadata": [], "requiredContexts": [],
                        "contextsAvailable": ["Server", "ThinClient", "ExternalConnection"],
                        "vendor": {"changed": 1}, **plan_extra,
                    }
                    cfg = {"environment": {"connection": "/Fбаза", "comConnector": "V85.COMConnector"},
                           "project": {}, "checks": {n: "off" for n in checks.BY_NAME}}
                    cfg["checks"][name] = mode
                    gate = checks.Gate(cfg)
                    changed_calls = []

                    class Session:
                        pass
                    session = Session()
                    session.platform = platform

                    def fake_changed(*args, _calls=changed_calls):
                        _calls.append(args)
                        return None

                    with (
                        mock.patch.object(runner, "db_config_changed", fake_changed),
                        mock.patch.object(com, "available",
                                          side_effect=AssertionError("COM не должен проверяться")),
                        mock.patch.object(com.Com, "run", side_effect=AssertionError("пробы не должны идти")),
                    ):
                        runner._run(tmp, plan, cfg, tmp / "run", tmp, log=lambda *a: None,
                                    session=session, gate=gate)
                    self.assertEqual(changed_calls, [])
                    self.assertEqual(platform.calls, ["unlock"])
                    if mode == "auto":
                        self.assertIn("no-yaxunit", [i.get("reasonCode") for i in gate.not_checked])
                        self.assertEqual(gate.infra, [])
                    else:
                        self.assertIn("no-yaxunit", [i.get("reasonCode") for i in gate.infra])
                        self.assertEqual(gate.not_checked, [])

    def test_vendor_ec_only_with_yaxunit_skips_base_check(self):
        """--vendor --connection: COM-only цель при server = "yaxunit" и auto без COM не получает base-not-applied."""
        for server in ("yaxunit", "auto"):
            for mode in ("auto", "on"):
                with self.subTest(server=server, mode=mode):
                    tmp_dir = tempfile.TemporaryDirectory()
                    self.addCleanup(tmp_dir.cleanup)
                    tmp = Path(tmp_dir.name).resolve()
                    cfe = tmp / "YAxUnit.cfe"
                    cfe.write_text("")
                    platform = Platform()
                    plan = {
                        "source": ".", "sourceFormat": "designer-xml", "base": "a", "head": "b",
                        "headDir": str(tmp), "baseSha": None, "headSha": None,
                        "modules": [module("ВС", "ExternalConnectionModule", "session-start",
                                           ["ExternalConnection"])],
                        "queries": [], "scenarios": [], "smoke": [], "forms": [], "removedModules": [],
                        "metadata": [], "requiredContexts": [],
                        "contextsAvailable": ["Server", "ThinClient", "ExternalConnection"],
                        "vendor": {"changed": 1},
                    }
                    cfg = {"environment": {"connection": "/Fбаза", "comConnector": "V85.COMConnector",
                                           "yaxunit": str(cfe), "executors": {"server": server}},
                           "project": {}, "checks": {n: "off" for n in checks.BY_NAME}}
                    cfg["checks"]["probes-server"] = mode
                    gate = checks.Gate(cfg)
                    changed_calls = []

                    class Session:
                        pass
                    session = Session()
                    session.platform = platform

                    def fake_changed(*args, _calls=changed_calls):
                        _calls.append(args)
                        return None

                    with (
                        mock.patch.object(runner, "db_config_changed", fake_changed),
                        mock.patch.object(com, "available", return_value=(False, "COM недоступен (тест)")),
                    ):
                        out = runner._run(tmp, plan, cfg, tmp / "run", tmp, log=lambda *a: None,
                                          session=session, gate=gate)
                    self.assertEqual(changed_calls, [])
                    self.assertEqual(platform.calls, ["unlock"])
                    reasons = [i.get("reasonCode") for i in gate.not_checked + gate.infra]
                    for bad in ("revision-missing", "base-not-applied", "base-check-failed"):
                        self.assertNotIn(bad, reasons)
                    self.assertTrue(any(r.get("outcome") == "skipped" and r.get("context") == "ExternalConnection"
                                        for r in out["results"]), out["results"])

    def test_vendor_needs_plain_start_checks_base_before_com(self):
        """--vendor --connection: needsPlainServerProbe session-start при доступном COM — цель probes-server
        (Com.run откроет сеанс), поэтому КонфигурацияИзменена() проверяется и блокирует пробы до сеанса."""
        tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(tmp_dir.cleanup)
        tmp = Path(tmp_dir.name).resolve()
        platform = Platform()
        plan = {
            "source": ".", "sourceFormat": "designer-xml", "base": "a", "head": "b",
            "headDir": str(tmp), "baseSha": None, "headSha": None,
            "modules": [module("Г", "CommonModule", "session-start", ["Server"], needsPlainServerProbe=True)],
            "queries": [], "scenarios": [], "smoke": [], "forms": [], "removedModules": [],
            "metadata": [], "requiredContexts": [],
            "contextsAvailable": ["Server", "ThinClient", "ExternalConnection"],
            "vendor": {"changed": 1},
        }
        cfg = {"environment": {"connection": "/Fбаза", "comConnector": "V85.COMConnector"},
               "project": {}, "checks": {n: "off" for n in checks.BY_NAME}}
        cfg["checks"]["probes-server"] = "auto"
        gate = checks.Gate(cfg)
        changed_calls = []

        class Session:
            pass
        session = Session()
        session.platform = platform

        def fake_changed(*args):
            changed_calls.append(args)
            return True

        with (
            mock.patch.object(runner, "db_config_changed", fake_changed),
            mock.patch.object(com, "available", return_value=(True, "")),
            mock.patch.object(com, "run", side_effect=AssertionError("COM-сеанс до проверки базы")),
        ):
            runner._run(tmp, plan, cfg, tmp / "run", tmp, log=lambda *a: None, session=session, gate=gate)
        self.assertEqual(len(changed_calls), 1)
        self.assertFalse(gate.enabled("probes-server"))
        self.assertEqual([i.get("reasonCode") for i in gate.not_checked], ["base-not-applied"])
        self.assertNotIn("/DumpConfigToFiles", platform.calls)

    def test_main_config_parent_format_ignored(self):
        """Основная конфигурация: формат проверяется по source_root, а не по parent."""
        res, called, _, _ = self.gate_run(parent="newer", db_matches_source=True)
        self.assertEqual(res["infra"], [])
        self.assertEqual(res["code"], 0)
        self.assertTrue(called)

    def test_main_config_parent_not_part_of_static(self):
        """Основная конфигурация: объект только из parent не скрывает ошибку metadata-ref."""
        res, _, _, _ = self.gate_run(
            broken=True, db_matches_source=True, parent_config=PARENT_CONFIG,
            parent_files={"Catalogs/НетТакогоСправочника.xml": PARENT_CATALOG})
        self.assertTrue(any(f.get("rule") == "metadata-ref" and f.get("severity") == "error"
                            for f in res["findings"]), res["findings"])
        self.assertEqual(res["code"], 1)

    @staticmethod
    def common_files(flags, old_module, new_module, rel=MODULE, xml="CommonModules/М.xml"):
        return ({"Configuration.xml": CONFIG, xml: flags, rel: old_module},
                {"Configuration.xml": CONFIG, xml: flags, rel: new_module})

    def test_needs_plain_start_revision_before_com_session(self):
        """needsPlainServerProbe session-start: Com.select включает модуль в server, Com.run открывает сеанс
        (Connect); сверка редакции идёт до сеанса, при расхождении сеанса нет."""
        old_files, new_files = self.common_files(GLOBAL_FLAGS, EC_BRANCH_OLD, EC_BRANCH_NEW)
        for mode in ("auto", "on"):
            with self.subTest(mode=mode):
                res, calls = self.gate_real(files_old=old_files, files_new=new_files,
                                            checks_cfg={"probes-server": mode}, with_yaxunit=False,
                                            com_available=True, db_matches_source=True)
                self.assertEqual(res["code"], 0, res)
                dump, com_run = self.first_call(calls, "/DumpConfigToFiles"), self.first_call(calls, "com.run")
                self.assertIsNotNone(dump, calls)
                self.assertIsNotNone(com_run, calls)
                self.assertLess(dump, com_run)
                self.assertLess(self.first_call(calls, "db_config_changed"), com_run)
                res, calls = self.gate_real(files_old=old_files, files_new=new_files,
                                            checks_cfg={"probes-server": mode}, with_yaxunit=False,
                                            com_available=True, db_matches_source=False)
                self.assertEqual(res["code"], 2, res)
                self.assertIsNotNone(self.first_call(calls, "/DumpConfigToFiles"))
                self.assertIsNone(self.first_call(calls, "com.run"))
                self.assertIsNone(self.first_call(calls, "db_config_changed"))
                self.assertEqual([i.get("reasonCode") for i in res["notChecked"] + res["infra"]
                                  if i.get("reasonCode")], ["revision-missing"])

    def test_com_only_and_queries_revision_before_com_session(self):
        """COM-only модуль внешнего соединения и queries через COM: сеанс только после сверки."""
        ec_old = "Процедура К()\n\tА = 1;\nКонецПроцедуры\n"
        ec_new = ec_old.replace("А = 1;", "А = 2;")
        old_files = {"Configuration.xml": CONFIG, "CommonModules/М.xml": FLAGS, MODULE: BASE_MODULE,
                     "Ext/ExternalConnectionModule.bsl": ec_old}
        new_files = {**old_files, "Ext/ExternalConnectionModule.bsl": ec_new}
        for matches in (True, False):
            with self.subTest(com_only_matches=matches):
                res, calls = self.gate_real(files_old=old_files, files_new=new_files,
                                            checks_cfg={"probes-server": "auto"}, with_yaxunit=True,
                                            server_mode="auto", com_available=True,
                                            db_matches_source=matches)
                if matches:
                    self.assertEqual(res["code"], 0, res)
                    dump, com_run = self.first_call(calls, "/DumpConfigToFiles"), self.first_call(calls, "com.run")
                    self.assertIsNotNone(dump, calls)
                    self.assertIsNotNone(com_run, calls)
                    self.assertLess(dump, com_run)
                else:
                    self.assertEqual(res["code"], 2, res)
                    self.assertIsNotNone(self.first_call(calls, "/DumpConfigToFiles"))
                    self.assertIsNone(self.first_call(calls, "com.run"))
                    self.assertIsNone(self.first_call(calls, "db_config_changed"))
                    self.assertEqual([i.get("reasonCode") for i in res["notChecked"] + res["infra"]
                                      if i.get("reasonCode")], ["revision-missing"])
        query_old = BASE_MODULE
        query_new = BASE_MODULE.replace("А = 1;", 'Т = "ВЫБРАТЬ 1 КАК П";')
        old_files, new_files = self.common_files(FLAGS, query_old, query_new)
        for matches in (True, False):
            with self.subTest(query_matches=matches):
                res, calls = self.gate_real(files_old=old_files, files_new=new_files,
                                            checks_cfg={"queries": "auto"}, with_yaxunit=False,
                                            com_available=True, db_matches_source=matches)
                if matches:
                    self.assertEqual(res["code"], 0, res)
                    dump, com_run = self.first_call(calls, "/DumpConfigToFiles"), self.first_call(calls, "com.run")
                    self.assertIsNotNone(dump, calls)
                    self.assertIsNotNone(com_run, calls)
                    self.assertLess(dump, com_run)
                    self.assertIn("|q1", calls[com_run])
                else:
                    self.assertEqual(res["code"], 2, res)
                    self.assertIsNotNone(self.first_call(calls, "/DumpConfigToFiles"))
                    self.assertIsNone(self.first_call(calls, "com.run"))
                    self.assertIsNone(self.first_call(calls, "db_config_changed"))
                    self.assertEqual([i.get("reasonCode") for i in res["notChecked"] + res["infra"]
                                      if i.get("reasonCode")], ["revision-missing"])

    def test_needs_plain_without_yaxunit_probe_skips_revision(self):
        """needsPlainServerProbe без серверной пробы YAxUnit (session-start/none, probes-client off,
        server=yaxunit): реальные selects не дают проб — нет /DumpConfigToFiles, блокировок и кода 2."""
        start_files = self.common_files(GLOBAL_FLAGS, EC_BRANCH_OLD, EC_BRANCH_NEW)
        cmd_rel = "CommonCommands/К/Ext/CommandModule.bsl"
        cmd_files = ({"Configuration.xml": CONFIG, cmd_rel: EC_BRANCH_OLD},
                     {"Configuration.xml": CONFIG, cmd_rel: EC_BRANCH_NEW})
        for name, (old_files, new_files) in (("session-start", start_files), ("none", cmd_files)):
            for mode in ("auto", "on"):
                with self.subTest(name=name, mode=mode):
                    res, calls = self.gate_real(
                        files_old=old_files, files_new=new_files,
                        checks_cfg={"probes-server": mode, "probes-client": "off"},
                        with_yaxunit=True, server_mode="yaxunit", com_available=True,
                        db_matches_source=False)
                    self.assertEqual(res["code"], 0, res)
                    self.assertNotIn("/DumpConfigToFiles", calls)
                    self.assertIsNone(self.first_call(calls, "com.run"))
                    self.assertIsNone(self.first_call(calls, "yaxunit.run"))
                    self.assertEqual([i.get("reasonCode") for i in res["notChecked"] + res["infra"]
                                      if i.get("reasonCode")], [])

    def test_needs_plain_session_start_targets_probes_client(self):
        """session-start с включённым probes-client даёт цель probes-client (проба старта сеанса)."""
        old_files, new_files = self.common_files(GLOBAL_FLAGS, EC_BRANCH_OLD, EC_BRANCH_NEW)
        res, calls = self.gate_real(files_old=old_files, files_new=new_files,
                                    checks_cfg={"probes-client": "auto"}, with_yaxunit=True,
                                    server_mode="yaxunit", com_available=False, db_matches_source=True)
        self.assertEqual(res["code"], 0, res)
        dump, yax = self.first_call(calls, "/DumpConfigToFiles"), self.first_call(calls, "yaxunit.run")
        admission = self.first_call(calls, "admission.yax")
        self.assertIsNotNone(dump, calls)
        self.assertIsNotNone(admission, calls)
        self.assertIsNotNone(yax, calls)
        self.assertLess(dump, admission)
        self.assertLess(admission, yax)
        self.assertIn("ThinClient:expr:", calls[yax])
        res, calls = self.gate_real(files_old=old_files, files_new=new_files,
                                    checks_cfg={"probes-client": "auto"}, with_yaxunit=True,
                                    server_mode="yaxunit", com_available=False, db_matches_source=False)
        self.assertEqual(res["code"], 2, res)
        self.assertEqual([i.get("check") for i in res["notChecked"] + res["infra"]
                          if i.get("reasonCode") == "revision-missing"], ["probes-client"])
        self.assertIsNone(self.first_call(calls, "admission.yax"))
        self.assertIsNone(self.first_call(calls, "yaxunit.run"))
        self.assertIsNone(self.first_call(calls, "db_config_changed"))

    def test_needs_plain_yaxunit_server_probe_checks_revision(self):
        """needsPlainServerProbe + missing-method/create-object: YAxUnit строит серверную пробу —
        сверка до запуска YAxUnit; при расхождении проба не запускается."""
        common = self.common_files(FLAGS, EC_BRANCH_OLD, EC_BRANCH_NEW)
        object_rel = "Catalogs/Т/Ext/ObjectModule.bsl"
        object_files = ({"Configuration.xml": CONFIG, object_rel: EC_BRANCH_OLD},
                        {"Configuration.xml": CONFIG, object_rel: EC_BRANCH_NEW})
        for strategy, (old_files, new_files) in (("missing-method", common), ("create-object", object_files)):
            for matches in (True, False):
                with self.subTest(strategy=strategy, matches=matches):
                    res, calls = self.gate_real(
                        files_old=old_files, files_new=new_files,
                        checks_cfg={"probes-server": "auto", "probes-client": "off"},
                        with_yaxunit=True, server_mode="yaxunit", com_available=False,
                        db_matches_source=matches)
                    if matches:
                        self.assertEqual(res["code"], 0, res)
                        dump = self.first_call(calls, "/DumpConfigToFiles")
                        admission = self.first_call(calls, "admission.yax")
                        yax = self.first_call(calls, "yaxunit.run")
                        self.assertIsNotNone(dump, calls)
                        self.assertIsNotNone(admission, calls)
                        self.assertIsNotNone(yax, calls)
                        self.assertLess(dump, admission)
                        self.assertLess(admission, yax)
                        self.assertIn("Server:", calls[yax])
                    else:
                        self.assertEqual(res["code"], 2, res)
                        self.assertIsNotNone(self.first_call(calls, "/DumpConfigToFiles"))
                        self.assertIsNone(self.first_call(calls, "admission.yax"))
                        self.assertIsNone(self.first_call(calls, "yaxunit.run"))
                        self.assertIsNone(self.first_call(calls, "db_config_changed"))
                        self.assertEqual([i.get("check") for i in res["notChecked"] + res["infra"]
                                          if i.get("reasonCode") == "revision-missing"], ["probes-server"])


class RuntimeTargetsTest(unittest.TestCase):
    def targets(self, plan, checks_cfg=None):
        return runner.runtime_targets(plan, checks.Gate({"checks": checks_cfg or {}}))

    def base_plan(self, **overrides):
        return {"modules": [], "queries": [], "scenarios": [], "smoke": [],
                "contextsAvailable": ["Server", "ThinClient", "ExternalConnection"], **overrides}

    def test_server_module(self):
        plan = self.base_plan(modules=[module("М", "CommonModule", "missing-method", ["Server"])])
        self.assertEqual(self.targets(plan), ["probes-server"])
        self.assertEqual(self.targets(plan, {"probes-server": "off"}), [])

    def test_client_module(self):
        plan = self.base_plan(modules=[module("М", "CommonModule", "missing-method", ["ThinClient"])])
        self.assertEqual(self.targets(plan), ["probes-client"])

    def test_queries(self):
        complete = {"id": "q1", "module": "М/Module.bsl", "line": 1, "text": "ВЫБРАТЬ 1", "complete": True}
        incomplete = {**complete, "id": "q2", "complete": False}
        self.assertEqual(self.targets(self.base_plan(queries=[complete])), ["queries"])
        self.assertEqual(self.targets(self.base_plan(queries=[incomplete])), [])
        self.assertEqual(self.targets(self.base_plan(queries=[complete]), {"queries": "off"}), [])

    def test_scenarios_and_smoke(self):
        self.assertEqual(self.targets(self.base_plan(scenarios=[{"id": "s1"}])), ["scenarios"])
        self.assertEqual(self.targets(self.base_plan(smoke=[{"path": "Форма/Form.xml", "form": "Форма"}])),
                         ["smoke"])
        plan = self.base_plan(smoke=[{"path": "Форма/Form.xml", "form": "Форма"}],
                              contextsAvailable=["Server"])
        self.assertEqual(self.targets(plan), [])

    def test_external_connection_disabled(self):
        plan = self.base_plan(modules=[module("М", "CommonModule", "missing-method", ["ExternalConnection"])],
                              contextsAvailable=["Server"])
        self.assertEqual(self.targets(plan), [])

    def test_dependencies(self):
        """Цель учитывается только если зависимости доступны; COM проверяется по условиям Com.select."""
        gate = checks.Gate({"checks": {}})
        probe = self.base_plan(modules=[module("М", "CommonModule", "missing-method", ["Server"])])
        self.assertEqual(runner.runtime_targets(probe, gate, env={}, have={"ib": True, "yaxunit": False},
                                                com_check=lambda: True), ["probes-server"])
        self.assertEqual(runner.runtime_targets(probe, gate, env={}, have={"ib": True, "yaxunit": False},
                                                com_check=lambda: False), [])
        calls = []
        self.assertEqual(runner.runtime_targets(
            probe, gate, env={"executors": {"server": "yaxunit"}}, have={"ib": True, "yaxunit": False},
            com_check=lambda: calls.append(1) or True), [])
        self.assertEqual(calls, [])
        self.assertEqual(runner.runtime_targets(probe, gate, env={}, have={"ib": True, "yaxunit": True},
                                                com_check=lambda: calls.append(1) or False), ["probes-server"])
        self.assertEqual(calls, [])
        client = self.base_plan(modules=[module("М", "CommonModule", "missing-method", ["ThinClient"])])
        self.assertEqual(runner.runtime_targets(client, gate, env={}, have={"ib": True, "yaxunit": False}), [])
        query = self.base_plan(queries=[{"id": "q1", "module": "М/Module.bsl", "line": 1, "text": "ВЫБРАТЬ 1",
                                         "complete": True}], contextsAvailable=["Server"])
        self.assertEqual(runner.runtime_targets(query, gate, env={}, have={"ib": True, "yaxunit": False},
                                                com_check=lambda: calls.append(1) or True), [])
        self.assertEqual(calls, [])
        smoke = self.base_plan(smoke=[{"path": "Форма/Form.xml", "form": "Форма"}])
        self.assertEqual(runner.runtime_targets(smoke, gate, env={}, have={"ib": True, "yaxunit": False}), [])

    def test_com_only_modules_need_com(self):
        """COM-only модули (ExternalConnectionModule, suitable с contexts == [\"ExternalConnection\"]) — только COM."""
        gate = checks.Gate({"checks": {}})
        for plan in (
            self.base_plan(modules=[module("ВС", "ExternalConnectionModule", "session-start",
                                           ["ExternalConnection"])]),
            self.base_plan(modules=[module("ТолькоВС", "CommonModule", "missing-method",
                                           ["ExternalConnection"])]),
        ):
            self.assertEqual(runner.runtime_targets(
                plan, gate, env={}, have={"ib": True, "yaxunit": True}, com_check=lambda: False), [])
            self.assertEqual(runner.runtime_targets(
                plan, gate, env={}, have={"ib": True, "yaxunit": True}, com_check=lambda: True),
                ["probes-server"])
            self.assertEqual(runner.runtime_targets(
                plan, gate, env={"executors": {"server": "yaxunit"}}, have={"ib": True, "yaxunit": True},
                com_check=lambda: True), [])

    def test_needs_plain_start_uses_com_session(self):
        """needsPlainServerProbe session-start/none: COM открывает сеанс по непустому server Com.select даже
        без COM-пробы; YAxUnit для этих стратегий серверную пробу не строит."""
        gate = checks.Gate({"checks": {}})
        off = checks.Gate({"checks": {"probes-client": "off"}})
        for strategy in ("session-start", "none"):
            with self.subTest(strategy=strategy):
                plan = self.base_plan(modules=[
                    module("Глоб", "CommonModule", strategy, ["Server"], needsPlainServerProbe=True)])
                # probes-client off: session-start не даёт пробы старта сеанса, интересует только сервер
                calls = []
                self.assertEqual(runner.runtime_targets(
                    plan, off, env={}, have={"ib": True, "yaxunit": False},
                    com_check=lambda _c=calls: _c.append(1) or True), ["probes-server"])
                self.assertEqual(calls, [1])
                self.assertEqual(runner.runtime_targets(
                    plan, off, env={}, have={"ib": True, "yaxunit": False}, com_check=lambda: False), [])
                no_com = []
                self.assertEqual(runner.runtime_targets(
                    plan, off, env={"executors": {"server": "yaxunit"}}, have={"ib": True, "yaxunit": True},
                    com_check=lambda _c=no_com: _c.append(1) or True), [])
                self.assertEqual(no_com, [])
                self.assertEqual(runner.runtime_targets(
                    plan, off, env={}, have={"ib": True, "yaxunit": True}, com_check=lambda: False), [])
                self.assertEqual(runner.runtime_targets(
                    plan, off, env={}, have={"ib": True, "yaxunit": True}, com_check=lambda: True),
                    ["probes-server"])
        start = self.base_plan(modules=[
            module("Сеанс", "CommonModule", "session-start", ["Server"], needsPlainServerProbe=True)])
        self.assertEqual(runner.runtime_targets(
            start, gate, env={"executors": {"server": "yaxunit"}}, have={"ib": True, "yaxunit": True},
            com_check=lambda: (_ for _ in ()).throw(AssertionError("COM не нужен"))), ["probes-client"])
        self.assertEqual(runner.runtime_targets(
            start, off, env={"executors": {"server": "yaxunit"}}, have={"ib": True, "yaxunit": True}), [])

    def test_needs_plain_yaxunit_builds_server_probe(self):
        """needsPlainServerProbe + missing-method/create-object: YAxUnit строит серверную пробу; get-form —
        только клиентскую (probes-client), серверной пробы нет."""
        gate = checks.Gate({"checks": {}})
        for strategy in ("missing-method", "create-object"):
            with self.subTest(strategy=strategy):
                plan = self.base_plan(modules=[
                    module("М", "CommonModule", strategy, ["Server"], needsPlainServerProbe=True)])
                self.assertEqual(runner.runtime_targets(
                    plan, gate, env={"executors": {"server": "yaxunit"}}, have={"ib": True, "yaxunit": True},
                    com_check=lambda: (_ for _ in ()).throw(AssertionError("COM не нужен"))),
                    ["probes-server"])
                self.assertEqual(runner.runtime_targets(
                    plan, gate, env={"executors": {"server": "yaxunit"}}, have={"ib": True, "yaxunit": False},
                    com_check=lambda: True), [])
                self.assertEqual(runner.runtime_targets(
                    plan, gate, env={}, have={"ib": True, "yaxunit": False},
                    com_check=lambda: True), ["probes-server"])
        form = self.base_plan(modules=[
            module("Форма", "FormModule", "get-form", ["ThinClient", "Server"], needsPlainServerProbe=True)])
        self.assertEqual(runner.runtime_targets(
            form, gate, env={"executors": {"server": "yaxunit"}}, have={"ib": True, "yaxunit": True}),
            ["probes-client"])
        off = checks.Gate({"checks": {"probes-client": "off"}})
        self.assertEqual(runner.runtime_targets(
            form, off, env={"executors": {"server": "yaxunit"}}, have={"ib": True, "yaxunit": True}), [])
        self.assertEqual(runner.runtime_targets(
            form, off, env={}, have={"ib": True, "yaxunit": False}, com_check=lambda: True),
            ["probes-server"])

    def test_queries_via_com(self):
        """queries через COM тоже требуют сверки (Connect); через YAxUnit — при недоступном COM."""
        gate = checks.Gate({"checks": {}})
        plan = self.base_plan(queries=[{"id": "q1", "module": "М/Module.bsl", "line": 1,
                                        "text": "ВЫБРАТЬ 1", "complete": True}])
        calls = []
        self.assertEqual(runner.runtime_targets(
            plan, gate, env={}, have={"ib": True, "yaxunit": False},
            com_check=lambda: calls.append(1) or True), ["queries"])
        self.assertEqual(calls, [1])
        self.assertEqual(runner.runtime_targets(
            plan, gate, env={}, have={"ib": True, "yaxunit": False}, com_check=lambda: False), [])
        self.assertEqual(runner.runtime_targets(
            plan, gate, env={"executors": {"server": "yaxunit"}}, have={"ib": True, "yaxunit": True},
            com_check=lambda: (_ for _ in ()).throw(AssertionError("COM не нужен"))), ["queries"])


if __name__ == "__main__":
    unittest.main()
