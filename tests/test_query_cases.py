"""Reviewed variants must be verified separately and must never hide an unverified origin."""
import copy
import unittest
from unittest import mock

from otk_1c import model
from otk_1c.gate import pipeline, query_cases, report, resolvers
from otk_1c.probes.executors import base


class CasesTest(unittest.TestCase):
    def setUp(self):
        self.modules = {"M.bsl": 'Т = "ВЫБРАТЬ " + Поле;', "A.xml": "<Table/>"}
        self.one = dict(id="q1", module="M.bsl", line=4, text="ВЫБРАТЬ <?>", complete=False)
        self.two = dict(id="q2", module="M.bsl", line=7, text="ВЫБРАТЬ 0", complete=True)
        self.plan = dict(source="src", queries=[self.one, self.two])
        self.cases = [dict(name=x, origins=["q1"], text="ВЫБРАТЬ " + x) for x in ["1", "2"]]
        self.payload = query_cases.inputs([self.one], ["A.xml"], self.modules.get)
        self.rule = {"name": "cases", "command": ["never"], "dependencies": ["A.xml"], "protocol": 2,
                     "inventorySha256": query_cases.fingerprint(self.payload, self.cases)}

    def expand(self, *, fail=False):
        cfg = {"queries": {"resolvers": [self.rule]}}
        with mock.patch.object(resolvers, "_request", return_value={"version": 2, "cases": self.cases},
                               side_effect=RuntimeError("timeout") if fail else None):
            return resolvers.resolve(self.plan, None, self.modules.get, None, cfg, log=lambda _: None)

    def test_required_variants_and_static_queries(self):
        old = model.plan_id(self.plan)
        self.assertFalse(self.expand())
        self.assertNotEqual(old, model.plan_id(self.plan))
        plain, left, right = self.plan["queries"]
        self.assertEqual(plain, self.two)
        self.assertNotEqual(left["id"], right["id"])
        self.assertEqual(left["originQueries"], [{"id": "q1", "line": 4}])
        self.assertFalse(report.query_downgrades(self.plan))
        error = base.query_result("com", right, "Server", "{(1, 8)}: Синтаксическая ошибка")
        self.assertEqual(error["outcome"], "compile-error")
        self.assertIn(right["variant"], error["message"])
        self.assertEqual(error["line"], 4)

    def test_missing_duplicate_wrong_module_and_context(self):
        self.expand()
        rows = [dict(kind="query", query=q["id"], module=q["module"], context="Server", outcome="ok",
                     executor="com", owner=q["id"]) for q in self.plan["queries"]]
        self.assertFalse(report.not_checked(self.plan, {"results": rows}))
        for bad in [rows[:-1], rows + rows[-1:], rows[:-1] + [dict(rows[-1], module="N.bsl")],
                    rows[:-1] + [dict(rows[-1], context="Client")], rows[:-1] + [dict(rows[-1], outcome="missing")]]:
            self.assertTrue(report.not_checked(self.plan, {"results": bad}), bad)

    def test_strict_plain_query_requires_exactly_one_platform_result(self):
        plan = dict(self.plan, base="before", head="after", modules=[], removedModules=[], metadata=[],
                    smoke=[], scenarios=[], strictCI=True, queries=[self.two])
        query = dict(kind="query", query="q2", executor="com", module="M.bsl", owner="q2",
                     context="Server", outcome="ok")
        probe = dict(query, kind="probe", owner="M")
        static = {"findings": [], "checked": ["M.bsl"]}

        def code(rows, **changes):
            return report.build({**plan, **changes}, static, {"results": [probe, *rows]}, {})["code"]

        self.assertEqual(code([]), 2)
        self.assertEqual(code([query]), 0)
        self.assertEqual(code([dict(query, executor="yaxunit", query=None)]), 0)
        self.assertEqual(code([query, query]), 2)
        for key, value in (("query", "q1"), ("owner", "q1"), ("module", "N.bsl"),
                           ("context", "ThinClient"), ("executor", "other")):
            self.assertEqual(code([{**query, key: value}]), 2, key)
        self.assertEqual(code([], strictCI=False), 0)
        self.assertEqual(code([], queryChecksDisabled=True), 0)

    def test_ordinary_query_does_not_count_as_a_variant(self):
        self.expand()
        self.plan["strictCI"] = True
        rows = [dict(kind="query", query=q["id"], module=q["module"], context="Server", outcome="ok",
                     executor="com", owner=q["id"]) for q in self.plan["queries"] if q.get("variant")]
        self.assertEqual(len(report.not_checked(self.plan, {"results": rows})), 1)
        proof = query_cases.evidence(self.plan, {"results": rows})["queryVariants"]
        self.assertEqual((proof["planned"], proof["passed"]), (2, 2))

    def test_contract_only_exempts_explicit_off(self):
        for mode in ("on", "auto", "off"):
            with self.subTest(mode=mode):
                plan = dict(self.plan, queries=[self.two])
                opts = pipeline.GateOptions(strict_ci=True)
                gate = mock.Mock(mode={"queries": mode, "analyzers": "off"})
                pipeline._record_contract(plan, opts, {"environment": {}}, gate, None)
                self.assertEqual(plan.get("queryChecksDisabled", False), mode == "off")
                self.assertEqual(bool(report.not_checked(plan, {"results": []})), mode != "off")

    def test_public_report_only_shares_variant_counts(self):
        def public(values):
            doc = report.public_summary({"verification": {"queryVariants": values}})
            return doc["verification"].get("queryVariants")

        expected = dict(planned=3, passed=2, origins=2, passedOrigins=1)
        self.assertEqual(public(dict(expected, text="private", command="private")), expected)
        for bad in (False, -1, "private", {}, []):
            self.assertIsNone(public(dict(expected, origins=bad)))
        self.assertIsNone(public({"text": "private"}))

    def test_reject_stale_input_and_failure(self):
        initial = copy.deepcopy(self.plan)
        for path in self.modules:
            with mock.patch.dict(self.modules, {path: self.modules[path] + "!"}):
                self.assertTrue(self.expand())
                self.assertEqual(initial, self.plan)
        self.assertTrue(self.expand(fail=True))
        self.assertEqual(initial, self.plan)

    def test_yaxunit_and_com_variants_require_evidence_for_every_origin(self):
        self.expand()
        _, a, b = self.plan["queries"]
        rows = [dict(kind="query", module=a["module"], context="Server", outcome="ok", executor="yaxunit",
                     owner=a["id"]), dict(kind="query", module=b["module"], context="Server", outcome="ok",
                                         executor="com", owner=b["id"], query=b["id"])]
        run = {"results": rows}
        self.assertFalse(report.not_checked(self.plan, run))
        self.assertEqual(query_cases.evidence(self.plan, run)["queryVariants"],
                         dict(planned=2, passed=2, origins=1, passedOrigins=1))
        for edit in [dict(executor="wrong"), dict(owner="wrong"), dict(outcome="unknown"), dict(query="q1")]:
            bad = {"results": [rows[0], dict(rows[1], **edit)]}
            self.assertTrue(report.not_checked(self.plan, bad))
            self.assertEqual(query_cases.evidence(self.plan, bad)["queryVariants"]["passedOrigins"], 0)
        rows[1].update(outcome="skipped", message="нет таблицы")
        self.assertTrue(report.not_checked(self.plan, run))
        rows[1].update(outcome="compile-error")
        self.assertEqual(query_cases.evidence(self.plan, run)["queryVariants"]["passedOrigins"], 0)

    def test_unbound_or_missing_origin_cannot_be_approved_by_digest(self):
        third = dict(self.one, id="q3", line=12)
        self.plan["queries"].append(third)
        data = query_cases.inputs([self.one, third], ["A.xml"], self.modules.get)
        self.rule["inventorySha256"] = query_cases.fingerprint(data, self.cases)
        self.assertTrue(self.expand())
        self.assertEqual(len(report.not_checked(self.plan, None)), 2)
        self.cases[0]["origins"].append("q3")
        self.rule["inventorySha256"] = query_cases.fingerprint(data, self.cases)
        self.assertFalse(self.expand())
        self.assertEqual(query_cases.evidence(self.plan, None)["queryVariants"]["origins"], 2)

    def test_reject_changed_case_set_atomically(self):
        initial = copy.deepcopy(self.plan)
        a, b = self.cases
        for bad in [[], [a], [b, a], [a, a], [a, dict(b, text="ВЫБРАТЬ 3")], [a, dict(b, text="<?>")],
                    [a, dict(b, origins=[])], [a, dict(b, origins=["q2"])], [a, dict(b, origins=["q1", "q1"])]]:
            self.cases = bad
            self.assertTrue(self.expand(), bad)
            self.assertEqual(initial, self.plan)
            self.assertTrue(report.not_checked(self.plan, None))

    def test_dependencies_are_confined_to_snapshot(self):
        for name in ["../a.bsl", "/a.bsl", "C:/a.bsl", "bad\\a.bsl", "missing.xml", "x.txt"]:
            with self.assertRaises(ValueError):
                query_cases.inputs([self.one], [name], self.modules.get)
