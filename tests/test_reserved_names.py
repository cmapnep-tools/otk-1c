"""Зарезервированные имена расширений ОТК отклоняются до любой загрузки и до открытия рабочей базы."""
import contextlib
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from _fs import rmtree_force
from otk_1c import checks, config
from otk_1c.errors import InfraError
from otk_1c.gate import pipeline, runner
from otk_1c.probes import build, ib_tools, userbase
from otk_1c.probes.executors import scenarios

RESERVED = ("otk", "YAXUNIT", "otk_check", "otkc_control", "otk_avail")


class ExplodingPlatform:
    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        def explode(*args, **kwargs):
            self.calls.append((name, args, kwargs))
            raise AssertionError(f"платформа вызвана: {name}")
        return explode


class ReservedNamesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="otk-test-"))

    def tearDown(self):
        rmtree_force(self.tmp)

    def test_reserved_case_insensitive(self):
        for name in RESERVED:
            for variant in (name, name.upper(), name.lower(), name.swapcase()):
                with self.subTest(variant=variant):
                    self.assertEqual(ib_tools.reserved_name(variant), name.lower())
                    with self.assertRaises(InfraError) as error:
                        ib_tools.check_name(variant, what="сценарное расширение")
                    self.assertEqual(error.exception.code, "config-invalid")
                    self.assertIn(variant, str(error.exception))
                    self.assertIn(name.lower(), str(error.exception))
        for name in ("Расш", "otk2", "my_otk", "", None, 42):
            with self.subTest(name=name):
                self.assertIsNone(ib_tools.reserved_name(name))
                ib_tools.check_name(name)

    def test_scenario_install_rejects_before_load(self):
        platform = ExplodingPlatform()
        run_dir = self.tmp / "run"
        extensions = [{"name": "Тесты", "dir": "tests/cfe/Тесты"},
                      {"name": "OTK_CHECK", "dir": "tests/cfe/Плохое"}]
        with self.assertRaises(InfraError) as error:
            scenarios.install(platform, run_dir, self.tmp, extensions)
        self.assertEqual(error.exception.code, "config-invalid")
        self.assertEqual(platform.calls, [])
        self.assertFalse((run_dir / "scenarios-state.json").exists())

    def test_scenario_run_rejects_before_tools_and_guard(self):
        calls = []
        platform = ExplodingPlatform()

        def ensure_tools():
            calls.append("ensure_tools")

        session = SimpleNamespace(guard=lambda *a, **k: calls.append(("guard", a)))
        ctx = SimpleNamespace(plan={"scenarioExtensions": [{"name": "OtK_Avail", "dir": "tests/cfe/Тесты"}]},
                              run_dir=self.tmp / "run", tree_root=self.tmp, platform=platform,
                              tools_conflict=False, ensure_tools=ensure_tools, session=session,
                              gate=checks.Gate({"checks": {}}), log=lambda *_a: None)
        with self.assertRaises(InfraError) as error:
            scenarios.Scenarios().run(ctx, [{"extension": "OtK_Avail", "module": "М", "name": "Т", "matched": []}])
        self.assertEqual(error.exception.code, "config-invalid")
        self.assertEqual(calls, [])
        self.assertEqual(platform.calls, [])

    def test_runner_rejects_scenario_and_project_extension_before_session(self):
        for label, plan, cfg in (
            ("scenario", {"scenarioExtensions": [{"name": "YAXUNIT", "dir": "tests/Тесты"}]},
             config._merge(config.DEFAULTS, {"checks": {n: "off" for n in checks.BY_NAME}})),
            ("project", {},
             config._merge(config.DEFAULTS, {"project": {"extension": "OtK"},
                                             "environment": {"connection": "/Ftest"},
                                             "checks": {n: "off" for n in checks.BY_NAME}})),
        ):
            with self.subTest(label):
                calls = []
                with (
                    mock.patch.object(runner, "Platform",
                                      side_effect=AssertionError("платформа не должна открываться")),
                    mock.patch.object(runner.userbase, "Session",
                                      side_effect=AssertionError("сеанс не должен открываться")),
                ):
                    with self.assertRaises(InfraError) as error:
                        runner.run(self.tmp, plan, cfg, self.tmp / f"run-{label}", self.tmp,
                                   log=lambda *_a: None)
                self.assertEqual(error.exception.code, "config-invalid")
                self.assertIn("служебным расширением", str(error.exception))
                self.assertEqual(calls, [])

    def test_load_project_extension_rejects_before_guard(self):
        platform = ExplodingPlatform()
        session = userbase.Session(platform, self.tmp / "run")
        with self.assertRaises(InfraError) as error:
            session.load_project_extension(self.tmp / "dump", "YaxUnit")
        self.assertEqual(error.exception.code, "config-invalid")
        self.assertEqual(session.guarded, [])
        self.assertEqual(platform.calls, [])

    def test_designer_step_rejects_before_platform_and_build(self):
        cfg = {"environment": {"ib": str(self.tmp / "ib")},
               "project": {"source": "src", "extension": "otk"}}
        run_dir = self.tmp / "run"
        run_dir.mkdir()
        with (
            mock.patch.object(pipeline, "Platform", side_effect=AssertionError("платформа не нужна")),
            mock.patch.object(pipeline.build_mod, "build", side_effect=AssertionError("сборка не нужна")),
            mock.patch.object(pipeline.build_mod, "build_dirs", side_effect=AssertionError("сборка не нужна")),
        ):
            out = pipeline.designer_step(self.tmp, cfg, run_dir, {"source": "src", "headSha": "abc"},
                                         False, log=lambda *_a: None)
        self.assertFalse(out["ran"])
        self.assertEqual([i["reasonCode"] for i in out["infra"]], ["config-invalid"])
        self.assertIn("служебным расширением", out["infra"][0]["message"])

    def test_build_rejects_reserved_extension_before_any_platform_call(self):
        platform = ExplodingPlatform()
        with self.assertRaises(InfraError) as error:
            build.build(self.tmp, "sha", "src", self.tmp, platform, self.tmp / "run", extension="OtKc_Control")
        self.assertEqual(error.exception.code, "config-invalid")
        self.assertEqual(platform.calls, [])
        with self.assertRaises(InfraError) as error:
            build.build_dirs({"headDir": str(self.tmp), "sourceFormat": "designer-xml"}, platform,
                             self.tmp / "run", extension="OTK_AVAIL")
        self.assertEqual(error.exception.code, "config-invalid")
        self.assertEqual(platform.calls, [])

    def test_vendor_rejects_reserved_extension_before_vendor_prepare(self):
        cfg = config._merge(config.DEFAULTS, {"project": {"extension": "otk"},
                                              "environment": {"ib": str(self.tmp / "ib")},
                                              "checks": {n: "off" for n in checks.BY_NAME}})
        with mock.patch.object(pipeline.vendor_mod, "prepare",
                               side_effect=AssertionError("vendor.prepare не должен вызываться")):
            with self.assertRaises(InfraError) as error:
                pipeline._gate_run(self.tmp, cfg, self.tmp / "run", pipeline.GateOptions(vendor=True),
                                   lambda *_a: None, contextlib.ExitStack(), None)
        self.assertEqual(error.exception.code, "config-invalid")
        self.assertIn("служебным расширением", str(error.exception))

    def test_normal_extension_name_passes(self):
        ib_tools.check_name("Расш", what="расширение проекта")
        cfg = config._merge(config.DEFAULTS, {"project": {"extension": "Расш"},
                                              "checks": {n: "off" for n in checks.BY_NAME}})
        empty = {"timings": {}, "notes": [], "results": []}
        with mock.patch.object(runner, "_run", return_value=dict(empty)) as execute:
            runner.run(self.tmp, {"modules": []}, cfg, self.tmp / "run", self.tmp, log=lambda *_a: None)
        self.assertTrue(execute.called)


if __name__ == "__main__":
    unittest.main()
