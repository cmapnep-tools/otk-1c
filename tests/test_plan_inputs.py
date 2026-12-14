"""Свежесть входов сохранённого плана: run не допускает проб по старому диффу."""
import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from _fs import rmtree_force
from otk_1c import checks, cli, config, model
from otk_1c.errors import InfraError
from otk_1c.gate import collect, pipeline, runner
from otk_1c.sources import changes, gitdiff
from test_collect import BASE_MODULE, CONFIG, FLAGS, HEAD_MODULE, run, write

B_MODULE = "Процедура Б() Экспорт\n\tБ = 1;\nКонецПроцедуры\n"
B_AFTER = "Процедура Б() Экспорт\n\tБ = 2;\nКонецПроцедуры\n"
M_PATH = "CommonModules/М/Ext/Module.bsl"
B_PATH = "CommonModules/Н/Ext/Module.bsl"
CLIENT_FLAGS = (FLAGS.replace("<Server>true</Server>", "<Server>false</Server>")
                .replace("<ClientManagedApplication>false</ClientManagedApplication>",
                         "<ClientManagedApplication>true</ClientManagedApplication>"))
EXT_CONFIG = ('<Configuration><Properties><ScriptVariant>Russian</ScriptVariant>'
              '<ConfigurationExtensionPurpose>AddOn</ConfigurationExtensionPurpose></Properties></Configuration>')
ADOPTED = '<CommonModule><Properties><ObjectBelonging>Adopted</ObjectBelonging></Properties></CommonModule>'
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
        for dir_legacy in ({k: v for k, v in dir_plan.items() if k != "inputDigest"},
                           {k: v for k, v in dir_plan.items() if k != "inputPaths"}):
            with self.subTest(keys=sorted(k for k in dir_plan if k not in dir_legacy)):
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

    def test_dir_plan_rejects_metadata_changed_in_both_dirs_outside_diff(self):
        """Set Server in both base and head metadata without touching BSL: diff and content digest of changed
        files stay the same, but collect read the metadata for contexts — old plan must be rejected."""
        old, new = self.tmp / "old", self.tmp / "new"
        fill_dirs(old, BASE_MODULE, B_MODULE)
        fill_dirs(new, HEAD_MODULE, B_MODULE)
        write(old, "CommonModules/М.xml", CLIENT_FLAGS)
        write(new, "CommonModules/М.xml", CLIENT_FLAGS)
        plan = collect.collect_dirs(old, new, ["Server", "ThinClient"])
        self.assertIn("CommonModules/М.xml", plan["inputPaths"])
        module = next(m for m in plan["modules"] if m["path"] == M_PATH)
        self.assertNotIn("Server", module["contexts"])
        self.assertIn("ThinClient", module["contexts"])
        write(old, "CommonModules/М.xml", FLAGS)                # тот же файл в обоих каталогах: не в диффе
        write(new, "CommonModules/М.xml", FLAGS)
        self.assertEqual(changes.current_changes(self.tmp, plan), [("M", M_PATH)])
        fresh = collect.collect_dirs(old, new, ["Server", "ThinClient"])
        self.assertIn("Server", next(m for m in fresh["modules"] if m["path"] == M_PATH)["contexts"])
        with mock.patch.object(runner, "_run", side_effect=AssertionError("пробы не должны начинаться")):
            with self.assertRaises(InfraError) as error:
                runner.run(self.tmp, plan, self.cfg, self.tmp / "run-meta", self.tmp, log=lambda *_a: None)
        self.assertEqual(error.exception.code, "input-changed")
        self.assertIn("содержимое", str(error.exception))
        self.assertIn("otk collect", str(error.exception))

    def test_parent_plan_rejects_parent_change_after_collect(self):
        """Флаги заимствованного общего модуля читаются из родителя: изменение Server в родителе после
        collect с --parent отклоняет старый план до открытия базы и проб."""
        parent, ext = self.tmp / "main", self.tmp / "ext"
        write(parent, "Configuration.xml", CONFIG)
        write(parent, "CommonModules/М.xml", CLIENT_FLAGS)
        write(ext, "Configuration.xml", EXT_CONFIG)
        write(ext, "CommonModules/М.xml", ADOPTED)
        write(ext, "CommonModules/М/Ext/Module.bsl", HEAD_MODULE)
        plan = collect.collect_dirs(None, ext, ["Server", "ThinClient"], parent=parent)
        self.assertIn("CommonModules/М.xml", plan["parentPaths"])
        self.assertIn("Configuration.xml", plan["parentPaths"])
        module = next(m for m in plan["modules"] if m["path"] == M_PATH)
        self.assertNotIn("Server", module["contexts"])
        self.assertIn("ThinClient", module["contexts"])
        changes.verify_plan_inputs(self.tmp, plan, parent=parent)     # неизменный родитель — план годен
        write(parent, "CommonModules/М.xml", FLAGS)                  # Server включён в родителе
        fresh = collect.collect_dirs(None, ext, ["Server", "ThinClient"], parent=parent)
        self.assertIn("Server", next(m for m in fresh["modules"] if m["path"] == M_PATH)["contexts"])
        cfg = config._merge(self.cfg, {"project": {"parent": str(parent)}})
        with mock.patch.object(runner, "_run", side_effect=AssertionError("пробы не должны начинаться")):
            with self.assertRaises(InfraError) as error:
                runner.run(self.tmp, plan, cfg, self.tmp / "run-parent", self.tmp, log=lambda *_a: None)
        self.assertEqual(error.exception.code, "input-changed")
        self.assertIn("изменились", str(error.exception))
        self.assertIn("основной конфигурации", str(error.exception))
        self.assertIn("otk collect", str(error.exception))

    def test_worktree_extension_plan_rejects_parent_change(self):
        """Отдельный git-план расширения (--worktree) тоже привязан к прочитанным входам родителя."""
        parent = self.tmp / "parent-wt"
        write(parent, "Configuration.xml", CONFIG)
        write(parent, "CommonModules/М.xml", CLIENT_FLAGS)
        repo = self.tmp / "repo-wt-parent"
        run(self.tmp, "init", "-q", "-b", "master", repo.name)
        run(repo, "config", "user.email", "t@t")
        run(repo, "config", "user.name", "t")
        src = repo / "cf"
        write(src, "Configuration.xml", EXT_CONFIG)
        write(src, "CommonModules/М.xml", ADOPTED)
        write(src, "CommonModules/М/Ext/Module.bsl", BASE_MODULE)
        run(repo, "add", "-A")
        run(repo, "commit", "-q", "-m", "base")
        write(src, M_PATH, HEAD_MODULE)
        plan = collect.collect(repo, "HEAD", gitdiff.WORKTREE, "cf", ["Server", "ThinClient"], parent=parent)
        self.assertIn("CommonModules/М.xml", plan["parentPaths"])
        self.assertEqual(next(m for m in plan["modules"] if m["path"] == M_PATH)["contexts"],
                         ["ThinClient", "ExternalConnection"])
        changes.verify_plan_inputs(repo, plan, parent=parent)
        write(parent, "CommonModules/М.xml", FLAGS)
        cfg = config._merge(self.cfg, {"project": {"parent": str(parent)}})
        with mock.patch.object(runner, "_run", side_effect=AssertionError("пробы не должны начинаться")):
            with self.assertRaises(InfraError) as error:
                runner.run(repo, plan, cfg, self.tmp / "run-wt-parent", repo, log=lambda *_a: None)
        self.assertEqual(error.exception.code, "input-changed")
        self.assertIn("изменились", str(error.exception))
        self.assertIn("основной конфигурации", str(error.exception))

    def test_parent_case_sensitive_dirs_use_samefile_identity(self):
        """На Windows каталог NTFS может быть чувствителен к регистру: Main и main — разные выгрузки. Привязка
        плана сравнивает идентичность каталогов через samefile, а не normcase; подмена Main на main (у main включён
        Server) отклоняется input-changed до проб. На обычной ФС различие эмулируется подменой samefile."""
        base = self.tmp / "case"
        upper, lower = base / "Main", base / "main"
        write(upper, "Configuration.xml", CONFIG)
        write(upper, "CommonModules/М.xml", CLIENT_FLAGS)
        ext = self.tmp / "case-ext"
        write(ext, "Configuration.xml", EXT_CONFIG)
        write(ext, "CommonModules/М.xml", ADOPTED)
        write(ext, M_PATH, HEAD_MODULE)
        plan = collect.collect_dirs(None, ext, ["Server", "ThinClient"], parent=upper)
        self.assertEqual(Path(plan["parentDir"]), upper.resolve())
        try:
            lower.mkdir()
            distinct = True
        except FileExistsError:
            distinct = False
        if distinct:
            write(lower, "Configuration.xml", CONFIG)
            write(lower, "CommonModules/М.xml", FLAGS)
        cfg = config._merge(self.cfg, {"project": {"parent": str(lower)}})
        if distinct:
            samefile_patch = mock.patch.object(changes.os.path, "samefile", wraps=os.path.samefile)
        else:
            samefile_patch = mock.patch.object(changes.os.path, "samefile", return_value=False)
        with samefile_patch as samefile, \
                mock.patch.object(runner, "_run", side_effect=AssertionError("пробы не должны начинаться")), \
                mock.patch.object(runner, "Platform", side_effect=AssertionError("платформа не нужна")), \
                mock.patch.object(runner.userbase, "Session", side_effect=AssertionError("сеанс не нужен")):
            with self.assertRaises(InfraError) as error:
                runner.run(self.tmp, plan, cfg, self.tmp / "run-case", self.tmp, log=lambda *_a: None)
        self.assertEqual(error.exception.code, "input-changed")
        self.assertIn("не совпадает", str(error.exception))
        self.assertIn("основной конфигурации", str(error.exception))
        self.assertTrue(samefile.called)

    def test_parent_digest_uses_runtime_parent_path(self):
        """Отпечаток входов родителя считается по разрешённому каталогу запуска, который получает исполнение, а
        не по строке parentDir плана: при разных флагах в B проверка читает B и даёт input-changed."""
        ext = self.tmp / "path-ext"
        write(ext, "Configuration.xml", EXT_CONFIG)
        write(ext, "CommonModules/М.xml", ADOPTED)
        write(ext, M_PATH, HEAD_MODULE)
        main_a, main_b = self.tmp / "path-a", self.tmp / "path-b"
        for directory, flags in ((main_a, CLIENT_FLAGS), (main_b, FLAGS)):
            write(directory, "Configuration.xml", CONFIG)
            write(directory, "CommonModules/М.xml", flags)
        plan = collect.collect_dirs(None, ext, ["Server", "ThinClient"], parent=main_a)
        with mock.patch.object(changes.os.path, "samefile", return_value=True) as samefile:
            with self.assertRaises(InfraError) as error:
                changes.verify_plan_inputs(self.tmp, plan, parent=main_b)
        self.assertTrue(samefile.called)
        self.assertEqual(error.exception.code, "input-changed")
        self.assertIn("изменились", str(error.exception))
        self.assertIn("основной конфигурации", str(error.exception))

    def test_parent_binding_accepts_same_dir_spellings_and_parent_digest(self):
        """Тот же каталог в разном написании (абсолютный/относительный, . и .., symlink) — одна выгрузка;
        parentDigest пропускает сверку содержимого, но не чужой путь; без явного parent входы сверяются по
        parentDir плана, несуществующий путь — отказ input-changed."""
        ext = self.tmp / "same-ext"
        write(ext, "Configuration.xml", EXT_CONFIG)
        write(ext, "CommonModules/М.xml", ADOPTED)
        write(ext, M_PATH, HEAD_MODULE)
        main = self.tmp / "same-main"
        write(main, "Configuration.xml", CONFIG)
        write(main, "CommonModules/М.xml", CLIENT_FLAGS)
        plan = collect.collect_dirs(None, ext, ["Server", "ThinClient"], parent=main)
        sub = main / "sub"
        sub.mkdir()
        variants = {"absolute": main.resolve(), "dot": main / ".", "dotdot": sub / ".."}
        cwd = Path.cwd()
        os.chdir(self.tmp)
        try:
            variants["relative"] = "same-main"
            for label, variant in variants.items():
                with self.subTest(variant=label):
                    changes.verify_plan_inputs(self.tmp, plan, parent=variant)
        finally:
            os.chdir(cwd)
        link = self.tmp / "same-link"
        try:
            os.symlink(main, link, target_is_directory=True)
        except (OSError, NotImplementedError):
            link = None
        if link is not None:
            changes.verify_plan_inputs(self.tmp, plan, parent=link)
        missing = self.tmp / "same-missing"
        with self.assertRaises(InfraError) as error:
            changes.verify_plan_inputs(self.tmp, plan, parent=missing)
        self.assertEqual(error.exception.code, "input-changed")
        self.assertIn("не совпадает", str(error.exception))

        changes.verify_plan_inputs(self.tmp, plan)                 # старый вызов без parent — по parentDir
        write(main, "CommonModules/М.xml", FLAGS)
        with self.assertRaises(InfraError) as error:
            changes.verify_plan_inputs(self.tmp, plan)
        self.assertIn("изменились", str(error.exception))

        snapshot = {**plan, "parentDigest": "gate-snapshot"}
        changes.verify_plan_inputs(self.tmp, snapshot, parent=main)  # снимок gate сверяет содержимое сам
        other = self.tmp / "same-other"
        write(other, "Configuration.xml", CONFIG)
        write(other, "CommonModules/М.xml", FLAGS)
        with self.assertRaises(InfraError) as error:
            changes.verify_plan_inputs(self.tmp, snapshot, parent=other)
        self.assertEqual(error.exception.code, "input-changed")
        self.assertIn("не совпадает", str(error.exception))

    def test_cli_run_rejects_parent_path_switch(self):
        """Проверка и исполнение используют один разрешённый каталог родителя: подмена пути A на B в --parent
        или project.parent отклоняет старый план до открытия платформы и сеанса, а не проверяет файлы A."""
        repo = self.tmp / "cli-repo"
        repo.mkdir()
        ext = self.tmp / "cli-ext"
        write(ext, "Configuration.xml", EXT_CONFIG)
        write(ext, "CommonModules/М.xml", ADOPTED)
        write(ext, M_PATH, HEAD_MODULE)
        main_a, main_b = self.tmp / "main-a", self.tmp / "main-b"
        for directory, flags in ((main_a, CLIENT_FLAGS), (main_b, FLAGS)):
            write(directory, "Configuration.xml", CONFIG)
            write(directory, "CommonModules/М.xml", flags)
        plan_path = self.tmp / "cli-plan" / "otk.json"
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            code = cli.main(["collect", "--repo", str(repo), "--dir", str(ext),
                             "--parent", str(main_a), "--out", str(plan_path)])
        self.assertEqual(code, 0)
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
        self.assertEqual(Path(plan["parentDir"]), main_a.resolve())
        module = next(m for m in plan["modules"] if m["path"] == M_PATH)
        self.assertNotIn("Server", module["contexts"])
        fresh = collect.collect_dirs(None, ext, ["Server", "ThinClient"], parent=main_b)
        self.assertIn("Server", next(m for m in fresh["modules"] if m["path"] == M_PATH)["contexts"])

        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
            code = cli.main(["static", "--repo", str(repo), "--plan", str(plan_path), "--parent", str(main_b)])
        self.assertEqual(code, 2)
        self.assertIn("не совпадает", err.getvalue())
        self.assertIn("основной конфигурации", err.getvalue())
        self.assertFalse((plan_path.parent / "static.json").exists())

        relative_b = Path(os.path.relpath(main_b, repo)).as_posix()
        for label, setup, argv in (
            ("cli-parent", None, ["--parent", str(main_b)]),
            ("config-parent", f'[project]\nparent = "{relative_b}"\n', []),
        ):
            with self.subTest(label=label):
                toml = repo / "otk.toml"
                if setup is not None:
                    toml.write_text(setup, encoding="utf-8")
                elif toml.exists():
                    toml.unlink()
                with mock.patch.object(runner, "_run", side_effect=AssertionError("пробы не должны начинаться")), \
                        mock.patch.object(runner, "Platform", side_effect=AssertionError("платформа не нужна")), \
                        mock.patch.object(runner.userbase, "Session", side_effect=AssertionError("сеанс не нужен")), \
                        contextlib.redirect_stdout(io.StringIO()), \
                        contextlib.redirect_stderr(io.StringIO()) as err:
                    code = cli.main(["run", "--repo", str(repo), "--plan", str(plan_path), *argv])
                self.assertEqual(code, 2)
                self.assertNotIn("Traceback", err.getvalue())
                self.assertIn("не совпадает", err.getvalue())
                self.assertIn("основной конфигурации", err.getvalue())
                self.assertIn("otk collect", err.getvalue())
                self.assertFalse((plan_path.parent / "run.json").exists())

    def test_cli_rejects_plan_without_parent_fields_and_missing_parent(self):
        """Старый план расширения без полей родителя при настроенном parent отклоняется с просьбой пересчитать
        план; план с родителем при запуске без родителя тоже отклоняется, а не проверяется молча."""
        repo = self.tmp / "cli-old-repo"
        repo.mkdir()
        ext = self.tmp / "cli-old-ext"
        write(ext, "Configuration.xml", EXT_CONFIG)
        write(ext, "CommonModules/М.xml", ADOPTED)
        write(ext, M_PATH, HEAD_MODULE)
        main = self.tmp / "main-old"
        write(main, "Configuration.xml", CONFIG)
        write(main, "CommonModules/М.xml", FLAGS)
        plan_path = self.tmp / "cli-old-plan" / "otk.json"
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            code = cli.main(["collect", "--repo", str(repo), "--dir", str(ext),
                             "--parent", str(main), "--out", str(plan_path)])
        self.assertEqual(code, 0)
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
        old_path = plan_path.with_name("old.json")
        old_path.write_text(json.dumps({k: v for k, v in plan.items()
                                        if k not in ("parentDir", "parentPaths", "parentInputDigest")},
                                       ensure_ascii=False), encoding="utf-8")
        relative_main = Path(os.path.relpath(main, repo)).as_posix()
        toml = repo / "otk.toml"
        for label, target, expect in (
            ("missing-run-parent", plan_path, "запуск без основной конфигурации"),
            ("legacy-plan", old_path, "без отпечатка входов основной конфигурации"),
        ):
            if label == "legacy-plan":
                toml.write_text(f'[project]\nparent = "{relative_main}"\n', encoding="utf-8")
            elif toml.exists():
                toml.unlink()
            with self.subTest(label=label), \
                    mock.patch.object(runner, "_run", side_effect=AssertionError("пробы не должны начинаться")), \
                    mock.patch.object(runner, "Platform", side_effect=AssertionError("платформа не нужна")), \
                    mock.patch.object(runner.userbase, "Session", side_effect=AssertionError("сеанс не нужен")), \
                    contextlib.redirect_stdout(io.StringIO()), \
                    contextlib.redirect_stderr(io.StringIO()) as err:
                code = cli.main(["run", "--repo", str(repo), "--plan", str(target)])
            self.assertEqual(code, 2)
            self.assertNotIn("Traceback", err.getvalue())
            self.assertIn(expect, err.getvalue())
            self.assertIn("otk collect", err.getvalue())
            self.assertIn("gate", err.getvalue())

    def test_cli_collect_parent_relative_to_cwd_and_missing_error(self):
        """Относительный --parent разрешается от текущего каталога (как остальные пути CLI), а не от --repo;
        несуществующий или неразрешимый родитель — ошибка collect, а не молчаливый запуск без него."""
        other = self.tmp / "cwd-other"
        other.mkdir()
        main_dir = other / "main"
        write(main_dir, "Configuration.xml", CONFIG)
        write(main_dir, "CommonModules/М.xml", FLAGS)
        repo = self.tmp / "repo-rel"
        repo.mkdir()
        ext = self.tmp / "ext-rel"
        write(ext, "Configuration.xml", EXT_CONFIG)
        write(ext, "CommonModules/М.xml", ADOPTED)
        write(ext, M_PATH, HEAD_MODULE)
        plan_path = self.tmp / "rel-plan.json"
        cwd = Path.cwd()
        os.chdir(other)
        try:
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                code = cli.main(["collect", "--repo", str(repo), "--dir", str(ext),
                                 "--parent", "main", "--out", str(plan_path)])
            self.assertEqual(code, 0)
            plan = json.loads(plan_path.read_text(encoding="utf-8"))
            self.assertEqual(Path(plan["parentDir"]), main_dir.resolve())
            self.assertIn("CommonModules/М.xml", plan["parentPaths"])
            self.assertIn("Server", next(m for m in plan["modules"] if m["path"] == M_PATH)["contexts"])
            with mock.patch.object(runner, "_run", return_value=dict(EMPTY_RUN)) as execute, \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                code = cli.main(["run", "--repo", str(repo), "--plan", str(plan_path), "--parent", "main"])
            self.assertEqual(code, 0)
            self.assertTrue(execute.called)

            missing = self.tmp / "missing-plan.json"
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
                code = cli.main(["collect", "--repo", str(repo), "--dir", str(ext),
                                 "--parent", "missing", "--out", str(missing)])
            self.assertEqual(code, 2)
            self.assertIn("нет файла конфигурации", err.getvalue())
            self.assertFalse(missing.exists())

            (repo / "otk.toml").write_text('[project]\nparent = "нет-такой"\n', encoding="utf-8")
            configured = self.tmp / "configured-missing.json"
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
                code = cli.main(["collect", "--repo", str(repo), "--dir", str(ext), "--out", str(configured)])
            self.assertEqual(code, 2)
            self.assertIn("нет файла конфигурации", err.getvalue())
            self.assertFalse(configured.exists())
        finally:
            os.chdir(cwd)

    def test_worktree_plan_nested_source_paths_strip_prefix_once(self):
        """Выгрузка с префиксом (source = src или cf) и одноимённый вложенный каталог: префикс снимается один
        раз в collect и при сверке, поэтому свежий план не отклоняет сам себя."""
        for source in ("src", "cf"):
            with self.subTest(source=source):
                repo = self.tmp / f"repo-prefix-{source}"
                run(self.tmp, "init", "-q", "-b", "master", repo.name)
                run(repo, "config", "user.email", "t@t")
                run(repo, "config", "user.name", "t")
                root = repo / source
                write(root, "Configuration.xml", CONFIG)
                write(root, f"{source}/fixture.txt", "one")
                write(root, "CommonModules/М.xml", FLAGS)
                write(root, "CommonModules/М/Ext/Module.bsl", BASE_MODULE)
                run(repo, "add", "-A")
                run(repo, "commit", "-q", "-m", "base")
                write(root, f"{source}/fixture.txt", "two")
                write(root, M_PATH, HEAD_MODULE)
                plan = collect.collect(repo, "HEAD", gitdiff.WORKTREE, source, ["Server"])
                self.assertEqual([m["path"] for m in plan["modules"]], [M_PATH])
                self.assertEqual([m["path"] for m in plan["metadata"]], [f"{source}/fixture.txt"])
                self.assertIn("CommonModules/М.xml", plan["inputPaths"])
                changes.verify_plan_inputs(repo, plan)
                write(root, f"{source}/fixture.txt", "three")
                with self.assertRaises(InfraError) as error:
                    changes.verify_plan_inputs(repo, plan)
                self.assertEqual(error.exception.code, "input-changed")

    def test_worktree_plan_rejects_metadata_outside_diff(self):
        """Worktree plan reads module metadata even when it is absent from the diff; a new untracked metadata
        file changes the plan inputs while git diff still reports only the changed module."""
        repo = self.tmp / "repo-meta"
        run(self.tmp, "init", "-q", "-b", "master", repo.name)
        run(repo, "config", "user.email", "t@t")
        run(repo, "config", "user.name", "t")
        src = repo / "src" / "cf"
        write(src, "Configuration.xml", CONFIG)
        write(src, M_PATH, BASE_MODULE)                         # описания общего модуля пока нет
        run(repo, "add", "-A")
        run(repo, "commit", "-q", "-m", "base")
        write(src, M_PATH, HEAD_MODULE)
        plan = collect.collect(repo, "HEAD", gitdiff.WORKTREE, "src/cf", ["Server", "ThinClient"])
        self.assertIn("CommonModules/М.xml", plan["inputPaths"])
        self.assertEqual(next(m for m in plan["modules"] if m["path"] == M_PATH)["contexts"], [])
        write(src, "CommonModules/М.xml", FLAGS)                # неотслеживаемый файл вне git diff
        self.assertEqual(changes.current_changes(repo, plan), [("M", M_PATH)])
        with mock.patch.object(runner, "_run", side_effect=AssertionError("пробы не должны начинаться")):
            with self.assertRaises(InfraError) as error:
                runner.run(repo, plan, self.cfg, self.tmp / "run-meta", repo, log=lambda *_a: None)
        self.assertEqual(error.exception.code, "input-changed")
        self.assertIn("содержимое", str(error.exception))

    def test_file_hash_never_opens_special_files(self):
        import os

        directory = self.tmp / "dir"
        directory.mkdir()
        self.assertTrue(changes._file_hash(directory).startswith("special:"))
        self.assertEqual(changes._file_hash(self.tmp / "нет"), "")
        file = self.tmp / "file"
        file.write_text("x", encoding="utf-8")
        try:
            link = self.tmp / "link"
            link.symlink_to(file)
        except (OSError, NotImplementedError):
            link = None
        if link is not None:
            self.assertEqual(changes._file_hash(link), changes._file_hash(file))
        if hasattr(os, "mkfifo"):
            fifo = self.tmp / "fifo"
            os.mkfifo(fifo)
            self.assertTrue(changes._file_hash(fifo).startswith("special:"))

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

    def test_worktree_save_during_diff(self):
        repo, src = self.git_repo()
        original = gitdiff.fill_lines_batch

        def save(*args):
            original(*args)
            write(src, M_PATH, HEAD_MODULE + "\n// changed")

        with mock.patch.object(gitdiff, "fill_lines_batch", save), self.assertRaises(InfraError) as error:
            collect.collect(repo, "HEAD", gitdiff.WORKTREE, "src/cf", ["Server"])
        self.assertEqual(error.exception.code, "input-changed")

    def test_parent_save_during_collect(self):
        parent, ext = self.tmp / "main", self.tmp / "ext"
        write(parent, "Configuration.xml", CONFIG)
        write(parent, "CommonModules/М.xml", CLIENT_FLAGS)
        write(ext, "Configuration.xml", EXT_CONFIG)
        write(ext, "CommonModules/М.xml", ADOPTED)
        write(ext, M_PATH, HEAD_MODULE)
        original = collect._collect

        def save(*args):
            plan = original(*args)
            write(parent, "CommonModules/М.xml", FLAGS)
            return plan

        with mock.patch.object(collect, "_collect", save), self.assertRaises(InfraError) as error:
            collect.collect_dirs(None, ext, ["Server", "ThinClient"], parent=parent)
        self.assertEqual(error.exception.code, "input-changed")

    def test_standalone_run_rechecks_base_before_writing(self):
        old, new = self.tmp / "old", self.tmp / "new"
        fill_dirs(old, BASE_MODULE, B_MODULE)
        fill_dirs(new, HEAD_MODULE, B_MODULE)
        plan = collect.collect_dirs(old, new, ["Server"])

        def save(*args, **kwargs):
            write(old, M_PATH, BASE_MODULE + "\n// changed")
            return dict(EMPTY_RUN)

        with mock.patch.object(runner, "_run", save), self.assertRaises(InfraError) as error:
            runner.run(self.tmp, plan, self.cfg, self.tmp / "run", new, gate=checks.Gate(self.cfg))
        self.assertEqual(error.exception.code, "input-changed")
        invalid = json.loads((self.tmp / "run/run.json").read_text(encoding="utf-8"))
        self.assertEqual([item["reasonCode"] for item in invalid["infra"]], ["input-changed"])
        self.assertIn("otk collect", invalid["infra"][0]["message"])

    def test_standalone_report_rejects_old_green_after_input_change(self):
        """Успешный run --plan, затем повторный run с изменением входа во время пробы: отрицательный run.json
        заменяет прежний зелёный результат, и report на том же каталоге даёт код 2 и причину input-changed."""
        repo = self.tmp / "standalone-repo"
        repo.mkdir()
        old, new = self.tmp / "standalone-old", self.tmp / "standalone-new"
        fill_dirs(old, BASE_MODULE, B_MODULE)
        fill_dirs(new, HEAD_MODULE, B_MODULE)
        run_dir = self.tmp / "standalone-run"
        run_dir.mkdir()
        plan_path = run_dir / "otk.json"
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            code = cli.main(["collect", "--repo", str(repo), "--dir", str(new), "--base-dir", str(old),
                             "--out", str(plan_path)])
        self.assertEqual(code, 0)
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
        self.assertIn(M_PATH, [m["path"] for m in plan["modules"]])
        status = {"executor": "com", "kind": "probe", "module": M_PATH, "owner": None, "context": "Server",
                  "outcome": "ok", "message": "", "line": None}
        good = {**EMPTY_RUN, "results": [status]}
        with mock.patch.object(runner, "_run", return_value=dict(good)), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            code = cli.main(["run", "--repo", str(repo), "--plan", str(plan_path)])
        self.assertEqual(code, 0)
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
            code = cli.main(["report", "--repo", str(repo), "--run-dir", str(run_dir), "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue())["summary"]["code"], 0)

        def save(*args, **kwargs):
            write(old, M_PATH, BASE_MODULE + "\n// changed")
            return dict(good)

        with mock.patch.object(runner, "_run", save), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
            code = cli.main(["run", "--repo", str(repo), "--plan", str(plan_path)])
        self.assertEqual(code, 2)
        self.assertNotIn("Traceback", err.getvalue())
        self.assertIn("otk collect", err.getvalue())
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
            code = cli.main(["report", "--repo", str(repo), "--run-dir", str(run_dir), "--json"])
        self.assertEqual(code, 2)
        result = json.loads(out.getvalue())
        self.assertEqual(result["code"], 2)
        infra = result["summary"]["infra"]
        self.assertIn("input-changed", [item["reasonCode"] for item in infra])
        self.assertTrue(any("otk collect" in item["message"] for item in infra
                            if item["reasonCode"] == "input-changed"))

    def test_standalone_restore_failed_survives_input_change(self):
        """Сбой восстановления рабочей базы и изменение входа в одном отдельном run: в run.json и отчёте
        сохраняются обе причины — restore-failed и input-changed."""
        old, new = self.tmp / "both-old", self.tmp / "both-new"
        fill_dirs(old, BASE_MODULE, B_MODULE)
        fill_dirs(new, HEAD_MODULE, B_MODULE)
        plan = collect.collect_dirs(old, new, ["Server"])
        run_dir = self.tmp / "both-run"
        run_dir.mkdir()
        (run_dir / "otk.json").write_text(collect.dumps(plan), encoding="utf-8")
        session = mock.Mock()
        session.unrestored = []

        def restore():
            session.unrestored = ["demo"]
            return "РАБОЧАЯ БАЗА НЕ ВОССТАНОВЛЕНА ПОЛНОСТЬЮ: demo"

        session.restore.side_effect = restore
        cfg = config._merge(self.cfg, {"environment": {"connection": "/FD:/base"}})

        def save(*args, **kwargs):
            write(old, M_PATH, BASE_MODULE + "\n// changed")
            return dict(EMPTY_RUN)

        with mock.patch.object(runner.userbase, "Session", lambda *a: session), \
                mock.patch.object(runner, "Platform"), mock.patch.object(runner, "_run", save):
            with self.assertRaises(InfraError) as error:
                runner.run(self.tmp, plan, cfg, run_dir, new, log=lambda _: None)
        self.assertEqual(error.exception.code, "input-changed")
        saved = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        self.assertEqual({item["reasonCode"] for item in saved["infra"]}, {"restore-failed", "input-changed"})
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
            code = cli.main(["report", "--repo", str(self.tmp), "--run-dir", str(run_dir), "--json"])
        self.assertEqual(code, 2)
        infra = json.loads(out.getvalue())["summary"]["infra"]
        self.assertEqual({item["reasonCode"] for item in infra}, {"restore-failed", "input-changed"})

        # Повторный run --plan с тем же устаревшим планом: начальная сверка отклоняет до открытия ИБ, но
        # прежний restore-failed сохраняется, а input-changed не дублируется.
        with mock.patch.object(runner, "_run", side_effect=AssertionError("пробы не должны начинаться")), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            code = cli.main(["run", "--repo", str(self.tmp), "--plan", str(run_dir / "otk.json")])
        self.assertEqual(code, 2)
        saved = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        codes = [item["reasonCode"] for item in saved["infra"]]
        self.assertEqual(codes.count("input-changed"), 1)
        self.assertEqual(set(codes), {"restore-failed", "input-changed"})
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
            code = cli.main(["report", "--repo", str(self.tmp), "--run-dir", str(run_dir), "--json"])
        self.assertEqual(code, 2)
        infra = json.loads(out.getvalue())["summary"]["infra"]
        codes = [item["reasonCode"] for item in infra]
        self.assertEqual(codes.count("input-changed"), 1)
        self.assertEqual(set(codes), {"restore-failed", "input-changed"})

    def test_standalone_initial_reject_keeps_foreign_plan_result(self):
        """Отказ run --plan B в общем каталоге не затирает run.json плана A: перезапись только своего плана."""
        old_a, new_a = self.tmp / "foreign-old-a", self.tmp / "foreign-new-a"
        fill_dirs(old_a, BASE_MODULE, B_MODULE)
        fill_dirs(new_a, HEAD_MODULE, B_MODULE)
        plan_a = collect.collect_dirs(old_a, new_a, ["Server"])
        run_dir = self.tmp / "foreign-run"
        run_dir.mkdir()
        (run_dir / "otk.json").write_text(collect.dumps(plan_a), encoding="utf-8")
        good = {**EMPTY_RUN, "results": [{
            "executor": "com", "kind": "probe", "module": M_PATH, "owner": None, "context": "Server",
            "outcome": "ok", "message": "", "line": None}]}
        with mock.patch.object(runner, "_run", return_value=dict(good)):
            runner.run(self.tmp, plan_a, self.cfg, run_dir, new_a, log=lambda _: None)
        before = (run_dir / "run.json").read_bytes()

        old_b, new_b = self.tmp / "foreign-old-b", self.tmp / "foreign-new-b"
        fill_dirs(old_b, BASE_MODULE, B_MODULE)
        fill_dirs(new_b, HEAD_MODULE, B_MODULE)
        plan_b = collect.collect_dirs(old_b, new_b, ["Server"])
        write(old_b, M_PATH, BASE_MODULE + "\n// changed")        # план B устарел до запуска
        plan_b_path = run_dir / "b.json"
        plan_b_path.write_text(collect.dumps(plan_b), encoding="utf-8")
        with mock.patch.object(runner, "_run", side_effect=AssertionError("пробы не должны начинаться")), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
            code = cli.main(["run", "--repo", str(self.tmp), "--plan", str(plan_b_path)])
        self.assertEqual(code, 2)
        self.assertIn("otk collect", err.getvalue())
        self.assertEqual((run_dir / "run.json").read_bytes(), before)
        saved = json.loads(before.decode("utf-8"))
        self.assertEqual(saved["plan"], model.plan_id(plan_a))
        self.assertNotIn("input-changed", [item.get("reasonCode") for item in saved["infra"]])

    def test_standalone_parent_disappears_during_run_is_input_changed(self):
        """Исчезновение родителя во время отдельного run даёт input-changed, а не no-parent: финальная сверка
        использует уже разрешённый каталог родителя."""
        parent, ext = self.tmp / "gone-parent", self.tmp / "gone-ext"
        write(parent, "Configuration.xml", CONFIG)
        write(parent, "CommonModules/М.xml", CLIENT_FLAGS)
        write(ext, "Configuration.xml", EXT_CONFIG)
        write(ext, "CommonModules/М.xml", ADOPTED)
        write(ext, M_PATH, HEAD_MODULE)
        plan = collect.collect_dirs(None, ext, ["Server", "ThinClient"], parent=parent)
        cfg = config._merge(self.cfg, {"project": {"parent": str(parent)}})

        def save(*args, **kwargs):
            rmtree_force(parent)
            return dict(EMPTY_RUN)

        with mock.patch.object(runner, "_run", save):
            with self.assertRaises(InfraError) as error:
                runner.run(self.tmp, plan, cfg, self.tmp / "gone-run", self.tmp, log=lambda _: None)
        self.assertEqual(error.exception.code, "input-changed")
        self.assertIn("не совпадает", str(error.exception))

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
