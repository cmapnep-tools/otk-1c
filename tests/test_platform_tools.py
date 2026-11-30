"""Хуки Platform Tools: соединение из аргументов vrunner и профиля, сводка отката."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from _fs import rmtree_force
from otk_1c.errors import InfraError
from otk_1c.integrations import platform_tools
from test_collect import run


class PtArgsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def tearDown(self):
        rmtree_force(self.tmp)

    def test_settings_profile(self):
        """Platform Tools передаёт профиль через --settings; ключи профиля — без «--»."""
        (self.tmp / "autumn-properties.user.json").write_text(json.dumps({"vrunner": {
            "ibconnection": r"/FC:\bases\Демо", "db-user": "Администратор", "db-pwd": "x", "v8version": "8.3.27.2342"}},
            ensure_ascii=False), encoding="utf-8")
        c = platform_tools.parse_args("compileext src/cfe/Demo demo --settings autumn-properties.user.json", self.tmp)
        self.assertEqual(c["ibconnection"], r"/FC:\bases\Демо")
        self.assertEqual(c["db-user"], "Администратор")
        self.assertEqual(c["v8version"], "8.3.27.2342")
        self.assertEqual(c["extension"], "demo")
        self.assertFalse(c["updatedb"])

    def test_explicit_keys_win(self):
        (self.tmp / "env.json").write_text(json.dumps({"default": {"--ibconnection": "/Fпрофиль", "--db-user": "А"}},
                                                      ensure_ascii=False), encoding="utf-8")
        args = r'compileext src ext --ibconnection "/Sсервер\база" --settings env.json --updatedb'
        c = platform_tools.parse_args(args, self.tmp)
        self.assertEqual(c["ibconnection"], r"/Sсервер\база")    # явный ключ главнее профиля
        self.assertEqual(c["db-user"], "А")                     # недостающее — из профиля vrunner 2
        self.assertTrue(c["updatedb"])

    def test_vrunner3(self):
        """vanessa-runner 3: обновление БД по умолчанию, «Только загрузить» — --no-update-db."""
        c = platform_tools.parse_args(r"cfe load --extension-name demo --ibconnection /FC:\Демо src/cfe/Demo", self.tmp)
        self.assertTrue(c["updatedb"])
        self.assertEqual(c["extension"], "demo")
        c = platform_tools.parse_args(r"cfe load --extension-name demo --no-update-db --ibconnection /FC:\Демо src",
                                      self.tmp)
        self.assertFalse(c["updatedb"])
        c = platform_tools.parse_args(r"cfe unload --extension-name demo --ibconnection /FC:\Демо out.cfe", self.tmp)
        self.assertFalse(c["updatedb"])

    def test_vrunner3_configuration(self):
        """Основная конфигурация: cf load (обновление БД по умолчанию), infobase update — всегда с обновлением."""
        c = platform_tools.parse_args(r"cf load --ibconnection /FC:\Демо src/cf", self.tmp)
        self.assertTrue(c["updatedb"])
        self.assertNotIn("extension", c)
        args = r"cf load --no-update-db --increment --ibconnection /FC:\Демо src/cf"
        self.assertFalse(platform_tools.parse_args(args,
                                       self.tmp)["updatedb"])
        self.assertTrue(platform_tools.parse_args(r"infobase update --target main --ibconnection /FC:\Демо",
                                                  self.tmp)["updatedb"])

    def test_option_text_in_value_is_not_a_top_level_argument(self):
        for value in ("--list ignored.txt", "--src ignored", "-listFile ignored.txt",
                      "/LoadConfigFromFiles ignored", "--no-update-db", "--extension-name ignored"):
            for assignment in (f'--db-pwd "{value}"', f'--db-pwd="{value}"'):
                with self.subTest(assignment=assignment):
                    c = platform_tools.parse_args(f'cf load {assignment} src/cf', self.tmp)
                    self.assertEqual(c["db-pwd"], value)
                    self.assertTrue(c["updatedb"])
                    self.assertNotIn("listFile", c)
                    self.assertNotIn("extension", c)
                    self.assertEqual(Path(c["loadSource"]), self.tmp / "src/cf")

    def test_explicit_designer_options_and_windows_paths(self):
        args = (r'cf load --db-pwd "--list ignored.txt" --src "C:\Source Files\cf" '
                r'--list="C:\Lists\objects.txt"')
        c = platform_tools.parse_args(args, self.tmp)
        self.assertEqual(Path(c["loadSource"]), self.tmp / r"C:\Source Files\cf")
        self.assertEqual(Path(c["listFile"]), self.tmp / r"C:\Lists\objects.txt")
        c = platform_tools.parse_args(
            'designer --db-pwd "-listFile ignored.txt" '
            '--additional "/LoadConfigFromFiles src/cf -listFile actual.txt"', self.tmp)
        self.assertEqual(Path(c["listFile"]), self.tmp / "actual.txt")
        self.assertEqual(Path(c["loadSource"]), self.tmp / "src/cf")

    def test_configuration_hooks_skip_extension_project(self):
        """Команды основной конфигурации у проекта-расширения не проверяются: его код — в расширении."""
        logs = []
        cfg = {"project": {"source": "src/cfe/X", "extension": "x"}, "environment": {}}
        self.assertEqual(platform_tools.cf_pre(self.tmp, cfg, {}, logs.append, open_summary=False), 0)
        self.assertEqual(platform_tools.cf_post(self.tmp, cfg, {"ibconnection": r"/FC:\Демо"}, logs.append,
                                                open_summary=False), 0)
        self.assertTrue(all("пропущена" in m for m in logs))

    def test_cf_pre_reports_lock_open_failure(self):
        cfg = {"project": {"source": "src/cf"}, "environment": {"runDir": str(self.tmp / "out")}}
        with patch.object(Path, "open", side_effect=PermissionError("lock unavailable")):
            with self.assertRaisesRegex(InfraError, "lock unavailable"):
                platform_tools.cf_pre(self.tmp, cfg, {}, open_summary=False)

    @unittest.skipUnless(os.environ.get("OTK_TEST_GIT") == "1", "requires Git")
    def test_cf_pre_blocks_failed_static(self):
        run(self.tmp, "init", "-q")
        cfg = {"project": {"source": "src/cf"}, "environment": {"runDir": str(self.tmp / "out")}}
        for outcome in (InfraError("static unavailable"), {"code": 2, "findings": [], "infra": [{"message": "lost"}]}):
            with self.subTest(outcome=outcome), patch.object(platform_tools.pipeline, "gate_run") as gate:
                if isinstance(outcome, Exception):
                    gate.side_effect = outcome
                else:
                    gate.return_value = outcome
                self.assertEqual(platform_tools.cf_pre(self.tmp, cfg, {}, open_summary=False), 2)

    @unittest.skipUnless(os.environ.get("OTK_TEST_GIT") == "1", "requires Git")
    def test_selected_new_files_and_list_changed(self):
        run(self.tmp, "init", "-q")
        root = self.tmp / "src/cf"
        for name in ("M.xml", "M/Ext/Module.bsl", "Other.bsl"):
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        listing = self.tmp / "objects.txt"
        listing.write_text("M.xml", encoding="utf-8-sig")
        for args in ('cf load --list objects.txt src/cf',
                     'designer --additional "/LoadConfigFromFiles src/cf -listFile objects.txt"'):
            conn = platform_tools.parse_args(args, self.tmp)
            self.assertEqual(Path(conn["listFile"]), listing)
        cfg = {"project": {"source": "src/cf"}, "environment": {"runDir": str(self.tmp / "out")}}
        def change(repo, cfg, run_dir, opts, **kwargs):
            self.assertEqual(set(opts.include_new), {"src/cf/M.xml", "src/cf/M/Ext/Module.bsl"})
            tree = platform_tools.checkout.index_tree(repo, opts.include_new)
            run_dir.mkdir(parents=True, exist_ok=True)
            (run_dir / "otk.json").write_text(json.dumps({"headSha": tree}), encoding="utf-8")
            listing.write_text("Other.bsl", encoding="utf-8")
            return {"code": 0, "infra": [], "findings": []}
        logs = []
        with patch.object(platform_tools.pipeline, "gate_run", side_effect=change):
            self.assertEqual(platform_tools.cf_pre(self.tmp, cfg, conn, logs.append, open_summary=False,
                                                   command_id="1c-platform-tools.cf.loadByList"), 2)
        self.assertIn("Состав входов загрузки изменился", next((self.tmp / "out").rglob("pt-check.md")).read_text(
            encoding="utf-8"))

    @unittest.skipUnless(os.environ.get("OTK_TEST_GIT") == "1", "requires Git")
    def test_cf_pre_checks_snapshot_after_static_report(self):
        run(self.tmp, "init", "-q")
        module = self.tmp / "src/cf/Module.bsl"
        module.parent.mkdir(parents=True)
        module.write_bytes(b"// checked\n")
        run(self.tmp, "add", "src")
        run(self.tmp, "-c", "user.name=Test", "-c", "user.email=test@example.test", "commit", "-qm", "fixture")
        sha = platform_tools.gitdiff.rev(self.tmp, "HEAD")
        cfg = {"project": {"source": "src/cf"}, "environment": {"runDir": str(self.tmp / "out")}}
        listing = self.tmp / "load.txt"
        conn = {"listFile": str(listing)}
        index_tree = platform_tools.checkout.index_tree

        for change in (None, "module", "list"):
            module.write_bytes(b"// checked\n")
            listing.write_text("Module.bsl", encoding="utf-8")

            def gate(repo, cfg, run_dir, opts, *, change=change, **kwargs):
                run_dir.mkdir(parents=True, exist_ok=True)
                (run_dir / "otk.json").write_text(json.dumps({"headSha": sha}), encoding="utf-8")
                if change == "module":
                    module.write_bytes(b"// edited\n")
                return {"code": 0, "infra": [], "findings": []}

            def current_tree(repo, selected, *, change=change):
                tree = index_tree(repo, selected)
                if change == "list":
                    listing.write_text("Other.bsl", encoding="utf-8")
                return tree

            with (self.subTest(change=change),
                  patch.object(platform_tools.pipeline, "gate_run", side_effect=gate),
                  patch.object(platform_tools.checkout, "index_tree", side_effect=current_tree)):
                code = platform_tools.cf_pre(self.tmp, cfg, conn, open_summary=False)
                self.assertEqual(code, 2 if change else 0)

    def test_no_connection(self):
        c = platform_tools.parse_args("", self.tmp)
        self.assertNotIn("ibconnection", c)
        self.assertEqual(platform_tools.read_profile(self.tmp / "нет.json"), {})

    def test_markdown(self):
        md = platform_tools.markdown(platform_tools.title("post", "demo", "1c-platform-tools.cfe.load"),
                         [{"file": "src/a.bsl", "line": 5, "message": "Ошибка", "step": "designer",
                                      "code": "CheckModules"}], ["заметка"], "расширение возвращено")
        self.assertIn("# Загрузка расширения demo отменена: найдены ошибки", md)
        self.assertIn("`src/a.bsl:5`", md)
        self.assertIn("**расширение возвращено**", md)


class PtTitleTest(unittest.TestCase):
    def test_titles(self):
        self.assertEqual(platform_tools.title("post", "demo", "1c-platform-tools.cfe.load"),
                         "Загрузка расширения demo отменена: найдены ошибки")
        self.assertEqual(platform_tools.title("check", "demo", "1c-platform-tools.cfe.updateDb"),
                         "Обновление расширения demo в ИБ отменено: найдены ошибки")
        self.assertEqual(platform_tools.title("check", "demo", "1c-platform-tools.cfe.unload"),
                         "Выгрузка расширения demo в *.cfe отменена: найдены ошибки")
        self.assertEqual(platform_tools.title("static", "demo", "1c-platform-tools.cfe.compile"),
                         "Сборка *.cfe расширения demo отменена: найдены ошибки")
        self.assertIn("отменена", platform_tools.title("post", "x"))          # команда неизвестна — по действию
        self.assertEqual(platform_tools.title("cf-pre", "", "1c-platform-tools.cf.load"),
                         "Загрузка конфигурации отменена: найдены ошибки")
        self.assertEqual(platform_tools.title("cf-pre", "", "1c-platform-tools.infobase.updateDb"),
                         "Обновление конфигурации в ИБ отменено: найдены ошибки")


if __name__ == "__main__":
    unittest.main()
