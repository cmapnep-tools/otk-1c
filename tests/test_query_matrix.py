"""Project-reviewed packets must survive source relocation but never stale code."""
import gzip
import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from otk_1c.gate import query_cases, query_matrix, report, resolvers
from otk_1c.sources import bsl


class QueryMatrixTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "matrix.gz"
        self.sources = {
            "M.bsl": 'Функция Текст(Ключ)\n Если Ключ Тогда\n Возврат "ВЫБРАТЬ " + Поле();\n КонецЕсли;\nКонецФункции',
            "H.bsl": 'Функция Поле()\n Возврат "1";\nКонецФункции',
            "D.xml": "<x/>",
        }
        self.q = dict(id="q8", module="M.bsl", line=3, text="ВЫБРАТЬ ", complete=False)
        self.plan = dict(source="src", queries=[self.q], modules=[dict(path="M.bsl",
                                                                      changedMethods=[dict(name="Текст")])])
        self.group = {
            "module": "M.bsl", "method": "Текст",
            "guards": [{"path": p, "method": m, "digest": query_matrix.method_key(bsl.parse(self.sources[p]), m)}
                       for p, m in [("M.bsl", "Текст"), ("H.bsl", "Поле")]]
                      + [{"path": "D.xml", "digest": query_cases.digest("<x/>")}],
            "cases": [dict(name="one", text="ВЫБРАТЬ 1", origins=[query_cases.digest(self.q["text"])])],
        }
        self.rule = dict(name="test", protocol=3, matrix=str(self.path))
        self.save()

    def save(self):
        data = gzip.compress(json.dumps(dict(version=3, groups=[self.group])).encode())
        self.path.write_bytes(data)
        self.rule["inventorySha256"] = hashlib.sha256(data).hexdigest()

    def resolve(self):
        return resolvers.resolve(self.plan, None, self.sources.get, None, {"queries": {"resolvers": [self.rule]}})

    def test_relocate_comments_formatting_ids_and_unrelated_methods(self):
        self.sources["M.bsl"] = ("Процедура Еще()\nКонецПроцедуры\n// note\n"
                                 + self.sources["M.bsl"].replace("Если Ключ", "Если  Ключ // note\n"))
        self.sources["H.bsl"] += "\nПроцедура Еще()\nКонецПроцедуры"
        self.q.update(line=7, id="q150")
        self.assertFalse(self.resolve())
        packet, = self.plan["queries"]
        self.assertEqual(packet["originQueries"], [{"id": "q150", "line": 7}])
        self.assertEqual(packet["line"], 7)
        self.assertEqual(packet["id"], "q151")
        self.assertTrue(report.not_checked(self.plan, None))

    def test_changed_branch_even_with_identical_fragment(self):
        self.sources["M.bsl"] = self.sources["M.bsl"].replace("Если Ключ", "Если НЕ Ключ")
        self.assertTrue(self.resolve())
        self.assertEqual(self.plan["queries"], [self.q])

    def test_missing_owner_or_dependency_even_without_pending_queries(self):
        self.plan.update(queries=[], modules=[])
        for path in self.sources.copy():
            with self.subTest(path=path):
                old = self.sources.pop(path)
                self.assertTrue(self.resolve())
                self.assertTrue(report.not_checked(self.plan, {}))
                self.sources[path] = old

    def test_duplicate_method_rejected(self):
        self.sources["H.bsl"] += "\n" + self.sources["H.bsl"]
        self.assertTrue(self.resolve())

    def test_ambiguous_fragment_rejected(self):
        self.plan["queries"].append(dict(self.q, id="q9"))
        self.assertTrue(self.resolve())
        self.assertFalse(any(q["complete"] for q in self.plan["queries"]))

    def test_unselected_group_and_unrelated_pending(self):
        self.plan.update(queries=[dict(self.q, module="X.bsl")], modules=[])
        self.assertFalse(self.resolve())
        self.assertEqual(len(report.not_checked(self.plan, None)), 1)

    def test_lost_or_changed_fragment(self):
        for items in ([], [dict(self.q, text="SELECT ")], [dict(self.q, complete=True)]):
            self.plan["queries"] = items
            self.assertTrue(self.resolve())
            self.assertTrue(report.not_checked(self.plan, None))

    def test_outer_preprocessor_date_string_and_token_boundaries(self):
        def key(body):
            return query_matrix.method_key(bsl.parse(body), "Поле")
        text = self.sources["H.bsl"]
        self.assertNotEqual(key(text), key("#Если Сервер Тогда\n" + text + "\n#КонецЕсли"))
        self.assertNotEqual(key(text), key(text.replace('"1"', '"1 "')))
        self.assertNotEqual(key(text.replace('"1"', "'20010101'")), key(text.replace('"1"', "'20020101'")))
        self.assertNotEqual(key(text.replace('"1"', "А Б")), key(text.replace('"1"', "АБ")))

    def test_bad_registry_or_missing_builder_guard(self):
        self.path.write_bytes(b"wrong")
        self.assertTrue(self.resolve())
        self.group["guards"].pop(0)
        self.save()
        self.assertTrue(self.resolve())
        self.assertEqual(self.plan["queries"], [self.q])

    def test_changed_dependency_without_matching_module(self):
        self.plan.update(modules=[], queries=[])
        self.sources["H.bsl"] = self.sources["H.bsl"].replace('"1"', '"2"')
        self.assertTrue(self.resolve())
        self.assertIn("Поле", report.not_checked(self.plan, None)[0]["reason"])

    def test_simultaneous_valid_and_stale_groups(self):
        other = dict(self.group, module="H.bsl", method="Поле", guards=self.group["guards"][1:])
        self.group["guards"] = self.group["guards"][:1]
        data = gzip.compress(json.dumps(dict(version=3, groups=[self.group, other])).encode())
        self.path.write_bytes(data)
        self.rule["inventorySha256"] = hashlib.sha256(data).hexdigest()
        self.sources["D.xml"] = "<y/>"
        self.assertTrue(self.resolve())
        self.assertTrue(self.plan["queries"][0]["complete"])
        self.assertIn("D.xml", self.plan["queryMatrixGaps"][0])
