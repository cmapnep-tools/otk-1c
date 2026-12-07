import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from otk_1c import cli
from otk_1c.extras import mcp
from otk_1c.integrations import profile_run
from otk_1c.sources import gitdiff
from test_collect import BASE_MODULE, CONFIG, FLAGS, run, write

POLICY = '''version=1
allowed=["quick","full"]
[required]
pre-commit="full"
ci="full"
[profiles.quick]
checks=["metadata"]
[profiles.full]
stage="pre-commit"
purpose="gate"
checks=["metadata"]
'''


def settings(directory, name, text):
    (directory / name).write_text(text, encoding="utf8")


class ProfileRunTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.repo = root / "repo"
        self.policy = root / "operator"
        self.policy.mkdir()
        settings(self.policy, "otk.profiles.toml", POLICY)
        settings(self.policy, "otk.toml", '[project]\nsource="src/cf"\n[environment]\nrunDir="'
              + (root / "runs").as_posix() + '"\n[hook]\nbase="HEAD^"\n')
        run(root, "init", "-q", "repo")
        run(self.repo, "config", "user.email", "t@example.invalid")
        run(self.repo, "config", "user.name", "t")
        self.mod = "src/cf/CommonModules/М/Ext/Module.bsl"
        write(self.repo, "src/cf/Configuration.xml", CONFIG)
        write(self.repo, "src/cf/CommonModules/М.xml", FLAGS)
        write(self.repo, self.mod, BASE_MODULE)
        run(self.repo, "add", ".")
        run(self.repo, "commit", "-qm", "base")
        write(self.repo, self.mod, BASE_MODULE.replace("А = 1;", "А = 2;"))
        run(self.repo, "add", self.mod)
        write(self.repo, self.mod, BASE_MODULE + "\nФункция Сбой() Экспорт\n"
              "Возврат Справочники.ОТКНесуществующийОбъект;\nКонецФункции\n")
        # The checked branch cannot override the trusted policy.
        settings(self.repo, "otk.profiles.toml", POLICY.replace('pre-commit="full"', 'pre-commit="quick"'))
        settings(self.repo, "otk.toml", '[checks]\nmetadata="off"\n')

    def check(self, target, **kwargs):
        return profile_run.execute(self.repo, self.policy, "quick", target, log=lambda _: None, **kwargs)

    def test_partial_and_quick(self):
        staged = self.check("staged")
        work = self.check("worktree", include_new=[])
        self.assertEqual((staged["code"], staged["effectiveProfile"]), (0, "full"))
        self.assertEqual((work["code"], work["effectiveProfile"]), (1, "quick"))
        self.assertEqual(gitdiff.git(self.repo, "rev-parse", staged["head"] + ":" + self.mod),
                         gitdiff.git(self.repo, "rev-parse", ":" + self.mod))
        self.assertEqual(gitdiff.git(self.repo, "rev-parse", work["head"] + ":" + self.mod),
                         gitdiff.git(self.repo, "hash-object", self.mod))

    def test_plan_explains_policy_and_times_completed_runs(self):
        first = self.check("staged")
        plan = json.loads((Path(first["runDir"]) / "otk.json").read_text("utf8"))
        info = plan["profileExplanation"]
        self.assertIn("required.pre-commit", info["reason"])
        self.assertEqual((info["requested"], info["profile"]), ("quick", "full"))
        self.assertEqual(info["checks"][0]["executor"], "ОТК")
        self.assertIn("queries", info["omittedChecks"])
        self.assertTrue(info["coverageLost"])
        self.assertEqual(info["duration"]["source"], "unknown")
        retried = self.check("staged")["profileExplanation"]
        self.assertEqual(retried["duration"]["samples"], 1)
        self.assertGreater(retried["duration"]["seconds"], 0)
        preview = self.check("staged", preview=True)["profileExplanation"]
        self.assertEqual(preview["duration"]["source"], "unknown")

    def test_advisory_staged_is_exact_and_cannot_satisfy_hook(self):
        light = self.check("staged", preview=True)
        self.assertEqual((light["effectiveProfile"], light["phase"], light["mandatory"]),
                         ("quick", "intermediate", False))
        self.assertEqual(light["code"], 0)
        self.assertEqual(light["bsllsCache"], "not-run")
        self.assertEqual(gitdiff.git(self.repo, "rev-parse", light["head"] + ":" + self.mod),
                         gitdiff.git(self.repo, "rev-parse", ":" + self.mod))
        protected = self.check("staged")
        self.assertEqual((protected["effectiveProfile"], protected["mandatory"]), ("full", True))

    def test_ci_uses_committed_revision_and_publishes_policy(self):
        run(self.repo, "commit", "-qm", "staged")
        dest = self.policy / "artifacts"
        self.assertEqual(cli.main(["ci", "gate", "--repo", str(self.repo), "--profile-policy", str(self.policy),
                                   "--base", "HEAD^", "--artifacts", str(dest)]), 0)
        data = json.loads(next(dest.glob("*/profile-result.json")).read_text("utf8"))
        self.assertEqual((data["phase"], data["effectiveProfile"], data["head"]),
                         ("ci", "full", gitdiff.rev(self.repo, "HEAD")))

    def test_only_ci_revision_can_use_operator_exclusive_checkout(self):
        run(self.repo, "commit", "-qm", "staged")
        settings(self.policy, "otk.profiles.toml", POLICY.replace('purpose="gate"\nchecks=["metadata"]',
                 'purpose="gate"\nchecks=["metadata","analyzers"]\nanalyzers=["bslls","bsl-analyzer"]'))
        with patch.object(profile_run.pipeline, "gate_run", side_effect=RuntimeError("stop")) as gate:
            def exclusive(target):
                with self.assertRaisesRegex(RuntimeError, "stop"):
                    self.check(target)
                return gate.call_args.args[3].exclusive_checkout

            self.assertFalse(exclusive("revision"))
            policy = self.policy / "otk.toml"
            policy.write_text(policy.read_text("utf8").replace("[environment]",
                              "[environment]\nciExclusiveCheckout=true"), encoding="utf8")
            self.assertTrue(exclusive("revision"))
            self.assertFalse(exclusive("staged"))
            self.assertFalse(exclusive("worktree"))

    def test_gate_entry_and_failure_of_required_analyzer(self):
        settings(self.policy, "otk.profiles.toml", POLICY.replace('purpose="gate"\nchecks=["metadata"]',
              'purpose="gate"\nchecks=["metadata","analyzers"]\nanalyzers=["bslls"]'))
        with patch("otk_1c.analyzers.find", return_value=None):
            failed = self.check("staged")
            self.assertEqual(failed["code"], 2)
            self.assertTrue(failed["runDir"])
            self.assertTrue(any(i.get("what") == "BSL LS" for i in failed["notChecked"]))
            self.assertEqual(cli.main(["gate", "--base", "HEAD", "--staged", "--repo", str(self.repo),
                                       "--profile-policy", str(self.policy), "--json"]), 2)
        with self.assertRaises(ValueError):
            self.check("staged", include_new=[])

    def test_working_profile_can_require_platform_and_static_profile_never_uses_database(self):
        settings(self.policy, "otk.profiles.toml", POLICY.replace(
            '[profiles.quick]\nchecks=["metadata"]', '[profiles.quick]\nchecks=["metadata","queries"]'))
        with patch("otk_1c.integrations.profile_run.pipeline.gate_run", side_effect=RuntimeError("stop")) as gate:
            with self.assertRaisesRegex(RuntimeError, "stop"):
                self.check("worktree")
            opts = gate.call_args.args[3]
            self.assertTrue(opts.worktree)
            self.assertFalse(opts.static_only)
        with (patch.dict("os.environ", {"OTK_IB": str(self.policy / "unused")}),
              patch("otk_1c.integrations.profile_run.pipeline.runner.run") as runner):
            self.assertEqual(self.check("staged")["code"], 0)
            runner.assert_not_called()

    def test_operator_binding_and_fail_closed(self):
        with self.assertRaises(ValueError):
            profile_run.policy_root(self.repo, self.repo)
        settings(self.policy, "otk.profiles.toml", POLICY.replace('ci="full"', 'ci="quick"'))
        with self.assertRaises(ValueError):
            self.check("revision")
        settings(self.policy, "otk.profiles.toml", POLICY.replace('pre-commit="full"', ''))
        with self.assertRaises(ValueError):
            self.check("staged")

    def test_mcp_rejects_input_overrides(self):
        for args in ({"profile": "quick", "input": "revision", "base": "HEAD"},
                     {"input": "staged", "includeNew": []}, {"input": "staged", "checks": {}},
                     {"input": "worktree", "repo": ".."}):
            result = mcp.dispatch(None, {"id": 1, "method": "tools/call",
                                         "params": {"name": "otk_run_profile", "arguments": args}},
                                  repo=self.repo, run_profiles=self.policy)["result"]
            self.assertTrue(result["isError"])
