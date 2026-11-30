"""Код и фактическое покрытие в обычном и строгом профилях при ответе BSL LS."""
import json
import unittest
from pathlib import Path
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
from unittest.mock import patch

from otk_1c import checks
from otk_1c.analyzers import bsl_ls
from otk_1c.gate import pipeline, report

FIXTURE = Path(__file__).with_name("fixtures") / "04-bslls.json"


class TestStrictCoverage(unittest.TestCase):
    def check_report(self, case_name):
        data = json.loads(FIXTURE.read_text(encoding="utf-8"))
        case = data["cases"][case_name]
        paths = data["paths"]
        modules = [{"path": path, "status": "A", "reason": "changed"} for path in paths]
        plan = {
            "source": "src/cf",
            "base": "base",
            "head": "head",
            "modules": modules,
            "queries": [],
            "removedModules": [],
            "metadata": [],
            "strictCI": True,
        }

        def read_head(path):
            return data["moduleText"] if path in paths else None

        def response(_exe, _config, batch, _timeout):
            root = batch / "src" / "after"
            fileinfos = [
                {"path": (root / path).resolve().as_uri(), "diagnostics": []}
                for path in case["reported"]
                if (root / path).is_file()
            ]
            return {"fileinfos": fileinfos}, None

        with TemporaryDirectory(prefix="otk-coverage-") as work:
            with patch.object(bsl_ls, "_analyze", side_effect=response) as analyzer:
                findings, info = bsl_ls.run("unused", work, modules, lambda _path: None, read_head)
            self.assertGreater(analyzer.call_count, 0)

        static = {"findings": findings, "analyzerInfo": {"bslls": info}, "checked": paths}
        summary = report.build(plan, static, {"results": []}, {})
        gaps = summary["notChecked"] + summary["uncovered"]
        actual_count = summary["verification"]["analyzerModules"].get("bslls", 0)
        expected_files = {f"{plan['source']}/{path}" for path in case["missing"]}
        actual_files = {item["file"] for item in gaps if item.get("file")}

        self.assertEqual(summary["code"], case["code"], summary)
        self.assertEqual(actual_count, len(paths) - len(case["missing"]), summary)
        self.assertEqual(actual_files, expected_files, summary)
        self.assertEqual(bool(gaps), bool(expected_files), summary)

    def test_duplicate(self):
        self.check_report("duplicate")

    def test_required_analyzer_needs_positive_evidence(self):
        path = "CommonModules/M/Ext/Module.bsl"
        plan = {"source": "src/cf", "modules": [{"path": path, "reason": "changed"}],
                "base": "base", "head": "head", "queries": [], "metadata": [], "removedModules": [],
                "requireBslls": True}
        for info in ({}, {"bslls": {"modules": 1}}):
            with self.subTest(info=info):
                summary = report.build(plan, {"analyzerInfo": info, "checked": [path], "findings": []},
                                       {"results": []}, {})
                self.assertEqual(summary["code"], 2)
                self.assertIn("src/cf/" + path, {x.get("file") for x in summary["notChecked"]})

    def test_missing_before_is_a_coverage_gap(self):
        data = json.loads(FIXTURE.read_text(encoding="utf-8"))
        paths = data["paths"]
        missing, clean = paths
        modules = [{"path": path, "status": "M", "reason": "changed"} for path in paths]
        diagnostic = {"code": "ProcedureReturnsValue", "message": "m", "range": {"start": {"line": 0}}}

        def read_module(path):
            return data["moduleText"] if path in paths else None

        def process(args, *, cwd, **_kwargs):
            root = Path(cwd)
            after = root / "src" / "after"
            fileinfos = [
                {"path": (after / path).as_uri(), "diagnostics": [diagnostic] if path == missing else []}
                for path in paths if (after / path).is_file()
            ]
            (root / "out" / "bsl-json.json").write_text(json.dumps({"fileinfos": fileinfos}), encoding="utf-8")
            return CompletedProcess(args, 0)

        with TemporaryDirectory(prefix="otk-coverage-") as work:
            with patch.object(bsl_ls.subprocess, "run", side_effect=process) as analyzer:
                findings, info = bsl_ls.run("unused", work, modules, read_module, read_module)
            self.assertEqual(analyzer.call_count, 2)
        self.assertEqual(findings, [])
        self.assertEqual(info["checkedModules"], [clean])
        self.assertEqual(info["missingModules"], [missing])
        self.assertNotIn("error", info)

        static = {"findings": findings, "analyzerInfo": {"bslls": info}, "checked": paths}
        variants = (("on", False, 2, "BSL LS"), ("auto", False, 0, None), ("auto", True, 2, "CI"))
        for mode, strict, code, verdict in variants:
            with self.subTest(mode=mode, strict=strict):
                plan = {"source": "src/cf", "sourceFormat": "designer-xml", "base": "base", "head": "head",
                        "modules": modules, "queries": [], "removedModules": [], "metadata": []}
                cfg = {"checks": {"analyzers": mode}, "environment": {"analyzer": "bslls"}}
                pipeline._record_contract(plan, pipeline.GateOptions(strict_ci=strict), cfg, checks.Gate(cfg), None)
                summary = report.build(plan, static, {"results": []}, {})
                self.assertEqual(summary["code"], code)
                if verdict:
                    self.assertIn("неполное покрытие обязательной проверки " + verdict, summary["verdict"])
                self.assertEqual([item["file"] for item in summary["notChecked"]], ["src/cf/" + missing])

    def test_static_exit_for_missing_required_module(self):
        from argparse import Namespace

        from otk_1c import cli

        path = "CommonModules/M/Ext/Module.bsl"
        with TemporaryDirectory() as tmp:
            repo = Path(tmp)
            plan = repo / "otk.json"
            plan.write_text(json.dumps({"source": ".", "sourceFormat": "designer-xml",
                                        "modules": [{"path": path, "reason": "changed"}]}), encoding="utf8")
            args = Namespace(repo=str(repo), plan=str(plan), cmd="static")
            cfg = {"project": {}, "checks": {"analyzers": "on"}, "environment": {"analyzer": "bslls"}}
            step = {"findings": [], "analyzerInfo": {"bslls": {"modules": 1}}, "dependents": [],
                    "index": 0, "checks": 0, "analyzers": 0, "apiInfo": {}}
            with (patch.object(cli, "_project", return_value=repo), patch.object(cli, "_cfg", return_value=cfg),
                  patch.object(cli.workspace, "plan_root", return_value=repo),
                  patch.object(cli.config, "detect_extension"), patch.object(cli.pipeline, "static_step",
                                                                             return_value=step)):
                self.assertEqual(cli.cmd_static(args), 2)
                step["findings"] = [{"severity": "error", "module": path, "line": 1, "message": "Ошибка"}]
                self.assertEqual(cli.cmd_static(args), 1)
                step["infra"] = [{"reasonCode": "critical-rule-unchecked"}]
                self.assertEqual(cli.cmd_static(args), 2)
                step["infra"] = []
                step["findings"] = []
                step["analyzerInfo"]["bslls"]["checkedModules"] = [path]
                self.assertEqual(cli.cmd_static(args), 0)

    def test_empty(self):
        self.check_report("empty")

    def test_partial(self):
        self.check_report("partial")

    def test_complete(self):
        self.check_report("complete")


if __name__ == "__main__":
    unittest.main()
