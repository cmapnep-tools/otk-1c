"""Границы сверки редакции рабочей базы: источник только tree_root/source (не parent), нет целей исполнения —
нет сверки, приоритет ошибки статики и сбоя инфраструктуры в auto и on."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from otk_1c import checks, config
from otk_1c.gate import pipeline, runner
from otk_1c.probes.executors import com
from test_collect import BASE_MODULE
from test_contracts import fill
from test_runner_db_config import MODULE, Platform


def module(path, kind, strategy, contexts, **extra):
    probe = {"strategy": strategy, "target": f"Т.{path}"}
    if strategy == "create-object":
        probe["method"] = "Создать"
    return {"path": path, "owner": f"ОбщийМодуль.{path}", "kind": kind, "probe": probe,
            "contexts": contexts, "reason": "changed", "status": "M", **extra}


class RevisionBoundaryTest(unittest.TestCase):
    def gate_run(self, *, parent=False, name="probes-server", mode="auto", rc=0, broken=False,
                 db_matches_source=False):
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
        fill(new, text)
        cfg = config._merge(
            config.DEFAULTS,
            {
                "environment": {"connection": "/Ftest", "comConnector": "V85.COMConnector"},
                "checks": {n: "off" for n in checks.BY_NAME},
            },
        )
        cfg["checks"].update({"metadata": "auto", name: mode})
        cfg["checks"]["extcheck"] = "auto" if rc else "off"
        if parent:
            cfg["project"]["parent"] = str(old)
        dump = new if db_matches_source else old
        platform = Platform(rc=rc, files={MODULE: (dump / MODULE).read_bytes()})
        changed_calls = []

        def fake_changed(platform, progid):
            changed_calls.append(progid)
            return False

        with (
            mock.patch.object(runner, "Platform", return_value=platform),
            mock.patch.object(runner, "db_config_changed", fake_changed),
            mock.patch.object(com, "available", return_value=(True, "")),
            mock.patch.object(
                com.Com,
                "run",
                return_value=(
                    [{"executor": "com", "kind": "probe", "module": MODULE, "owner": "М",
                      "context": "ExternalConnection", "outcome": "ok", "message": "", "line": None}],
                    None,
                ),
            ) as probe,
        ):
            res = pipeline.gate_run(repo, cfg, tmp / "run",
                                    pipeline.GateOptions(head_dir=new, base_dir=old), log=lambda *x: None)
        return res, probe.called, platform.calls, changed_calls

    def test_parent_stale_db_still_blocks(self):
        """Устаревший parent не подменяет проверяемую редакцию: новая правка отличается от базы — код 2."""
        for parent in (False, True):
            with self.subTest(parent=parent):
                res, called, calls, _ = self.gate_run(parent=parent)
                self.assertFalse(called)
                self.assertEqual(res["code"], 2)
                self.assertIn("/DumpConfigToFiles", calls)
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


if __name__ == "__main__":
    unittest.main()
