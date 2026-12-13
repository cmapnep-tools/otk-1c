import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from otk_1c.extras import mcp
from otk_1c.integrations import range_check

MODULE = "src/cf/CommonModules/Example/Ext/Module.bsl"
BODY = """Procedure First()
    Return;
EndProcedure
Procedure Second()
    Return;
    Catalogs.Absent.EmptyRef();
EndProcedure
Procedure Third()
    Eval("Catalogs.Masked");
EndProcedure
"""

class RangeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name) / "repo"
        self.policy = Path(tmp.name) / "policy"
        self.policy.mkdir()
        (self.policy / "otk.profiles.toml").write_text('version=1\nallowed=["quick"]\n', encoding="utf8")
        (self.policy / "otk.toml").write_text('[project]\nsource="src/cf"\n', encoding="utf8")
        self.put("src/cf/Configuration.xml", "<MetaDataObject><Configuration><ChildObjects>"
                 "<CommonModule>Example</CommonModule><CommonModule>Lib</CommonModule><Catalog>Clients</Catalog>"
                 "</ChildObjects></Configuration></MetaDataObject>")
        self.put(MODULE, BODY)
        self.put("src/cf/CommonModules/Lib.xml", "<CommonModule/>")
        self.put("src/cf/CommonModules/Lib/Ext/Module.bsl", "Procedure Run(A) Export\nEndProcedure")
        self.put("src/cf/Catalogs/Clients.xml", "<MetaDataObject><Catalog/></MetaDataObject>")

    def put(self, name, value):
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value, encoding="utf-8-sig")

    def call(self, start, end=None, file=MODULE):
        with patch("subprocess.Popen", side_effect=AssertionError("external process started")):
            body = mcp.dispatch(None, {"id": 1, "method": "tools/call", "params": {"name": "otk_check_range",
                                "arguments": {"file": file, "startLine": start, "endLine": end if end is not None
                                              else start}}}, repo=self.repo, run_profiles=self.policy)["result"]
        return json.loads(body["content"][0]["text"])

    def test_output_argument(self):
        body = 'Процедура Ф(Данные)\nДанные.Свойство("Флаг", Флаг);\nКонецПроцедуры'
        self.put(MODULE, body)
        result = self.call(2)
        self.assertEqual(result["code"], 1)
        self.assertEqual([(f["rule"], f["line"]) for f in result["findings"]], [("undeclared-output-arg", 2)])
        self.put(MODULE, body.replace("Данные.Свойство", "Перем Флаг;\nДанные.Свойство"))
        self.assertFalse(self.call(3)["findings"])

    def test_rollback_returns_false(self):
        body = ("Функция Ф()\nПопытка\nВозврат Истина;\nИсключение\n"
                "ОтменитьТранзакцию();\n%sВозврат Ложь;\nКонецПопытки;\nКонецФункции")
        for extra, expected in (("", 1), ("// Лог();\n", 1), ("Лог(ОписаниеОшибки());\n", 0)):
            self.put(MODULE, body % extra)
            matches = [f for f in self.call(4)["findings"] if f["rule"] == "rollback-returns-false"]
            self.assertEqual(len(matches), expected)

    def test_managed_form_binding_and_command_gap(self):
        obj = "CommonForms/Example"
        file = "src/cf/" + obj + "/Ext/Form/Module.bsl"
        config = self.repo / "src/cf/Configuration.xml"
        config.write_text(config.read_text("utf-8-sig").replace("</ChildObjects>",
                          "<CommonForm>Example</CommonForm></ChildObjects>"), encoding="utf-8")
        self.put("src/cf/" + obj + ".xml", "<CommonForm/>")
        self.put("src/cf/" + obj + "/Ext/Form.xml", '<Form><Events><Event name="OnOpen">Open</Event></Events>'
                 '<Commands><Command><Action>Run</Action></Command></Commands></Form>')
        for name, count in (("Open", 0), ("Renamed", 1)):
            self.put(file, f"Procedure {name}()\nEndProcedure")
            result = self.call(1, file=file)
            self.assertEqual(len([f for f in result["findings"] if f["rule"] == "handler"]), count)
            self.assertIn("form-command-action", {gap["reason"] for gap in result["gaps"]})

    def test_whole_methods_and_locations(self):
        clean = self.call(1)
        self.assertEqual(clean["code"], 0)
        self.assertFalse(clean["mandatory"])
        result = self.call(2, 5)
        self.assertEqual([m["name"] for m in result["methods"]], ["First", "Second"])
        self.assertEqual((result["code"], result["findings"][0]["line"], result["findings"][0]["inRange"]),
                         (1, 6, False))
        self.assertEqual(result["externalAnalyzers"], [])

    def test_dynamic_and_quoted_names(self):
        self.assertEqual(self.call(9)["gaps"], [{"reason": "dynamic-execution", "line": 9}])
        self.put(MODULE, 'Procedure A()\n OpenForm("Catalog." + N);\nEndProcedure')
        self.assertEqual(self.call(2)["gaps"], [{"reason": "computed-metadata-name", "line": 2}])

    def test_lazy_exports_are_from_current_worktree(self):
        self.put(MODULE, "Procedure A()\n Lib.Run(1,2); // Lib.NotReal()\nEndProcedure")
        self.assertEqual(self.call(2)["findings"][0]["rule"], "common-method")
        self.put("src/cf/CommonModules/Lib/Ext/Module.bsl", "Procedure Run(A,B) Export\nEndProcedure")
        self.assertEqual(self.call(2)["code"], 0)
        self.put("src/cf/CommonModules/Lib.xml", "<broken")
        self.assertEqual(self.call(2)["status"], "unavailable")
        self.put(MODULE, BODY)
        self.assertEqual(self.call(1)["code"], 0)

    def query(self, text, body=None, line=2):
        self.put("src/cf/Catalogs/Clients.xml", "<MetaDataObject><Catalog><Properties><Name>Clients</Name>"
                 "</Properties><ChildObjects><Attribute><Properties><Name>Flag</Name></Properties></Attribute>"
                 "</ChildObjects></Catalog></MetaDataObject>")
        self.put(MODULE, "Procedure A()\n" + (body if body is not None else 'Q = New Query("' + text + '");')
                 + "\nEndProcedure")
        return self.call(line)

    def test_query_field_reference_positions_and_case(self):
        result = self.query('SELECT t.Flag,\n// ignored continuation\n\n |t.Absent AS Alias\n'
                            ' |FROM Catalog.Clients AS T WHERE t.Ref = &Param', line=5)
        self.assertEqual(result["code"], 1)
        self.assertEqual([(f["rule"], f["line"], f["inRange"]) for f in result["findings"]],
                         [("query-field", 5, True)])
        self.assertEqual(result["queryFields"], [{"line": 2, "partial": False, "checkedFields": 3}])

    def test_query_assignment_literals_and_common_attribute(self):
        cfg = self.repo / "src/cf/Configuration.xml"
        cfg.write_text(cfg.read_text("utf-8-sig").replace("<Catalog>", "<CommonAttribute>Tenant</CommonAttribute>"
                                                          "<Catalog>"), encoding="utf8")
        clean = self.query("", body='Q = New Query;\nQ.Text = "SELECT Flag, T.Tenant, T.Ref FROM Catalog.Clients T '
                           'WHERE T.Flag = ""T.Bad"" // T.Bad";')
        self.assertEqual((clean["code"], clean["queryFields"][0]["checkedFields"]), (2, 3))
        self.assertEqual(self.query("SELECT Bad FROM Catalog.Clients")["code"], 1)
        self.assertEqual(self.query("SELECT T.Ref FROM Catalog.Clients T WHERE Missing=1")["code"], 1)

    def test_query_gaps_have_no_speculative_findings(self):
        for text in ("SELECT T.Bad FROM Temp T", "SELECT T.Bad FROM Catalog.Clients T JOIN Temp U ON T.Ref=U.Ref",
                     "SELECT T.Bad FROM (SELECT Ref FROM Catalog.Clients) AS T",
                     "SELECT T.Bad FROM Catalog.Clients T; SELECT T.Bad FROM Temp T",
                     "SELECT T.Ref.Bad FROM Catalog.Clients AS T",
                     "SELECT T.Bad FROM InformationRegister.X.SliceLast() AS T",
                     "SELECT X.Ref FROM Catalog.Clients T"):
            with self.subTest(text=text):
                result = self.query(text)
                self.assertEqual(result["code"], 2)
                self.assertFalse(result["findings"])
        for body in ('Q = New Query("SELECT T.Bad FROM Catalog.Clients T" + S);',
                     'Widget.Text = "SELECT T.Bad FROM Catalog.Clients T";',
                     'Q = New Query;\nQ.Text = "SELECT T.Bad FROM Catalog.Clients T";\n'
                     'Q.Text = StrReplace(Q.Text, "Bad", "Flag");'):
            self.assertEqual(self.query("", body=body)["code"], 2)

    def test_bound_aliases_are_independent(self):
        good = self.query("SELECT T.Ref AS Label FROM Catalog.Clients T LEFT JOIN Catalog.Clients U "
                          "ON T.Ref = U.Ref ORDER BY Label")
        self.assertEqual((good["code"], good["queryFields"][0]["checkedFields"]), (0, 3))
        self.assertEqual(self.query("SELECT U.Absent FROM Catalog.Clients T JOIN Catalog.Clients U "
                                    "ON T.Ref=U.Ref")["code"], 1)
        self.assertEqual(self.query("SELECT Flag FROM Catalog.Clients T JOIN Catalog.Clients U ON T.Ref=U.Ref")
                         ["code"], 2)

    def test_fields_of_edt_tabular_section(self):
        self.put("app/src/Configuration/Configuration.mdo", "<Configuration><commonModules>CommonModule.Example"
                 "</commonModules><catalogs>Catalog.Clients</catalogs></Configuration>")
        self.put("app/src/Catalogs/Clients/Clients.mdo", "<Catalog><name>Clients</name><tabularSections>"
                 "<name>Rows</name><attributes><name>Cost</name></attributes></tabularSections></Catalog>")
        module = "app/src/CommonModules/Example/Module.bsl"
        self.put(module, 'Procedure A()\n Q = New Query("SELECT R.Cost, R.Missing FROM Catalog.Clients.Rows AS R");'
                 '\nEndProcedure')
        (self.policy / "otk.toml").write_text('[project]\nsource="app"\n', encoding="utf8")
        result = self.call(2, file=module)
        self.assertEqual([f["message"] for f in result["findings"]], ["Нет поля Missing в Catalog.Clients.Rows"])

    def test_unconfirmed_query_schema(self):
        self.query("SELECT T.Bad FROM Catalog.Clients T")
        self.put("src/cf/Catalogs/Clients.xml", "<MetaDataObject><Catalog/></MetaDataObject>")
        result = self.call(2)
        self.assertEqual((result["code"], result["queryFields"][0]["checkedFields"]), (2, 0))

    def test_body_shadowed_receiver_and_query(self):
        self.put(MODULE, 'X = 1;\nProcedure A(Lib)\n Lib.NotReal();\n X="SELECT T.Unknown FROM Catalog.Clients T";'
                 '\nEndProcedure')
        self.assertEqual(self.call(1)["methods"], [])
        result = self.call(3)
        self.assertEqual(result["code"], 2)
        self.assertEqual([g["reason"] for g in result["gaps"]], ["unresolved-receiver", "query-fields"])
        self.assertEqual(result["findings"], [])

    def test_changed_dependency_invalidates_diagnostics(self):
        stable = range_check.Inputs.stable
        def changed(inputs):
            self.put("src/cf/Configuration.xml", "<Changed/>")
            return stable(inputs)
        with patch.object(range_check.Inputs, "stable", changed):
            res = self.call(6)
        self.assertEqual((res["code"], res["status"]), (2, "input-changed"))
        self.assertNotIn("findings", res)

    def test_edt_project_and_auto_detected_root(self):
        (self.policy / "otk.toml").write_text('[project]\nsource="app"\n', encoding="utf8")
        self.put("app/src/Configuration/Configuration.mdo", "<Configuration><commonModules>CommonModule.Example"
                 "</commonModules></Configuration>")
        module = "app/src/CommonModules/Example/Module.bsl"
        self.put(module, BODY)
        self.assertEqual(self.call(6, file=module)["findings"][0]["rule"], "metadata-ref")
        (self.policy / "otk.toml").write_text("", encoding="utf8")
        (self.repo / "src/cf").rename(self.repo / "old-cf")
        self.put("Configuration.xml", (self.repo/"old-cf/Configuration.xml").read_text("utf-8-sig"))
        self.put(MODULE.removeprefix("src/cf/"), BODY)
        self.assertEqual(self.call(2, file=MODULE.removeprefix("src/cf/"))["code"], 0)

    def test_form_attribute_shadows_common_module(self):
        self.put("src/cf/Configuration.xml", "<MetaDataObject><Configuration><ChildObjects>"
                 "<CommonForm>FormA</CommonForm><CommonModule>Lib</CommonModule>"
                 "</ChildObjects></Configuration></MetaDataObject>")
        form = "src/cf/CommonForms/FormA/Ext/Form/Module.bsl"
        self.put(form, "Procedure Test()\n Lib.Missing();\nEndProcedure")
        self.put("src/cf/CommonForms/FormA/Ext/Form.xml", '<Form><Attribute name="Lib"/></Form>')
        result = self.call(2, file=form)
        self.assertEqual((result["findings"], result["gaps"][0]["reason"]), ([], "unresolved-receiver"))

    def test_paths_ranges_policy_and_discovery(self):
        for name in ("../elsewhere.bsl", "other/Module.bsl", "C:/file.bsl", MODULE+":stream", MODULE+"/../x"):
            self.assertEqual(self.call(2, file=name)["code"], 2)
        for start, end in ((True, 2), (0, 1), (3, 2), (1, 11)):
            self.assertEqual(self.call(start, end)["status"], "unavailable")
        (self.policy / "otk.profiles.toml").write_text('version=1\nallowed=[]\n', encoding="utf8")
        self.assertEqual(self.call(2)["code"], 2)
        for enabled in (False, True):
            res = mcp.dispatch(None, {"id": 1, "method": "tools/list"}, profiles_only=True,
                               run_profiles=self.policy if enabled else None)
            self.assertEqual("otk_check_range" in [t["name"] for t in res["result"]["tools"]], enabled)
