"""Допуск рабочей базы без COM. В отчёт о покрытии служебная проба не попадает."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from xml.etree import ElementTree as ET

from otk_1c import checks
from otk_1c.gate import runner
from otk_1c.probes import ib_tools
from otk_1c.probes.executors import com, yaxunit
from test_runner_db_config import MODULE, Platform


class AdmissionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def simulate(self, kind):
        def launch(platform, ws, filters, timeout):
            item, = json.loads((ws / "yax-plan.json").read_text(encoding="utf-8"))
            self.assertIn("КонфигурацияИзменена()", item["expr"])
            token = item["name"].split("|")[1]
            report = ws / "report.xml"
            suite = ET.Element("testsuite", tests="1", skipped="0", failures="0", errors="0",
                               classname=ib_tools.MODULE, package=ib_tools.EXT)
            case = ET.SubElement(suite, "testcase", name=item["name"], context="Сервер")
            if kind == "wrong":
                case.set("name", "old")
            if kind == "client":
                case.set("context", "Клиент")
            if kind == "duplicate":
                suite.append(case)
            if kind == "skipped":
                ET.SubElement(case, "skipped")
            if kind in ("pending", "error"):
                suite.set("errors", "1")
                ET.SubElement(case, "error").text = ("OTK_PENDING_" if kind == "pending" else "error ") + token
            ET.ElementTree(suite).write(report, encoding="utf-8")
            if kind == "invalid":
                report.write_bytes(b"<")
            if kind != "missing":
                (ws / "exit.txt").write_text("1" if kind in ("pending", "error", "failed") else "0")
            return report, None if kind == "timeout" else 0, [], ""

        with patch.object(yaxunit, "launch", launch):
            return yaxunit.application_changed(None, self.root)

    def test_strict_server_result(self):
        self.assertIs(self.simulate("ok"), False)
        self.assertIs(self.simulate("pending"), True)
        for kind in ("timeout", "wrong", "client", "duplicate", "skipped", "invalid", "missing", "failed", "error"):
            with self.subTest(kind=kind):
                self.assertIsNone(self.simulate(kind))

    def test_edt_query(self):
        for state in (True, False, None, "mismatch", "empty"):
            with self.subTest(state=state):
                self.exercise(state)

    def exercise(self, state):
        source = self.root / "CommonModules/М/Module.bsl"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_bytes(b"// new")
        db = Platform(files={MODULE: b"// old" if state == "mismatch" else source.read_bytes()})
        session = Mock(platform=db)
        from otk_1c.sources import layout
        plan = dict(source=".", sourceFormat=layout.EDT.format, modules=[], metadata=[
            {"path": "CommonModules/М/Module.bsl", "status": "M"}], removedModules=[],
            queries=[] if state == "empty" else [
                dict(complete=True, module=MODULE, id="Q", text="ВЫБРАТЬ 1", line=1)],
            contextsAvailable=["Server", "ExternalConnection"], scenarios=[], smoke=[])
        env = dict(preinstalledTools=True, connection="/Ftest", executors={"server": "yaxunit"})
        cfg = {"environment": env, "project": {}, "checks": dict.fromkeys(checks.BY_NAME, "off")}
        cfg["checks"]["queries"] = "on"
        gate = checks.Gate(cfg)
        dest = self.root / str(state)
        dest.mkdir()
        with (
            patch.object(runner, "db_config_changed", side_effect=AssertionError("COM")),
            patch.object(com, "available", side_effect=AssertionError("COM")),
            patch.object(yaxunit, "application_changed", return_value=state) as admission,
            patch.object(yaxunit, "run", return_value=([], "")) as probes,
        ):
            out = runner._run(self.root, plan, cfg, dest, self.root, session=session, gate=gate, log=lambda _: None)
        session.install_tools.assert_not_called()
        self.assertFalse(out["results"])
        self.assertEqual(admission.called, state not in ("mismatch", "empty"))
        self.assertEqual(probes.called, state is False)
        if state == "empty":
            self.assertNotIn("dbAdmission", out)
            self.assertNotIn("/DumpConfigToFiles", db.calls)
        else:
            codes = {True: "base-not-applied", False: None, None: "base-check-failed", "mismatch": "revision-missing"}
            self.assertEqual(out["dbAdmission"]["reasonCode"], codes[state])
            self.assertEqual(bool(gate.not_checked), state is not False)
