"""bsl-analyzer до и после и адаптер анализаторов: без анализатора — подмена _analyze."""
import json
import os
import sys
import tempfile
import threading
import tomllib
import unittest
from pathlib import Path
from unittest import mock

from _fs import rmtree_force
from otk_1c import analyzers, checks
from otk_1c.analyzers import bsl_analyzer, bsl_ls
from otk_1c.sources import layout

MOD = "CommonModules/Общий/Ext/Module.bsl"
CALL = "Неизвестный.Метод();"


def fake_analyze(exe, root, rels, cfg_path, cache, out, extension=None, parent=None, timeout=None):
    """Находка на каждую строку с вызовом Неизвестный.Метод(); SelfAssign — на «а = а;». Читает файлы дерева root —
    так видно, что зеркало получило базовую редакцию."""
    found = {}
    for rel in rels:
        for no, line in enumerate((Path(root) / rel).read_text(encoding="utf-8-sig").splitlines()):
            if CALL in line:
                found.setdefault(rel, []).append({"code": "UnresolvedMethodCall", "line": no,
                                                  "message": "Метод 'Метод' не найден у 'Неизвестный'"})
            if "а = а;" in line:
                found.setdefault(rel, []).append({"code": "SelfAssign", "line": no, "message": "Присваивание"})
            if "ЭтотОбъект = " in line:
                found.setdefault(rel, []).append({"code": "ThisObjectAssign", "line": no,
                                                  "message": "Свойство ЭтотОбъект доступно только для чтения"})
    return found, None


class TomlTest(unittest.TestCase):
    def test_dump_round_trip(self):
        params = {"ParseError": True, "Line Length": False, "CyclomaticComplexity": {"n": 20}}
        data = {"min_platform_version": "8.3.21", "diagnostics": {"parameters": params}, "list": ["а", 'b"c']}
        self.assertEqual(tomllib.loads(bsl_analyzer.dump_toml(data)), data)


class NativeConfigTest(unittest.TestCase):
    def setUp(self):
        self.repo = Path(tempfile.mkdtemp())
        self.addCleanup(rmtree_force, self.repo)
        self.rules = ["ParseError", "LineLength", "UnresolvedMethodCall", bsl_analyzer.COMPAT_RULE]

    def test_builtin(self):
        data, sources = bsl_analyzer.native_config(self.repo, {}, self.rules)
        params = data["diagnostics"]["parameters"]
        self.assertEqual(params, {"ParseError": True, "LineLength": False, "UnresolvedMethodCall": True,
                                  bsl_analyzer.COMPAT_RULE: True})
        self.assertIn("встроенный", sources["основа"])

    def test_legacy_json_only(self):
        (self.repo / ".bsl-language-server.json").write_text(json.dumps(
            {"diagnostics": {"mode": "only", "parameters": {"LineLength": {"maxLineLength": 150}}}}), encoding="utf-8")
        params = bsl_analyzer.native_config(self.repo, {}, self.rules)[0]["diagnostics"]["parameters"]
        self.assertEqual(params["LineLength"], {"maxLineLength": 150})
        self.assertFalse(params["ParseError"])

    def test_own_toml_with_overlay(self):
        (self.repo / "bsl-analyzer.toml").write_text(
            '[source]\nroot = "src/cf"\n[diagnostics.parameters]\nCommentedCode = false\n', encoding="utf-8")
        data, sources = bsl_analyzer.native_config(self.repo, {"minPlatform": "8.3.24", "compatWarnings": False},
                                                   self.rules)
        self.assertNotIn("source", data)            # состав исходников задаёт адаптер
        self.assertEqual(data["min_platform_version"], "8.3.24")
        self.assertEqual(data["diagnostics"]["parameters"], {"CommentedCode": False, bsl_analyzer.COMPAT_RULE: False})
        self.assertEqual(sources["основа"], "bsl-analyzer.toml")
        self.assertIn("minPlatform", sources["min_platform_version"])
        self.assertIn("compatWarnings", sources[bsl_analyzer.COMPAT_RULE])


class MirrorTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(rmtree_force, self.tmp)
        self.root = self.tmp / "cf"
        for rel in (MOD, "CommonModules/Другой/Ext/Module.bsl", "Catalogs/Товары/Ext/ObjectModule.bsl"):
            (self.root / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.root / rel).write_text("исходник", encoding="utf-8")
        (self.root / "Configuration.xml").write_text("<x/>", encoding="utf-8")
        (self.root / "CommonModules" / "Общий.xml").write_text("<m/>", encoding="utf-8")

    def test_mirror_keeps_sources(self):
        m = bsl_analyzer.mirror(self.root, self.tmp / "m", {("CommonModules", "Общий")})
        self.assertEqual((m / "Catalogs/Товары/Ext/ObjectModule.bsl").read_text(encoding="utf-8"), "исходник")
        bsl_analyzer._write(m / MOD, "до")
        (m / "CommonModules/Общий/Ext/Module.bsl").unlink()
        bsl_analyzer._write(m / "Configuration.xml", "<другое/>")        # жёсткая ссылка: исходник не меняется
        bsl_analyzer.remove_mirror(m)
        self.assertFalse(m.exists())
        for rel in (MOD, "CommonModules/Другой/Ext/Module.bsl", "Catalogs/Товары/Ext/ObjectModule.bsl"):
            self.assertEqual((self.root / rel).read_text(encoding="utf-8"), "исходник")
        self.assertEqual((self.root / "Configuration.xml").read_text(encoding="utf-8"), "<x/>")

    def test_protected_modules(self):
        d = self.root / "CommonModules" / "Закрытый" / "Ext"
        d.mkdir(parents=True)
        (d / "Module.bin").write_bytes(b"\0")
        self.assertEqual(bsl_analyzer.protected_modules(self.root), {"закрытый"})


class SarifTest(unittest.TestCase):
    def test_all_invocations_must_confirm_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            report = Path(tmp) / "test.sarif"
            ok = {"executionSuccessful": True}
            for invocations in ([], [ok], [ok, ok]):
                report.write_text(json.dumps({"runs": [{"results": []},
                    {"results": [], "invocations": invocations}]}), "utf8")
                self.assertEqual(bsl_analyzer.parse_sarif(report, tmp), {})
            for invalid in (None, {}, False, "ok", [None], [True], [{}],
                            *([ok, {"executionSuccessful": v}] for v in (False, 1, 0, None, "true"))):
                with self.subTest(invalid=invalid):
                    report.write_text(json.dumps({"runs": [{"results": [], "invocations": [ok]},
                        {"results": [], "invocations": invalid}]}), "utf8")
                    with self.assertRaisesRegex(ValueError, r"runs\[1\].invocations"):
                        bsl_analyzer.parse_sarif(report, tmp)

    def test_refusal_before_consuming_diagnostics(self):
        with tempfile.TemporaryDirectory() as tmp:
            report = Path(tmp) / "test.sarif"
            report.write_text(json.dumps({"runs": [{"results": [None]},
                {"results": [], "invocations": [{"executionSuccessful": False}]}]}), "utf8")
            with self.assertRaisesRegex(ValueError, "executionSuccessful=false"):
                bsl_analyzer.parse_sarif(report, tmp)

    def test_unresolved_uri_fails_instead_of_losing_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            report = Path(tmp) / "r.sarif"
            for uri in (MOD, "../cf/" + MOD, "", "https://example.test/module.bsl"):
                with self.subTest(uri=uri):
                    report.write_text(json.dumps({"runs": [{"results": [{"ruleId": "SelfAssign",
                        "locations": [{"physicalLocation": {"artifactLocation": {"uri": uri}}}]}]}]}),
                        encoding="utf-8")
                    with self.assertRaisesRegex(ValueError, "невозможно разрешить URI"):
                        bsl_analyzer.parse_sarif(report, Path(tmp) / "cf")

    def test_result_uses_plan_spelling_and_keeps_multiplicity(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "cf"
            module = root / MOD
            module.parent.mkdir(parents=True)
            module.touch()
            paths = [module.as_posix(), module.as_posix().replace("/Ext/", "/./Ext/")]
            if os.name == "nt":
                paths.append(module.resolve().as_posix().lower())
            results = [{"ruleId": "SelfAssign", "locations": [{"physicalLocation": {
                "artifactLocation": {"uri": uri}}}]} for uri in paths]
            report = Path(tmp) / "r.sarif"
            report.write_text(json.dumps({"runs": [{"results": results}]}), "utf8")
            found = bsl_analyzer.parse_sarif(report, root, [MOD])
            self.assertEqual(list(found), [MOD])
            self.assertEqual(len(found[MOD]), len(paths))

    def test_unresolved_location_does_not_expose_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            report = Path(tmp) / "r.sarif"
            location = {"physicalLocation": {"artifactLocation": {"uri": "secret/ExampleInternalField.bsl"}}}
            report.write_text(json.dumps({"runs": [{"results": [{"locations": [location]}]}]}), "utf8")
            with self.assertRaisesRegex(ValueError, "невозможно разрешить URI") as error:
                bsl_analyzer.parse_sarif(report, tmp, [MOD])
            self.assertNotIn("ExampleInternalField", str(error.exception))

    def test_file_uri_preserves_absolute_path(self):
        self.assertEqual(bsl_analyzer._uri_path("file:///home/source/Module.bsl"), "/home/source/Module.bsl")
        self.assertEqual(bsl_analyzer._uri_path("file:///D:/source/Module.bsl"), "D:/source/Module.bsl")

    def test_parse(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(rmtree_force, tmp)
        root = tmp / "cf"
        uri = "//?/" + (root / MOD).resolve().as_posix()
        data = {"runs": [{"results": [
            {"ruleId": "ParseError", "message": {"text": "x"},
             "locations": [{"physicalLocation": {"artifactLocation": {"uri": uri}, "region": {"startLine": 3}}}]},
            {"ruleId": "ParseError", "message": {"text": "чужой"},
             "locations": [{"physicalLocation": {"artifactLocation": {"uri": "D:/elsewhere/a.bsl"},
                                                 "region": {"startLine": 1}}}]}]}]}
        report = tmp / "r.sarif"
        report.write_text(json.dumps(data), encoding="utf-8")
        self.assertEqual(bsl_analyzer.parse_sarif(report, root), {MOD: [{"code": "ParseError", "message": "x",
                                                                         "line": 2}]})


class RunTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(rmtree_force, self.tmp)
        self.root = self.tmp / "cf"
        self.base = "Процедура А()\n\tНеизвестный.Метод();\nКонецПроцедуры\n"
        self.head = ("Процедура А()\n\tа = 1;\n\tНеизвестный.Метод();\n\tа = а;\n\tНеизвестный.Метод();\n"
                     "КонецПроцедуры\n")
        (self.root / MOD).parent.mkdir(parents=True)
        (self.root / MOD).write_text(self.head, encoding="utf-8-sig")
        (self.root / "Configuration.xml").write_text("<x/>", encoding="utf-8")

    def run_bsla(self, base, status="M", critical_rules=()):
        with mock.patch.object(bsl_analyzer, "_analyze", side_effect=fake_analyze), \
                mock.patch.object(bsl_analyzer, "rule_ids", return_value=["SelfAssign", "UnresolvedMethodCall"]):
            return bsl_analyzer.run("bsl-analyzer", self.tmp / "run", self.tmp / "cache", self.root,
                            [{"path": MOD, "status": status, "reason": "changed"}], lambda rel: base,
                            lambda rel: (self.root / rel).read_text(encoding="utf-8-sig"), {}, self.tmp,
                            critical_rules=critical_rules)

    def test_invalid_diagnostics_returns_configuration_error(self):
        for content in ('diagnostics = []', '[diagnostics]\nparameters = []'):
            for critical_rules in ((), {"UnresolvedMethodCall"}):
                with self.subTest(content=content, critical=critical_rules):
                    (self.tmp / "bsl-analyzer.toml").write_text(content, encoding="utf-8")
                    findings, info = self.run_bsla(self.base, critical_rules=critical_rules)
                    self.assertEqual(findings, [])
                    self.assertIn("ожидается таблица", info["error"])
                    self.assertEqual(info["checkedModules"], [])

    def test_only_new(self):
        findings, info = self.run_bsla(self.base)
        got = sorted((f["check"], f["line"], f["severity"]) for f in findings)
        # один вызов был и до правки (старое семантическое замечание), второй и SelfAssign — новые
        self.assertEqual(got, [("bsla:SelfAssign", 4, "warning"), ("bsla:UnresolvedMethodCall", 5, "warning")])
        self.assertEqual(info["modules"], 1)
        self.assertEqual((self.root / MOD).read_text(encoding="utf-8-sig"), self.head)   # исходник цел
        self.assertFalse((self.tmp / "run" / "bsla" / "before").exists())

    def test_critical_duplicate(self):
        findings, info = self.run_bsla(self.base, critical_rules={"UnresolvedMethodCall"})
        key = "bsla:UnresolvedMethodCall"
        self.assertTrue(info["criticalChecked"])
        self.assertEqual([(f["line"], f["criticalOrigins"][key]) for f in findings if f["check"] == key],
                         [(3, ["existing"]), (5, ["new"])])

    def test_critical_external_baseline_does_not_hide_existing(self):
        (self.tmp / "bsl-analyzer.toml").write_text(
            '[diagnostics.baseline]\npath = "external-baseline.json"\n', encoding="utf-8")
        original = fake_analyze

        def analyze(*args):
            with open(args[3], "rb") as stream:
                config = tomllib.load(stream)
            found, error = original(*args)
            if "baseline" in config.get("diagnostics", {}):
                found = {rel: [d for d in items if d["code"] != "UnresolvedMethodCall"]
                         for rel, items in found.items()}
            return found, error

        with mock.patch.object(bsl_analyzer, "_analyze", side_effect=analyze) as calls, mock.patch.object(
                bsl_analyzer, "rule_ids", return_value=["UnresolvedMethodCall", "SelfAssign"]):
            findings, info = bsl_analyzer.run("exe", self.tmp / "run", self.tmp / "cache", self.root,
                [{"path": MOD}], lambda _: self.base, lambda _: self.head, {}, self.tmp,
                critical_rules={"UnresolvedMethodCall"})
        self.assertTrue(info.get("criticalChecked"), info)
        self.assertEqual(len(findings), 3)
        self.assertEqual([f["check"] for f in findings if "criticalOrigins" not in f], ["bsla:SelfAssign"])
        self.assertEqual(calls.call_count, 4)
        self.assertEqual(len({call.args[4] for call in calls.call_args_list}), 4)
        self.assertEqual(len({call.args[5] for call in calls.call_args_list}), 4)
        self.assertEqual([f["criticalOrigins"]["bsla:UnresolvedMethodCall"] for f in findings
                          if "criticalOrigins" in f], [["existing"], ["new"]])

    def test_no_critical_before_without_critical_after(self):
        (self.tmp / "bsl-analyzer.toml").write_text(
            '[diagnostics.baseline]\npath = "external.json"\n', encoding="utf-8")
        def analyze(*args):
            if args[5].name.endswith("-critical"):
                return {}, None
            return fake_analyze(*args)
        with mock.patch.object(bsl_analyzer, "_analyze", side_effect=analyze) as calls, mock.patch.object(
                bsl_analyzer, "rule_ids", return_value=["UnresolvedMethodCall", "SelfAssign"]):
            findings, info = bsl_analyzer.run("exe", self.tmp / "run", self.tmp / "cache", self.root,
                [{"path": MOD}], lambda _: self.base, lambda _: self.head, {}, self.tmp,
                critical_rules={"UnresolvedMethodCall"})
        self.assertTrue(info.get("criticalChecked"), info)
        self.assertEqual([call.args[5].name for call in calls.call_args_list],
                         ["out-after", "out-after-critical", "out-before"])
        self.assertEqual([f["check"] for f in findings], ["bsla:SelfAssign"])

    def test_critical_ignored_authors_with_and_without_baseline(self):
        native = self.tmp / "bsl-analyzer.toml"
        key = "bsla:UnresolvedMethodCall"
        for baseline in (False, True):
            content = '[analysis]\nignored_authors = ["Ignored Author"]\n'
            if baseline:
                content += '[diagnostics.baseline]\npath = "external.json"\n'
            native.write_text(content, encoding="utf-8")

            def analyze(*args, baseline=baseline):
                config = tomllib.loads(args[3].read_text(encoding="utf-8"))
                if args[5].name.endswith("-critical"):
                    self.assertNotIn("ignored_authors", config.get("analysis", {}))
                    self.assertNotIn("baseline", config.get("diagnostics", {}))
                else:
                    self.assertEqual(config["analysis"]["ignored_authors"], ["Ignored Author"])
                    self.assertEqual("baseline" in config.get("diagnostics", {}), baseline)
                found, error = fake_analyze(*args)
                if config.get("analysis", {}).get("ignored_authors"):
                    for rel in found:
                        found[rel] = [d for d in found[rel] if d["code"] != "UnresolvedMethodCall"]
                return found, error

            for critical in ((), {"UnresolvedMethodCall"}):
                with self.subTest(baseline=baseline, critical=critical), mock.patch.object(
                        bsl_analyzer, "_analyze", side_effect=analyze), mock.patch.object(
                        bsl_analyzer, "rule_ids", return_value=["UnresolvedMethodCall", "SelfAssign"]):
                    findings, info = bsl_analyzer.run("exe", self.tmp / "run", self.tmp / "cache", self.root,
                        [{"path": MOD}], lambda _: self.base, lambda _: self.head, {}, self.tmp,
                        critical_rules=critical)
                    self.assertEqual(info.get("criticalChecked", False), bool(critical), info)
                    self.assertEqual([f["criticalOrigins"][key] for f in findings if f["check"] == key],
                                     [["existing"], ["new"]] if critical else [])
                    self.assertEqual([f["check"] for f in findings if f["check"] != key], ["bsla:SelfAssign"])
                    self.assertEqual(native.read_text(encoding="utf-8"), content)

    def test_native_baseline_profiles_fail_closed(self):
        (self.tmp / "bsl-analyzer.toml").write_text(
            '[diagnostics.baseline]\npath = "external.json"\n', encoding="utf-8")
        for side in ("after", "before"):
            def analyze(*args, side=side):
                if args[5].name == f"out-{side}-critical":
                    return None, "mandatory profile unavailable"
                return fake_analyze(*args)
            with self.subTest(side=side), mock.patch.object(
                    bsl_analyzer, "_analyze", side_effect=analyze), mock.patch.object(
                    bsl_analyzer, "rule_ids", return_value=["UnresolvedMethodCall"]):
                findings, info = bsl_analyzer.run("exe", self.tmp / "run", self.tmp / "cache", self.root,
                    [{"path": MOD}], lambda _: self.base, lambda _: self.head, {}, self.tmp,
                    critical_rules={"UnresolvedMethodCall"})
            self.assertEqual(findings, [])
            self.assertIn("критический профиль", info["error"])
            self.assertFalse(info.get("criticalChecked"))

    def test_no_extra_profile_without_baseline_and_critical_combination(self):
        for baseline, critical in ((False, ()), (False, {"UnresolvedMethodCall"}), (True, ())):
            native = self.tmp / "bsl-analyzer.toml"
            native.unlink(missing_ok=True)
            if baseline:
                native.write_text('[diagnostics.baseline]\npath = "external.json"\n', encoding="utf-8")
            with self.subTest(baseline=baseline, critical=critical), mock.patch.object(
                    bsl_analyzer, "_analyze", side_effect=fake_analyze) as calls, mock.patch.object(
                    bsl_analyzer, "rule_ids", return_value=["UnresolvedMethodCall"]):
                findings, info = bsl_analyzer.run("exe", self.tmp / "run", self.tmp / "cache", self.root,
                    [{"path": MOD}], lambda _: self.base, lambda _: self.head, {}, self.tmp,
                    critical_rules=critical)
            self.assertNotIn("error", info)
            self.assertEqual(calls.call_count, 2)

    def test_default_policy_preserves_external_baseline(self):
        config = {"diagnostics": {"baseline": {"path": "external.json"}}}
        self.assertIsNone(bsl_analyzer.configure_critical(config, [], (), True))
        self.assertEqual(config["diagnostics"]["baseline"], {"path": "external.json"})

    def test_critical_analyzer_failure(self):
        for failed_side in ("after", "before"):
            def analyze(*args, side=failed_side):
                if args[5].name == "out-" + side:
                    return None, "analyzer exited with code 9"
                return fake_analyze(*args)
            with self.subTest(failed_side=failed_side), mock.patch.object(
                    bsl_analyzer, "_analyze", side_effect=analyze), mock.patch.object(
                    bsl_analyzer, "rule_ids", return_value=["SelfAssign"]):
                found, info = bsl_analyzer.run("exe", self.tmp / "run", self.tmp / "cache", self.root,
                                               [{"path": MOD}], lambda _: self.base, lambda _: self.head, {},
                                               self.tmp, critical_rules={"SelfAssign"})
                self.assertEqual(found, [])
                self.assertIn("code 9", info["error"])
                self.assertFalse(info.get("criticalChecked"))

    def test_zero_exit_failed_invocation_removes_coverage_on_either_side(self):
        def execute(cmd, **kwargs):
            out = Path(cmd[cmd.index("-o") + 1])
            out.mkdir(parents=True)
            uri = (Path(cmd[cmd.index("-s") + 1]) / MOD).resolve().as_posix()
            result = {"ruleId": "SelfAssign", "locations": [{"physicalLocation": {"artifactLocation": {"uri": uri}}}]}
            failed = out.name == failure
            run = {"results": [] if failed else [result], "invocations": [{"executionSuccessful": not failed}]}
            (out / "bsl-analyzer.sarif").write_text(json.dumps({"runs": [run]}), "utf8")
            return mock.Mock(returncode=0)

        for failure in ("out-after", "out-before"):
            with self.subTest(failure=failure), mock.patch.object(
                    bsl_analyzer.process, "run", side_effect=execute), mock.patch.object(
                    bsl_analyzer, "rule_ids", return_value=["SelfAssign"]):
                found, info = bsl_analyzer.run("exe", self.tmp / failure, self.tmp / "cache", self.root,
                    [{"path": MOD}], lambda _: self.base, lambda _: self.head, {}, self.tmp)
                self.assertEqual((found, info["checkedModules"], info["missingModules"]), ([], [], [MOD]))
                self.assertIn("executionSuccessful=false", info["error"])
                self.assertEqual("редакция «до»" in info["error"], failure == "out-before")

    def test_critical_unresolved_sarif_uri_is_not_checked(self):
        def analyze(cmd, **kwargs):
            out = Path(cmd[cmd.index("-o") + 1])
            out.mkdir(parents=True)
            (out / "bsl-analyzer.sarif").write_text(json.dumps({"runs": [{"results": [
                {"ruleId": "SelfAssign", "locations": [{"physicalLocation": {
                    "artifactLocation": {"uri": MOD}}}]}]}]}), encoding="utf-8")
            return mock.Mock(returncode=0)

        with mock.patch.object(bsl_analyzer.subprocess, "run", side_effect=analyze), mock.patch.object(
                bsl_analyzer, "rule_ids", return_value=["SelfAssign"]):
            findings, info = bsl_analyzer.run("exe", self.tmp / "run", self.tmp / "cache", self.root,
                [{"path": MOD}], lambda _: self.base, lambda _: self.head, {}, self.tmp,
                critical_rules={"SelfAssign"})
        self.assertEqual(findings, [])
        self.assertIn("невозможно разрешить URI", info["error"])
        self.assertFalse(info.get("criticalChecked"))

    def test_this_object_local(self):
        """В общем модуле ЭтотОбъект — локальная переменная: ThisObjectAssign не ошибка (как у BSL LS)."""
        (self.root / MOD).write_text(self.head.replace("\tа = 1;", "\tЭтотОбъект = Форма.ЭтотОбъект;"),
                                     encoding="utf-8-sig")
        findings, info = self.run_bsla(self.base)
        self.assertNotIn("bsla:ThisObjectAssign", [f["check"] for f in findings])
        self.assertEqual(info["dropped"], {"ThisObjectAssign": 1})

    def test_added_module_all_new(self):
        findings, _ = self.run_bsla(None, status="A")
        self.assertEqual(len(findings), 3)

    def test_edt_skipped(self):
        with mock.patch.object(bsl_analyzer, "_analyze", side_effect=AssertionError("не запускать")):
            findings, info = bsl_analyzer.run("x", self.tmp, self.tmp, self.root, [{"path": MOD}], None, None, {},
                                              self.tmp,
                                      lay=layout.EDT)
        self.assertEqual(findings, [])
        self.assertIn("EDT", info["skipped"])


class AdapterTest(unittest.TestCase):
    def f(self, check, line=3, severity="warning"):
        return {"check": check, "severity": severity, "module": MOD, "line": line, "message": "m"}

    def test_selected(self):
        self.assertEqual(analyzers.selected({}), (["bslls"], None))
        self.assertEqual(analyzers.selected({"analyzer": "both"})[0], ["bslls", "bsl-analyzer"])
        names, warning = analyzers.selected({"analyzer": "pmd"})
        self.assertEqual(names, ["bslls"])
        self.assertIn("pmd", warning)

    def test_selected_by_format(self):
        env = {"analyzer": {"designer-xml": "both", "edt": "bslls"}}
        self.assertEqual(analyzers.selected(env, "designer-xml"), (["bslls", "bsl-analyzer"], None))
        self.assertEqual(analyzers.selected(env, "edt"), (["bslls"], None))
        self.assertEqual(analyzers.selected({"analyzer": {"designer-xml": "both"}}, "edt"), (["bslls"], None))
        names, warning = analyzers.selected({"analyzer": {"mdo": "both"}}, "edt")
        self.assertEqual(names, ["bslls"])
        self.assertIn("mdo", warning)

    def _run(self, analyzer, lay, found=("bslls", "bsl-analyzer"), severity=None, ls_found=None):
        gate = checks.Gate({"checks": {}})
        plan = {"modules": [{"path": MOD, "reason": "changed"}], "source": "src"}
        cfg = {"environment": {"analyzer": analyzer}, "project": {}}
        if severity is not None:
            cfg["analyzerSeverity"] = severity
        ls_found = ls_found or [self.f("bslls:ParseError")]
        with mock.patch.object(analyzers, "find", side_effect=lambda n, env: n if n in found else None), \
                mock.patch.object(analyzers.revision, "read_base", return_value=lambda rel: None), \
                mock.patch.object(bsl_ls, "run", return_value=(ls_found, {"modules": 1})), \
                mock.patch.object(bsl_analyzer, "run", side_effect=AssertionError("bsl-analyzer не для EDT")):
            findings, info = analyzers.run(cfg, ".", ".", plan, ".", None, lay, None, {"objects": {}}, gate)
        return findings, info, gate.take()["notChecked"]

    def test_parallel_keeps_coverage_order_and_failures(self):
        cfg = {"checks": {"analyzers": "on"}, "project": {},
               "environment": {"analyzer": "both", "ciParallelAnalyzers": True}}
        plan = {"source": "src", "strictCI": True, "inputMode": "revision",
                "modules": [{"path": MOD, "reason": "changed"}]}
        rendezvous = threading.Barrier(2, timeout=10)

        def ls(*args, **kwargs):
            rendezvous.wait()
            return [self.f("bslls:ParseError")], {"modules": 1, "checkedModules": [MOD]}

        def bsla(*args, **kwargs):
            rendezvous.wait()
            return [self.f("bsla:ParseError")], {"modules": 1}

        with mock.patch.object(analyzers, "find", side_effect=lambda n, env: n), \
                mock.patch.object(analyzers, "platform_help", return_value=None), \
                mock.patch.object(analyzers.result_cache, "run", side_effect=ls), \
                mock.patch.object(bsl_analyzer, "run", side_effect=bsla) as adapter:
            def check():
                gate = checks.Gate(cfg)
                findings, info = analyzers.run(cfg, ".", ".", plan, ".", None, layout.DESIGNER,
                                               lambda _: "", {"objects": {}}, gate)
                return findings, info, gate.take()

            findings, info, _ = check()
            self.assertTrue(info["parallel"])
            self.assertEqual(findings[0]["analyzers"], ["bslls", "bsl-analyzer"])
            self.assertEqual(len(findings), 1)
            self.assertIn("seconds", info["bslls"])
            self.assertIn("seconds", info["bsl-analyzer"])

            def failed(*args, **kwargs):
                rendezvous.wait()
                return [], {"error": "failed analyzer"}

            adapter.side_effect = failed
            findings, info, issues = check()
            self.assertTrue(issues["infra"])
            self.assertEqual(len(findings), 1)
            self.assertEqual(info["bsl-analyzer"]["error"], "failed analyzer")

    def test_verified_mirror_preserves_input_file_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src"
            src.mkdir()
            original = src / "Configuration.xml"
            original.write_bytes(b"config")
            with mock.patch.object(bsl_analyzer.workspace, "verified_checkout"):
                dest = bsl_analyzer.mirror(src, Path(tmp) / "before", set())
            self.assertFalse(original.samefile(dest / original.name))
            self.assertEqual(original.read_bytes(), (dest / original.name).read_bytes())

    def test_fail_codes_builtin(self):
        codes, note = analyzers.fail_codes()
        self.assertIsNone(note)
        self.assertEqual(codes, {"bslls": bsl_ls.FAIL_CODES, "bsl-analyzer": bsl_ls.FAIL_CODES})

    def test_fail_codes_section(self):
        codes, note = analyzers.fail_codes({"bslls": {"error": ["UsingModalWindows"], "warning": ["ThisObjectAssign"]},
                                            "bsl-analyzer": {"error": ["UnresolvedMethodCall"]}})
        self.assertIsNone(note)
        self.assertIn("UsingModalWindows", codes["bslls"])
        self.assertNotIn("ThisObjectAssign", codes["bslls"])
        self.assertNotIn("UnresolvedMethodCall", codes["bslls"])
        self.assertEqual(codes["bsl-analyzer"], bsl_ls.FAIL_CODES | {"UnresolvedMethodCall"})

    def test_fail_codes_bad_section(self):
        for section, word in (({"pmd": {"error": ["X"]}}, "pmd"), ({"bslls": ["X"]}, "таблица"),
                              ({"bslls": {"fail": ["X"]}}, "bslls.fail"), ({"bslls": {"error": "X"}}, "список"),
                              ({"bslls": {"error": ["X"], "warning": ["X"]}}, "и в error, и в warning")):
            codes, note = analyzers.fail_codes(section)
            self.assertEqual(codes["bslls"], bsl_ls.FAIL_CODES)
            self.assertIn(word, note)
            self.assertIn("раздел не учитывается", note)

    def test_severity_from_section(self):
        ls_found = [self.f("bslls:ParseError"), self.f("bslls:UsingModalWindows", 5)]
        findings, info, _ = self._run("bslls", layout.DESIGNER, ls_found=ls_found,
                                      severity={"bslls": {"error": ["UsingModalWindows"], "warning": ["ParseError"]}})
        self.assertEqual([(f["check"], f["severity"]) for f in findings],
                         [("bslls:ParseError", "warning"), ("bslls:UsingModalWindows", "error")])
        self.assertFalse(any("[analyzerSeverity]" in n for n in info.get("notes", [])))

    def test_severity_bad_section_note(self):
        findings, info, _ = self._run("bslls", layout.DESIGNER, severity={"bslls": {"error": "UsingModalWindows"}})
        self.assertEqual(findings[0]["severity"], "error")
        self.assertTrue(any("[analyzerSeverity]" in n for n in info["notes"]))

    def test_both_on_edt_falls_back(self):
        findings, info, not_checked = self._run("both", layout.EDT)
        self.assertEqual([f["check"] for f in findings], ["bslls:ParseError"])
        self.assertIn("не поддерживает формат edt", info["bsl-analyzer"]["skipped"])
        self.assertTrue(any("не поддерживает" in n for n in info["notes"]))
        self.assertEqual(not_checked, [])

    def test_explicit_unsupported_not_checked(self):
        findings, info, not_checked = self._run("bsl-analyzer", layout.EDT)
        self.assertEqual(findings, [])
        self.assertEqual([n["check"] for n in not_checked], ["analyzers"])
        self.assertIn("не поддерживает формат edt", not_checked[0]["reason"])

    def test_merge_both(self):
        merged, only = analyzers.merge({
            "bslls": [self.f("bslls:ParseError", severity="error"), self.f("bslls:LineLength", 7)],
            "bsl-analyzer": [self.f("bsla:ParseError"), self.f("bsla:UnresolvedMethodCall", 9)]})
        self.assertEqual([(f["check"], f["analyzers"]) for f in merged],
                         [("bslls:ParseError", ["bslls", "bsl-analyzer"]), ("bslls:LineLength", ["bslls"]),
                          ("bsla:UnresolvedMethodCall", ["bsl-analyzer"])])
        self.assertEqual(merged[0]["severity"], "error")
        self.assertEqual(only, {"bslls": 1, "bsl-analyzer": 1})

    def test_merge_critical_origins_from_both_analyzers(self):
        first = self.f("bslls:SelfAssign")
        second = self.f("bsla:SelfAssign", severity="error")
        first["criticalOrigins"] = {"bslls:SelfAssign": ["existing"]}
        second["criticalOrigins"] = {"bsla:SelfAssign": ["new"]}
        merged, _ = analyzers.merge({"bslls": [first], "bsl-analyzer": [second]})
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["severity"], "error")
        self.assertEqual(merged[0]["criticalOrigins"], {**first["criticalOrigins"], **second["criticalOrigins"]})
        self.assertEqual(list(first["criticalOrigins"]), ["bslls:SelfAssign"])

    def test_not_found(self):
        gate = checks.Gate({"checks": {}})
        plan = {"modules": [{"path": MOD, "reason": "changed"}]}
        cfg = {"environment": {"analyzer": "bsl-analyzer"}, "project": {}}
        with mock.patch.object(analyzers, "find", return_value=None):
            findings, info = analyzers.run(cfg, ".", ".", plan, ".", None, layout.DESIGNER, None, None, gate)
        self.assertEqual(findings, [])
        self.assertIn("OTK_BSL_ANALYZER", info["skipped"])
        self.assertIn("bsl-analyzer", gate.take()["notChecked"][0]["reason"])

    def test_both_one_missing(self):
        gate = checks.Gate({"checks": {}})
        plan = {"modules": [{"path": MOD, "reason": "changed"}], "source": "src/cf"}
        cfg = {"environment": {"analyzer": "both"}, "project": {}}
        with mock.patch.object(analyzers, "find", side_effect=lambda n, env: "ls" if n == "bslls" else None), \
                mock.patch.object(analyzers.revision, "read_base", return_value=lambda rel: None), \
                mock.patch.object(bsl_ls, "run", return_value=([self.f("bslls:ParseError")], {"modules": 1})):
            findings, info = analyzers.run(cfg, ".", ".", plan, ".", None, layout.DESIGNER, None,
                                           {"objects": {}}, gate)
        self.assertEqual([f["check"] for f in findings], ["bslls:ParseError"])
        self.assertNotIn("analyzers", findings[0])
        self.assertTrue(any("bsl-analyzer не найден" in n for n in info["notes"]))
        self.assertEqual(info["bslls"], {"modules": 1})
        self.assertEqual(gate.take()["notChecked"], [])


@unittest.skipUnless(os.environ.get("OTK_BSL_ANALYZER") and sys.platform == "win32", "нужен bsl-analyzer")
class RealAnalyzerTest(unittest.TestCase):
    """С настоящим bsl-analyzer: модель конфигурации видит методы других общих модулей."""

    def test_real(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(rmtree_force, tmp)
        root = tmp / "cf"
        ns = 'xmlns="http://v8.1c.ru/8.3/MDClasses" version="2.17"'
        conf = (f'<?xml version="1.0" encoding="UTF-8"?><MetaDataObject {ns}>'
                '<Configuration uuid="0e1a5b5e-0000-4000-8000-000000000001"><Properties><Name>К</Name></Properties>'
                '<ChildObjects><CommonModule>Общий</CommonModule><CommonModule>Другой</CommonModule>'
                '</ChildObjects></Configuration></MetaDataObject>')
        root.mkdir()
        (root / "Configuration.xml").write_text(conf, encoding="utf-8")
        flags = {"Global": "false", "ClientManagedApplication": "false", "Server": "true",
                 "ExternalConnection": "false", "ClientOrdinaryApplication": "false", "ServerCall": "false",
                 "Privileged": "false"}
        for n, name in enumerate(("Общий", "Другой")):
            (root / "CommonModules" / name / "Ext").mkdir(parents=True)
            props = "".join(f"<{k}>{v}</{k}>" for k, v in flags.items())
            (root / "CommonModules" / f"{name}.xml").write_text(
                f'<?xml version="1.0" encoding="UTF-8"?><MetaDataObject {ns}>'
                f'<CommonModule uuid="0e1a5b5e-0000-4000-8000-00000000001{n}"><Properties><Name>{name}</Name>'
                f'{props}<ReturnValuesReuse>DontUse</ReturnValuesReuse></Properties></CommonModule>'
                '</MetaDataObject>', encoding="utf-8")
        (root / "CommonModules/Другой/Ext/Module.bsl").write_text(
            "Процедура Есть() Экспорт\nКонецПроцедуры\n", encoding="utf-8-sig")
        head = "Процедура А() Экспорт\n\tДругой.Есть();\n\tДругой.НетТакого();\nКонецПроцедуры\n"
        (root / MOD).write_text(head, encoding="utf-8-sig")
        findings, info = bsl_analyzer.run(os.environ["OTK_BSL_ANALYZER"], tmp / "run", tmp / "cache", root,
                                  [{"path": MOD, "status": "M", "reason": "changed"}],
                                  lambda rel: "Процедура А() Экспорт\nКонецПроцедуры\n",
                                  lambda rel: head, {}, tmp)
        self.assertNotIn("error", info)
        unresolved = [f["line"] for f in findings if f["check"] == "bsla:UnresolvedMethodCall"]
        self.assertEqual(unresolved, [3])


class ChangedFilesTest(unittest.TestCase):
    def test_worker_limit_preserves_changed_files(self):
        with mock.patch.dict(os.environ, {"BSL_ANALYZER_WORKERS": "1"}):
            args = self.cmd(["CommonModules/X/Ext/Module.bsl"])
        self.assertEqual(args[args.index("--workers") + 1], "1")
        self.assertIn("--changed-files", args)

    def cmd(self, rels):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(bsl_analyzer.subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=1, stdout=b"", stderr=b"Error: test")
            bsl_analyzer._analyze("bsla.exe", tmp, rels, "c.toml", Path(tmp) / "cache", Path(tmp) / "out")
            return run.call_args[0][0]

    def test_listed(self):
        cmd = self.cmd([MOD])
        self.assertEqual(cmd[cmd.index("--changed-files") + 1], MOD)

    def test_whole_tree_when_path_contains_comma(self):
        self.assertNotIn("--changed-files", self.cmd(["CommonModules/A,B/Ext/Module.bsl"]))

    def test_whole_tree_when_too_long(self):
        """Вся конфигурация (УНФ — 15 тыс. модулей) в командную строку Windows не помещается: WinError 206."""
        cmd = self.cmd([f"CommonModules/Модуль{i}/Ext/Module.bsl" for i in range(2000)])
        self.assertNotIn("--changed-files", cmd)
        self.assertLess(len(" ".join(cmd)), 32767)


if __name__ == "__main__":
    unittest.main()
