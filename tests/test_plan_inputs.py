"""Свежесть входов сохранённого плана: run не допускает проб по старому диффу."""
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from _fs import rmtree_force
from otk_1c import checks, cli, config
from otk_1c.errors import InfraError
from otk_1c.gate import collect, pipeline, runner
from otk_1c.sources import changes, gitdiff
from test_collect import BASE_MODULE, CONFIG, FLAGS, HEAD_MODULE, run, write

B_MODULE = "Процедура Б() Экспорт\n\tБ = 1;\nКонецПроцедуры\n"
B_AFTER = "Процедура Б() Экспорт\n\tБ = 2;\nКонецПроцедуры\n"
M_PATH = "CommonModules/М/Ext/Module.bsl"
B_PATH = "CommonModules/Н/Ext/Module.bsl"
EMPTY_RUN = {"timings": {}, "notes": [], "results": [],
             "extCheck": {"modules": [], "contexts": [], "coverage": []}}


def fill_dirs(root, m_text, b_text):
    write(root, "Configuration.xml", CONFIG)
    for name, text in (("М", m_text), ("Н", b_text)):
        write(root, f"CommonModules/{name}.xml", FLAGS)
        write(root, f"CommonModules/{name}/Ext/Module.bsl", text)


class PlanInputsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="otk-test-"))
        self.cfg = config._merge(config.DEFAULTS, {"checks": {n: "off" for n in checks.BY_NAME}})

    def tearDown(self):
        rmtree_force(self.tmp)

    def git_repo(self, name="repo"):
        repo = self.tmp / name
        run(self.tmp, "init", "-q", "-b", "master", repo.name)
        run(repo, "config", "user.email", "t@t")
        run(repo, "config", "user.name", "t")
        src = repo / "src" / "cf"
        fill_dirs(src, BASE_MODULE, B_MODULE)
        run(repo, "add", "-A")
        run(repo, "commit", "-q", "-m", "base")
        write(src, M_PATH, HEAD_MODULE)
        return repo, src

    def test_collect_worktree_then_cli_run_rejects_second_module_change(self):
        repo, src = self.git_repo()
        plan_path = self.tmp / "plan" / "otk.json"
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            code = cli.main(["collect", "--repo", str(repo), "--base", "HEAD", "--worktree",
                             "--out", str(plan_path)])
        self.assertEqual(code, 0)
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
        self.assertIsNone(plan["headSha"])
        self.assertTrue(plan["baseSha"])
        self.assertEqual([m["path"] for m in plan["modules"]], [M_PATH])

        write(src, B_PATH, B_AFTER)                     # второй модуль изменён после плана
        with mock.patch("otk_1c.gate.runner._run", side_effect=AssertionError("пробы не должны начинаться")):
            with contextlib.redirect_stdout(io.StringIO()), \
                    contextlib.redirect_stderr(io.StringIO()) as err:
                code = cli.main(["run", "--repo", str(repo), "--plan", str(plan_path)])
        self.assertEqual(code, 2)
        self.assertIn("входы плана изменились", err.getvalue())
        self.assertIn("otk collect", err.getvalue())
        self.assertNotIn("Traceback", err.getvalue())
        self.assertFalse((plan_path.parent / "run.json").exists())

    def test_worktree_plan_rejects_same_file_second_edit(self):
        repo, src = self.git_repo()
        plan = collect.collect(repo, "HEAD", gitdiff.WORKTREE, "src/cf", ["Server"])
        self.assertIn("inputDigest", plan)
        changes.verify_plan_inputs(repo, plan)
        write(src, M_PATH, HEAD_MODULE + "\n// повторная правка\n")   # тот же путь, другое содержимое
        with mock.patch.object(runner, "_run", side_effect=AssertionError("пробы не должны начинаться")):
            with self.assertRaises(InfraError) as error:
                runner.run(repo, plan, self.cfg, self.tmp / "run", repo, log=lambda *_a: None)
        self.assertEqual(error.exception.code, "input-changed")
        self.assertIn("содержимое", str(error.exception))
        self.assertIn("otk collect", str(error.exception))

    def test_dir_plan_rejects_same_file_second_edit(self):
        old, new = self.tmp / "old", self.tmp / "new"
        fill_dirs(old, BASE_MODULE, B_MODULE)
        fill_dirs(new, HEAD_MODULE, B_MODULE)
        plan = collect.collect_dirs(old, new, ["Server"])
        changes.verify_plan_inputs(self.tmp, plan)
        write(new, M_PATH, HEAD_MODULE + "\n// вторая правка\n")      # путь тот же, содержимое другое
        with self.assertRaises(InfraError) as error:
            changes.verify_plan_inputs(self.tmp, plan)
        self.assertEqual(error.exception.code, "input-changed")
        self.assertIn("содержимое", str(error.exception))
        write(new, M_PATH, HEAD_MODULE)
        write(old, M_PATH, BASE_MODULE + "\n// правка «было»\n")      # тот же набор путей, другое «было»
        with self.assertRaises(InfraError) as error:
            changes.verify_plan_inputs(self.tmp, plan)
        self.assertEqual(error.exception.code, "input-changed")
        self.assertIn("содержимое", str(error.exception))

    def test_plan_without_input_digest_is_not_silently_accepted(self):
        repo, _ = self.git_repo()
        plan = collect.collect(repo, "HEAD", gitdiff.WORKTREE, "src/cf", ["Server"])
        legacy = {k: v for k, v in plan.items() if k != "inputDigest"}
        with self.assertRaises(InfraError) as error:
            changes.verify_plan_inputs(repo, legacy)
        self.assertEqual(error.exception.code, "input-changed")
        self.assertIn("без отпечатка", str(error.exception))
        old, new = self.tmp / "old", self.tmp / "new"
        fill_dirs(old, BASE_MODULE, B_MODULE)
        fill_dirs(new, HEAD_MODULE, B_MODULE)
        dir_plan = collect.collect_dirs(old, new, ["Server"])
        dir_legacy = {k: v for k, v in dir_plan.items() if k != "inputDigest"}
        with self.assertRaises(InfraError) as error:
            changes.verify_plan_inputs(self.tmp, dir_legacy)
        self.assertEqual(error.exception.code, "input-changed")
        self.assertIn("без отпечатка", str(error.exception))

    def test_dir_plan_rejects_removed_added_renamed_files(self):
        for mutation in ("delete", "add", "rename"):
            with self.subTest(mutation=mutation):
                old = self.tmp / f"old-{mutation}"
                new = self.tmp / f"new-{mutation}"
                fill_dirs(old, BASE_MODULE, B_MODULE)
                fill_dirs(new, HEAD_MODULE, B_MODULE)
                plan = collect.collect_dirs(old, new, ["Server"])
                if mutation == "delete":
                    (new / M_PATH).unlink()
                elif mutation == "add":
                    write(new, "CommonModules/Новый.xml", FLAGS)
                    write(new, "CommonModules/Новый/Ext/Module.bsl", HEAD_MODULE)
                else:
                    write(new, "CommonModules/М2.xml", FLAGS)
                    target = new / "CommonModules/М2/Ext/Module.bsl"
                    target.parent.mkdir(parents=True, exist_ok=True)
                    (new / M_PATH).rename(target)
                    (new / "CommonModules/М.xml").unlink()
                with self.assertRaises(InfraError) as error:
                    changes.verify_plan_inputs(self.tmp, plan)
                self.assertEqual(error.exception.code, "input-changed")
                self.assertIn("изменились", str(error.exception))

    def test_worktree_plan_rejects_removed_added_renamed_files(self):
        for mutation in ("delete", "add", "rename"):
            with self.subTest(mutation=mutation):
                repo, src = self.git_repo(f"repo-{mutation}")
                plan = collect.collect(repo, "HEAD", gitdiff.WORKTREE, "src/cf", ["Server"])
                if mutation == "delete":
                    (src / M_PATH).unlink()
                elif mutation == "add":
                    write(src, "CommonModules/Новый.xml", FLAGS)
                    write(src, "CommonModules/Новый/Ext/Module.bsl", HEAD_MODULE)
                    run(repo, "add", "-A")
                else:
                    write(src, "CommonModules/М2.xml", FLAGS)
                    target = src / "CommonModules/М2/Ext/Module.bsl"
                    target.parent.mkdir(parents=True, exist_ok=True)
                    (src / M_PATH).rename(target)
                    (src / "CommonModules/М.xml").unlink()
                    run(repo, "add", "-A")
                with self.assertRaises(InfraError) as error:
                    changes.verify_plan_inputs(repo, plan)
                self.assertEqual(error.exception.code, "input-changed")

    def test_empty_dir_diff_still_requires_existing_dirs(self):
        old, new = self.tmp / "old", self.tmp / "new"
        fill_dirs(old, BASE_MODULE, B_MODULE)
        fill_dirs(new, BASE_MODULE, B_MODULE)
        plan = collect.collect_dirs(old, new, ["Server"])
        self.assertEqual(changes.current_changes(self.tmp, plan), [])
        head_only = collect.collect_dirs(None, new, ["Server"])
        changes.verify_plan_inputs(self.tmp, plan)
        changes.verify_plan_inputs(self.tmp, head_only)
        rmtree_force(old)
        with self.assertRaises(InfraError) as error:
            changes.verify_plan_inputs(self.tmp, plan)
        self.assertEqual(error.exception.code, "input-changed")
        self.assertIn("недоступен", str(error.exception))
        rmtree_force(new)
        for candidate in (plan, head_only):
            with self.assertRaises(InfraError) as error:
                changes.verify_plan_inputs(self.tmp, candidate)
            self.assertEqual(error.exception.code, "input-changed")
            self.assertIn("недоступен", str(error.exception))

    def test_unchanged_worktree_plan_runs(self):
        repo, _ = self.git_repo()
        plan = collect.collect(repo, "HEAD", gitdiff.WORKTREE, "src/cf", ["Server"])
        with mock.patch("otk_1c.gate.runner._run", return_value=dict(EMPTY_RUN)) as execute:
            out = runner.run(repo, plan, self.cfg, self.tmp / "run", repo, log=lambda *_a: None)
        self.assertTrue(execute.called)
        self.assertTrue(out["plan"])
        changes.verify_plan_inputs(repo, plan)          # повторно — тот же дифф

    def test_run_checks_inputs_before_platform(self):
        repo, src = self.git_repo()
        plan = collect.collect(repo, "HEAD", gitdiff.WORKTREE, "src/cf", ["Server"])
        write(src, B_PATH, B_AFTER)
        with mock.patch("otk_1c.gate.runner.Platform", side_effect=AssertionError("платформа не нужна")):
            with self.assertRaises(InfraError) as error:
                runner._run(repo, plan, self.cfg, self.tmp / "run", repo, log=lambda *_a: None)
        self.assertEqual(error.exception.code, "input-changed")

    def test_dir_plan_rejects_change_after_collect(self):
        old, new = self.tmp / "old", self.tmp / "new"
        fill_dirs(old, BASE_MODULE, B_MODULE)
        fill_dirs(new, HEAD_MODULE, B_MODULE)
        plan = collect.collect_dirs(old, new, ["Server"])
        self.assertIsNone(plan["headSha"])
        changes.verify_plan_inputs(self.tmp, plan)
        with mock.patch("otk_1c.gate.runner._run", return_value=dict(EMPTY_RUN)) as execute:
            runner.run(self.tmp, plan, self.cfg, self.tmp / "run", self.tmp, log=lambda *_a: None)
        self.assertTrue(execute.called)

        write(new, B_PATH, B_AFTER)
        with mock.patch("otk_1c.gate.runner._run", side_effect=AssertionError("пробы не должны начинаться")):
            with self.assertRaises(InfraError) as error:
                runner.run(self.tmp, plan, self.cfg, self.tmp / "run2", self.tmp, log=lambda *_a: None)
        self.assertEqual(error.exception.code, "input-changed")
        self.assertIn("otk collect", str(error.exception))

        gone = {**plan, "headDir": str(self.tmp / "нет")}
        with self.assertRaises(InfraError) as error:
            changes.verify_plan_inputs(self.tmp, gone)
        self.assertEqual(error.exception.code, "input-changed")

    def test_gate_worktree_plan_uses_snapshot(self):
        repo, src = self.git_repo()
        cfg = config._merge(config.load(repo), {"checks": {"bslls": "off", "platform-api": "off"}})
        run_dir = self.tmp / "gate-plan"
        run_dir.mkdir()
        plan, _ = pipeline._plan_step(repo, cfg, run_dir, pipeline.GateOptions("HEAD", worktree=True),
                                      checks.Gate(cfg), None, {}, lambda _message: None)
        self.assertTrue(plan["headSha"])                # снимок рабочего дерева в коммит
        self.assertIsNone(changes.current_changes(repo, plan))
        write(src, B_PATH, B_AFTER)                     # правка после снимка не ломает план gate
        changes.verify_plan_inputs(repo, plan)


if __name__ == "__main__":
    unittest.main()
