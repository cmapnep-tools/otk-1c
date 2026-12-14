import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from otk_1c import checks, config
from otk_1c.gate import decision, pipeline, runner
from otk_1c.probes.executors import com, extended_check
from test_collect import BASE_MODULE
from test_contracts import fill
from test_edt_index import edt_files, write
from test_runner_db_config import MODULE, Platform


def run(parent=False, mode="auto", name="probes-server", rc=0, broken=False, applied=False, matches=False, edt=False):
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d).resolve()
        repo = tmp / "repo"
        repo.mkdir()
        old, new = tmp / "old", tmp / "new"
        before = BASE_MODULE
        after = before.replace("А = 1;", "А = Справочники.НетТакогоСправочника.ПустаяСсылка();" if broken else "А = 2;")
        if edt:
            for folder, text in ((old, before), (new, after)):
                files = {k: v for k, v in edt_files().items() if k.startswith(("Configuration/", "CommonModules/М/"))}
                md = "CommonModules/М/М.mdo"
                files[md] = files[md].replace("<global>true</global>",
                                              "<global>false</global><externalConnection>true</externalConnection>")
                files["CommonModules/М/Module.bsl"] = text
                write(folder, files)
        else:
            fill(old, before)
            fill(new, after)
        cfg = config._merge(
            config.DEFAULTS,
            {
                "environment": {"connection": "/Ftest", "comConnector": "V85.COMConnector"},
                "checks": {n: "off" for n in checks.BY_NAME},
            },
        )
        cfg["checks"].update({name: mode, "metadata": "auto"})
        cfg["checks"]["extcheck"] = "auto" if rc else "off"
        if parent:
            cfg["project"]["parent"] = str(old)
        platform = Platform(rc=rc, files={MODULE: (after if matches else before).encode("utf-8-sig")})
        with (
            patch.object(runner, "Platform", return_value=platform),
            patch.object(extended_check.ExtCheck, "run", return_value=([], None)) as compile_check,
            patch("otk_1c.probes.edt.export", side_effect=AssertionError("unexpected full export")),
            patch.object(runner, "db_config_changed", return_value=applied) as db_check,
            patch.object(com, "available", return_value=(True, "")),
            patch.object(
                com.Com,
                "run",
                return_value=(
                    [
                        dict(
                            executor="com",
                            kind="probe",
                            module=MODULE,
                            owner="M",
                            context="ExternalConnection",
                            outcome="ok",
                            message="",
                            line=None,
                        )
                    ],
                    None,
                ),
            ) as probe,
        ):
            res = pipeline.gate_run(
                repo, cfg, tmp / "run", pipeline.GateOptions(head_dir=new, base_dir=old), log=lambda *x: None
            )
        if rc and mode == "off":
            compile_check.assert_called_once()
        if matches and "/DumpConfigToFiles" in platform.calls:
            db_check.assert_called_once()
        else:
            db_check.assert_not_called()
        return res, probe.called, platform.calls


class TestRevisionBoundary(unittest.TestCase):
    def test_no_query_no_block(self):
        control, _, _ = run(name="queries", mode="off")
        self.assertEqual(control["code"], 0)
        res, called, calls = run(name="queries")
        self.assertEqual(res["code"], 0)
        self.assertNotIn("dbAdmission", res)
        self.assertNotIn("/DumpConfigToFiles", calls)

    def test_other_empty_targets(self):
        for name in ("smoke", "scenarios", "probes-client"):
            with self.subTest(name=name):
                res, called, calls = run(name=name, mode="on")
                self.assertEqual(res["code"], 0)
                self.assertFalse(called)
                self.assertNotIn("/DumpConfigToFiles", calls)

    def test_confirmed_even_if_parent_is_old(self):
        res, called, calls = run(parent=True, matches=True)
        self.assertTrue(called)
        self.assertEqual(res["code"], 0)
        self.assertEqual(calls.count("/DumpConfigToFiles"), 1)

    def test_edt_saved_and_applied(self):
        for applied in (False, True):
            with self.subTest(applied=applied):
                res, called, calls = run(edt=True, matches=applied)
                self.assertFalse(any("копия ИБ" in note for note in res["notes"]))
                self.assertEqual(called, applied, res)
                self.assertEqual(res["dbAdmission"], {
                    "provider": "com" if applied else None,
                    "revision": "present" if applied else "mismatch",
                    "application": "applied" if applied else "not-checked",
                    "reasonCode": None if applied else "revision-missing",
                    "compared": 1, "mismatched": int(not applied), "unchecked": 0,
                })
                self.assertEqual(res["code"], 0 if applied else 2, res)
                self.assertEqual([x for x in calls if x != "unlock"], ["/DumpConfigToFiles"])

    def test_dump_failure_only_matters_for_execution(self):
        res, _, calls = run(mode="off", rc=1)
        self.assertNotIn("/DumpConfigToFiles", calls)
        res, called, calls = run(mode="on", rc=1, broken=True)
        self.assertFalse(called)
        self.assertIn("/DumpConfigToFiles", calls)
        self.assertEqual(res["code"], 2)
        self.assertIn("platform-failed", {i["reasonCode"] for i in res["infra"]})

    def test_application_unknown(self):
        for state, reason in ((True, "base-not-applied"), (None, "base-check-failed")):
            res, called, _ = run(matches=True, applied=state, mode="on")
            self.assertFalse(called)
            self.assertEqual(res["code"], 2)
            self.assertEqual(res["dbAdmission"]["application"], "pending" if state else "unknown")
            self.assertEqual(res["dbAdmission"]["reasonCode"], reason)
            self.assertEqual([x["reasonCode"] for x in res["notChecked"]], [reason])

    def test_infrastructure_has_priority_over_findings(self):
        result = decision.verdict({}, [{"severity": "error"}], {}, {}, ["restore-failed"],
                                  blocked={"revision-missing"})
        self.assertEqual(result, (2, "сбой инфраструктуры"))

if __name__ == "__main__":
    unittest.main(verbosity=2)
