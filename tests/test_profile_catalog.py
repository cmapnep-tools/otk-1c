import json
import tempfile
import unittest
from pathlib import Path

from otk_1c.extras import mcp
from otk_1c.profiles import catalog


class ProfileCatalogTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "otk.profiles.toml"

    def write(self, data):
        self.path.write_text(data, encoding="utf8")

    def tool(self, args, name="otk_profiles"):
        return mcp.dispatch(None, {"id": 1, "method": "tools/call",
                                  "params": {"name": name, "arguments": args}},
                            repo=self.root, profiles_only=True)["result"]

    def test_builtin(self):
        result = self.tool({})
        self.assertFalse(result["isError"])
        entry, = json.loads(result["content"][0]["text"])["profiles"]
        self.assertEqual(entry["id"], "quick")
        self.assertEqual(entry["duration"], {"status": "unknown", "observations": []})
        self.assertEqual([row["id"] for row in entry["checks"]], ["metadata", "platform-api"])
        self.assertIn("analyzers", entry["omittedChecks"])

    def test_project_override_and_timing(self):
        self.write('version=1\nallowed=["quick"]\n[profiles.quick]\npurpose="проверка"\n'
                   'checks=["queries","analyzers"]\nanalyzers=["bslls","bsl-analyzer"]\n'
                   'timings=[{condition="warm",source="run-1",seconds=[1,2]}]\n')
        entry, = catalog(self.root, "quick")["profiles"]
        self.assertEqual(entry["purpose"], "проверка")
        self.assertEqual(entry["checks"][0]["requiresOneOf"], [["ib"], ["com", "yaxunit"]])
        self.assertEqual(entry["checks"][1]["requiresOneOf"], [["bslls"], ["bsl-analyzer"]])
        self.assertEqual(entry["duration"]["observations"][0],
                         {"condition": "warm", "source": "run-1", "samples": 2, "minSeconds": 1, "maxSeconds": 2})

    def test_allowlist_and_reload(self):
        self.write('version=1\nallowed=["project"]\n[profiles.project]\npurpose="only metadata"\n'
                   'checks=["metadata"]\nstage="intermediate"\n')
        self.assertEqual([p["id"] for p in catalog(self.root)["profiles"]], ["project"])
        for args in ({"profile": "quick"}, {"profile": "unknown"}, {"profile": None}, {"repo": ".."}, []):
            self.assertTrue(self.tool(args)["isError"])
        self.write("version=1\nallowed=[]")
        self.assertEqual(catalog(self.root)["profiles"], [])

    def test_invalid_manifest_is_an_error(self):
        for data in ('version=2\nallowed=["quick"]', 'version=true\nallowed=[]', 'allowed=["quick"]',
                     'version=1\nallowed=["unknown"]', 'version=', 'version=1\nallow=["quick"]',
                     'version=1\nallowed=["quick","quick"]', 'version=1\nallowed=["quick"]\n[profiles.quick]\n'
                     'timings=[{source="local",condition="warm",seconds=[nan]}]',
                     'version=1\nallowed=["quick"]\n[profiles.quick]\nchecks=["invalid"]',
                     'version=1\nallowed=["quick"]\n[profiles.quick]\nchecks=["analyzers"]'):
            with self.subTest(data=data):
                self.write(data)
                self.assertTrue(self.tool({})["isError"])

    def test_catalog_only_dispatch(self):
        result = mcp.dispatch(None, {"id": 1, "method": "tools/list"}, profiles_only=True)["result"]
        self.assertEqual([tool["name"] for tool in result["tools"]], ["otk_profiles"])
        self.assertTrue(self.tool({}, "ib_bases")["isError"])
