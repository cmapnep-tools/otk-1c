"""Шаг run без загрузки ОТК (--vendor, рабочая база): основная конфигурация, не применённая к БД, и
подтверждение редакции проекта в рабочей базе."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from _fs import rmtree_force
from otk_1c import checks
from otk_1c.errors import InfraError
from otk_1c.gate import runner
from otk_1c.probes.platform import ConfigOps
from otk_1c.probes.revision import RevisionState

BIN = "C:/Program Files/1cv8/8.5.1.1529/bin"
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
        self.repo, self.config_root, self.run_dir = tmp, tmp, tmp / "run"
        self.plan = {"source": ".", "sourceFormat": "designer-xml", "headDir": str(tmp),
                     "modules": [{"path": MODULE, "status": "M", "reason": "changed"}],
                     "removedModules": [], "metadata": []}


class DbConfigTest(unittest.TestCase):
    def apply(self, changed, session=None, rc=0, matches="present", state=None):
        ctx = Ctx(Platform(rc))
        state = state or RevisionState(matches, compared=[MODULE] if matches == "present" else [],
                                       mismatched=[MODULE] if matches == "mismatch" else [],
                                       unchecked=[{"path": MODULE, "reason": "метаданные не сравниваются"}]
                                       if matches == "unknown" else [])
        with mock.patch("otk_1c.gate.runner.db_config_changed", lambda platform, progid: changed), \
                mock.patch("otk_1c.gate.runner.revision.revision_state", lambda *args: state):
            note = runner._apply_db_config(ctx, session)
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
                        self.assertTrue(all(ctx.gate.enabled(n) for n in runner.RUNTIME))
                        continue
                    self.assertIsNotNone(note)
                    self.assertEqual({n["check"] for n in ctx.gate.not_checked}, set(runner.RUNTIME))
                    self.assertFalse(any(ctx.gate.enabled(n) for n in runner.RUNTIME))
                    reasons = [n["reason"] for n in ctx.gate.not_checked]
                    if matches != "present":
                        self.assertTrue(all("база не содержит редакцию проекта" in r for r in reasons))
                        self.assertEqual({n.get("reasonCode") for n in ctx.gate.not_checked}, {"revision-missing"})
                    elif applied is True:
                        self.assertTrue(all("КонфигурацияИзменена" in r for r in reasons))
                        self.assertIn("не обновлена", note)
                    else:
                        self.assertTrue(all("применение конфигурации к БД не проверить (COM)" in r for r in reasons))
                        self.assertIn("COM", note)

    def test_session_unknown_applied_blocks(self):
        """Сбой проверки применения (COM None) теперь тоже блокирует пробы исполнения."""
        ctx, note = self.apply(None, session=object(), matches="present")
        self.assertIn("COM", note)
        self.assertFalse(any(ctx.gate.enabled(n) for n in runner.RUNTIME))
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

        with mock.patch("otk_1c.gate.runner.db_config_changed", lambda platform, progid: False):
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
