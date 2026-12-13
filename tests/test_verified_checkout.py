"""Checkout admission and operation identity through the gate entry point."""
import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from otk_1c import config
from otk_1c.gate import pipeline, report
from otk_1c.sources import checkout, gitdiff, workspace
from test_collect import BASE_MODULE, CONFIG, FLAGS, HEAD_MODULE, run, write


class TestGitEnvironment(unittest.TestCase):
    def test_repo_env_preserves_custom_index(self):
        env = {"git_dir": "other", "GIT_WORK_TREE": "other-tree", "Git_Common_Dir": "common",
               "GIT_OBJECT_DIRECTORY": "objects", "GIT_INDEX_FILE": "selected-index", "PATH": "bin"}
        self.assertEqual(gitdiff.repo_env(env), {"GIT_INDEX_FILE": "selected-index", "PATH": "bin"})

class TestSignature(unittest.TestCase):
    def test_public_diagnostics_drop_untrusted_fields(self):
        details = {"signature": "missing", "result": "secret", "files": True, "path": "secret",
                   "seconds": {"secret": 1, "initialStamp": "secret", "gitTree": 0.1}}
        public = report.public_summary({"checkoutVerification": details, "findings": [], "infra": []})
        self.assertEqual(public["checkoutVerification"], {"signature": "missing", "seconds": {"gitTree": 0.1}})

    def test_exact_record_and_miss_reasons(self):
        for size in (40, 64):
            tree, stamp = "a" * size, "b" * 64
            record = f"{tree} {stamp}".encode()
            for value, reason in (
                (None, "missing"), (b"", "invalid"), (record + b" ", "invalid"),
                (record, "hit"), (record.replace(b"a", b"c"), "tree-changed"),
                (record.replace(b"b", b"c"), "stamp-changed"),
                (record.replace(b"a", b"c").replace(b"b", b"d"), "tree-and-stamp-changed"),
            ):
                self.assertEqual(checkout.signature_reason(value, tree, stamp), reason)

    def test_failed_checks_are_measured_without_publishing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            plan = dict(source="src", sourceFormat="designer-xml", headSha="a" * 40)
            source = SimpleNamespace(oid="b" * 40, files={})
            for raw, reason in [(False, "blob-mismatch"), (True, "changed-during-admission")]:
                info = {}
                with (patch.object(checkout.GitSource, "open", return_value=source),
                      patch.object(checkout, "_stamp", side_effect=["a" * 64, "b" * 64]),
                      patch.object(checkout, "_raw_matches", return_value=raw)):
                    self.assertIsNone(checkout.admit(repo, plan, root, root, details=info))
                self.assertEqual(info["result"], reason)
                self.assertEqual(info["signature"], "missing")
                self.assertIn("verifyBlobs", info["seconds"])
                self.assertEqual("confirmStamp" in info["seconds"], raw)
                self.assertFalse((root / "checkout-signature-v1").exists())
                self.assertNotIn(str(root), str(info))


class TestBlobComparison(unittest.TestCase):
    def test_each_shard_rejects_a_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            oid = hashlib.sha1(b"blob 1\0x", usedforsecurity=False).hexdigest().encode()
            files = {str(i): oid for i in range(512)}
            for name in files:
                (root / name).write_bytes(b"x")
            source = SimpleNamespace(files=files)
            self.assertTrue(checkout._raw_matches(root, source))
            for i in range(508, 512):
                path = root / str(i)
                path.write_bytes(b"y")
                self.assertFalse(checkout._raw_matches(root, source))
                path.write_bytes(b"x")


class TestCheckout(unittest.TestCase):
    def setUp(self):
        if os.environ.get("OTK_TEST_GIT") != "1":
            self.skipTest("требуется OTK_TEST_GIT=1")
        self.enterContext(patch.dict(os.environ))
        # Git's repository-local environment would redirect commands away from the fixture.
        for name in (
            "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_COMMON_DIR", "GIT_CONFIG", "GIT_CONFIG_COUNT",
            "GIT_CONFIG_PARAMETERS", "GIT_DIR", "GIT_GRAFT_FILE", "GIT_IMPLICIT_WORK_TREE", "GIT_INDEX_FILE",
            "GIT_NAMESPACE", "GIT_NO_REPLACE_OBJECTS", "GIT_OBJECT_DIRECTORY", "GIT_PREFIX",
            "GIT_QUARANTINE_PATH", "GIT_REPLACE_REF_BASE", "GIT_SHALLOW_FILE", "GIT_WORK_TREE",
        ):
            os.environ.pop(name, None)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "repo"
        run(self.root, "init", "-q", "repo")
        run(self.repo, "config", "user.email", "t@example.invalid")
        run(self.repo, "config", "user.name", "t")
        run(self.repo, "config", "core.autocrlf", "false")
        self.src = self.repo / "src/cf"
        self.module = "CommonModules/М/Ext/Module.bsl"
        write(self.src, "Configuration.xml", CONFIG)
        write(self.src, "CommonModules/М.xml", FLAGS)
        write(self.src, self.module, BASE_MODULE)
        write(self.repo, ".gitignore", "*.ignored\n")
        run(self.repo, "add", ".")
        run(self.repo, "commit", "-qm", "base")
        write(self.src, self.module, HEAD_MODULE)
        run(self.repo, "add", ".")
        self.cfg = config._merge(config.load(self.repo, {}), {
            "checks": {"analyzers": "off", "platform-api": "off"},
            "environment": {"ib": str(self.root / "fake"), "runDir": str(self.root / "runs")}})
        self.cfg["project"]["source"] = "src/cf"

    def gate(self, opts, callback=None, parent_check=None):
        self.run_dir = workspace.new_run(self.cfg, self.repo)
        observed = []

        def probe(repo, plan, cfg, run_dir, tree, **kwargs):
            observed.append(Path(tree))
            self.assertEqual((Path(tree) / "src/cf" / self.module).read_text(encoding="utf-8-sig").splitlines(),
                             HEAD_MODULE.splitlines())
            if callback:
                callback()
            if parent_check:
                parent_check(config.parent_dir(repo, cfg))
            return pipeline.runner.write(run_dir, {"timings": {}, "results": []}, kwargs["gate"], plan)

        def analyze(cfg, repo, run_dir, plan, tree, *args):
            observed.append(tree())
            return [], {}

        with patch.object(pipeline.runner, "run", side_effect=probe), patch.object(pipeline.analyzers, "run",
                                                                                   side_effect=analyze):
            summary = pipeline.gate_run(self.repo, self.cfg, self.run_dir, opts, log=lambda _: None)
        self.assertEqual(observed[0], observed[1])
        return observed[0], summary

    def test_staged_merge_parent_is_exact_and_rechecked(self):
        parent = gitdiff.rev(self.repo, "HEAD")
        other = gitdiff.git(self.repo, "commit-tree", "HEAD^{tree}", "-p", parent, "-m", "fixture").strip()
        marker = self.repo / ".git/MERGE_HEAD"
        self.assertFalse(pipeline._merge_parent(self.repo, other))
        marker.write_text(other + "\n" + parent + "\n", encoding="ascii")
        self.assertFalse(pipeline._merge_parent(self.repo, other))
        marker.write_text(other + "\n", encoding="ascii")
        self.assertEqual(pipeline._staged_base(self.repo, parent, other), other)
        self.assertEqual(pipeline._staged_base(self.repo, parent, "HEAD"), parent)
        opts = pipeline.GateOptions(base=other, staged=True)
        self.gate(opts, lambda: marker.write_text(parent + "\n", encoding="ascii"))
        proof = json.loads((self.run_dir / "input-check.json").read_bytes())
        self.assertFalse(proof["valid"])

    def test_worktree_snapshot_reads_flagged_regular_input(self):
        for flag in ("assume-unchanged", "skip-worktree"):
            with self.subTest(flag=flag):
                path = "src/cf/" + self.module
                run(self.repo, "update-index", "--" + flag, path)
                try:
                    staged = checkout.index_tree(self.repo)
                    write(self.src, self.module, "saved " + flag)
                    self.assertNotEqual(checkout.index_tree(self.repo, ()), staged)
                    self.assertEqual(checkout.index_tree(self.repo), staged)
                finally:
                    run(self.repo, "update-index", "--no-" + flag, path)

    def test_sparse_present_worktree_input_is_captured(self):
        path = "src/cf/" + self.module
        run(self.repo, "commit", "-qm", "head")
        run(self.repo, "sparse-checkout", "set", "--no-cone", "/.gitignore")
        staged = checkout.index_tree(self.repo)
        with self.assertRaisesRegex(gitdiff.GitError, "incomplete sparse checkout"):
            checkout.index_tree(self.repo, ())
        write(self.src, "Configuration.xml", CONFIG)
        write(self.src, "CommonModules/М.xml", FLAGS)
        write(self.src, self.module, "saved sparse module")
        new = "src/cf/new sparse note.txt"
        write(self.repo, new, "selected outside sparse patterns")
        checkout.validate_selection(self.repo, "src/cf", (new,))
        tree = checkout.index_tree(self.repo, (new,))
        self.assertEqual(gitdiff.git(self.repo, "show", tree + ":" + path).lstrip("\ufeff"), "saved sparse module")
        self.assertIn(new, gitdiff.git(self.repo, "ls-tree", "-r", "--name-only", tree).splitlines())
        self.assertEqual(checkout.index_tree(self.repo), staged)

    def test_filtered_working_input_is_rejected(self):
        write(self.src, ".gitattributes", "*.bsl filter=external\n")
        with self.assertRaisesRegex(gitdiff.GitError, "unsupported Git attribute"):
            checkout.index_tree(self.repo, ())
        self.assertTrue(checkout.index_tree(self.repo))

    def test_linked_worktree_uses_its_own_staged_index(self):
        linked = self.root / "linked"
        run(self.repo, "worktree", "add", "--detach", str(linked), "HEAD")
        path = "src/cf/" + self.module
        write(linked, path, "linked staged")
        run(linked, "add", "--", path)
        write(linked, path, "linked saved")

        tree = checkout.index_tree(linked)
        self.assertNotEqual(tree, checkout.index_tree(self.repo))
        self.assertEqual(gitdiff.git(linked, "show", tree + ":" + path).lstrip("\ufeff"), "linked staged")
        saved = checkout.index_tree(linked, ())
        self.assertEqual(gitdiff.git(linked, "show", saved + ":" + path).lstrip("\ufeff"), "linked saved")
        self.assertEqual(checkout.index_tree(linked), tree)

    def test_filter_state_names_are_checked_against_driver_configuration(self):
        staged = checkout.index_tree(self.repo)
        write(self.src, ".gitattributes", "*.bsl -filter\n")
        self.assertEqual(checkout.index_tree(self.repo, ()), staged)
        for value in ("unset", "unspecified"):
            with self.subTest(value=value):
                write(self.src, ".gitattributes", f"*.bsl filter={value}\n")
                run(self.repo, "config", f"filter.{value}.required", "true")
                try:
                    with self.assertRaisesRegex(gitdiff.GitError, "unsupported Git attribute filter"):
                        checkout.index_tree(self.repo, ())
                    self.assertEqual(checkout.index_tree(self.repo), staged)
                finally:
                    run(self.repo, "config", "--remove-section", f"filter.{value}")

    def test_inactive_filter_named_unspecified_is_allowed(self):
        staged = checkout.index_tree(self.repo)
        run(self.repo, "config", "filter.unspecified.smudge", "unused")
        write(self.src, ".gitattributes", "*.bsl filter=unspecified\n")
        self.assertEqual(checkout.index_tree(self.repo, ()), staged)
        run(self.repo, "config", "filter.unspecified.required", "true")
        write(self.src, ".gitattributes", "*.bsl !filter\n")
        self.assertEqual(checkout.index_tree(self.repo, ()), staged)
        (self.src / ".gitattributes").unlink()
        self.assertEqual(checkout.index_tree(self.repo, ()), staged)

    def test_worktree_always_requests_content_refresh(self):
        # A normal unchanged input still requires content processing on each
        # capture (including the final verification), rather than a stat check.
        with patch.object(checkout, "_git_bytes", wraps=checkout._git_bytes) as git:
            first = checkout.index_tree(self.repo, ())
            self.assertEqual(first, checkout.index_tree(self.repo, ()))
        refresh = [c for c in git.call_args_list if "--renormalize" in c.args]
        self.assertEqual(len(refresh), 2)
        self.assertTrue(all("--pathspec-from-file=-" not in call.args for call in refresh))
        with patch.object(checkout, "_check_working_inputs", side_effect=AssertionError("worktree read")):
            self.assertEqual(first, checkout.index_tree(self.repo))

    def test_worktree_checks_attributes_on_all_tracked_inputs(self):
        write(self.repo, "other.txt", "indexed")
        run(self.repo, "add", "other.txt")
        staged = checkout.index_tree(self.repo)
        write(self.repo, "other.txt", "saved outside scope")
        write(self.repo, ".gitattributes", "other.txt filter=external\n")
        with self.assertRaisesRegex(gitdiff.GitError, r"other\.txt: unsupported Git attribute filter"):
            checkout.index_tree(self.repo, ())
        self.assertEqual(checkout.index_tree(self.repo), staged)

    def test_literal_names_and_deletion_in_worktree_snapshot(self):
        names = ("src/cf/имя [1].txt", "src/cf/other [1].txt")
        for name in names:
            write(self.repo, name, "old")
        run(self.repo, "add", ".")
        write(self.repo, names[0], "new")
        (self.repo / names[1]).unlink()
        new = "src/cf/новое [2].txt"
        write(self.repo, new, "selected")
        checkout.validate_selection(self.repo, "src/cf", (new,))
        tree = checkout.index_tree(self.repo, (new,))
        self.assertEqual(gitdiff.git(self.repo, "show", tree + ":" + names[0]).lstrip("\ufeff"), "new")
        self.assertEqual(gitdiff.git(self.repo, "show", tree + ":" + new).lstrip("\ufeff"), "selected")
        self.assertNotIn(names[1], gitdiff.git(self.repo, "ls-tree", "-r", "--name-only", tree))

    def test_missing_required_selection_reports_path(self):
        name = "src/cf/lost.txt"
        with self.assertRaisesRegex(gitdiff.GitError, name):
            checkout.validate_selection(self.repo, "src/cf", (name,))

    def test_selection_parent_component_is_file_reports_path(self):
        write(self.src, "notes", "ordinary file")
        name = "src/cf/notes/new.txt"
        with self.assertRaisesRegex(gitdiff.GitError, name):
            checkout.validate_selection(self.repo, "src/cf", (name,))

    @unittest.skipIf(os.name == "nt", "имена POSIX с байтами вне UTF-8")
    def test_selection_preserves_raw_filename_bytes(self):
        raw = b"src/cf/note-\xff.txt"
        name = os.fsdecode(raw)
        (self.repo / name).write_bytes(b"ordinary file")
        checkout.validate_selection(self.repo, "src/cf", (name,))
        tree = checkout.index_tree(self.repo, (name,))
        entries = checkout._git_bytes(self.repo, "ls-tree", "-r", "--name-only", "-z", tree)
        self.assertIn(raw, entries.split(b"\0"))

    def test_selected_path_is_rechecked_before_add(self):
        name = "src/cf/notes"
        write(self.repo, name, "ordinary file")
        checkout.validate_selection(self.repo, "src/cf", (name,))
        (self.repo / name).unlink()
        (self.repo / name).mkdir()
        with self.assertRaisesRegex(gitdiff.GitError, name):
            checkout.index_tree(self.repo, (name,))

    def test_selected_path_must_be_in_the_resulting_index(self):
        name = "src/cf/new.txt"
        write(self.repo, name, "ordinary file")
        read_entries = checkout._index_entries
        observed = []

        def entries(repo, env):
            actual = read_entries(repo, env)
            observed.append(actual)
            return observed[0]

        with patch.object(checkout, "_index_entries", side_effect=entries):
            with self.assertRaisesRegex(gitdiff.GitError, "частный индекс"):
                checkout.index_tree(self.repo, (name,))
        self.assertIn(os.fsencode(name), {path for _, path in observed[1]})

    def test_worktree_removes_file_replaced_by_directory(self):
        name = "src/cf/notes"
        write(self.repo, name, "file")
        run(self.repo, "add", name)
        staged = checkout.index_tree(self.repo)
        (self.repo / name).unlink()
        child = name + "/guide.md"
        write(self.repo, child, "new guide")
        tree = checkout.index_tree(self.repo, ())
        self.assertNotIn(name, gitdiff.git(self.repo, "ls-tree", "-r", "--name-only", tree))
        tree = checkout.index_tree(self.repo, (child,))
        self.assertEqual(gitdiff.git(self.repo, "show", tree + ":" + child).lstrip("\ufeff"), "new guide")
        self.assertEqual(checkout.index_tree(self.repo), staged)

    def test_checkout_git_failure_preserves_stderr(self):
        import subprocess
        failure = subprocess.CompletedProcess([], 1, b"", b"git input unavailable")
        with patch.object(checkout.subprocess, "run", return_value=failure):
            with self.assertRaisesRegex(gitdiff.GitError, "git input unavailable"):
                checkout._check_working_inputs(self.repo, b"file\0", {})

    def test_cf_pre_checks_saved_module(self):
        from otk_1c.integrations import platform_tools

        self.cfg["hook"] = {"base": "HEAD"}
        run(self.repo, "restore", "--source=HEAD", "--staged", "--worktree", ".")
        path = "src/cf/" + self.module
        for flag in ("assume-unchanged", "skip-worktree"):
            with self.subTest(flag=flag):
                run(self.repo, "update-index", "--" + flag, path)
                try:
                    before = gitdiff.git(self.repo, "ls-files", "-v", "--stage", "--", path)
                    write(self.src, self.module, BASE_MODULE + "\nФункция Ошибка() Экспорт\n"
                          "Возврат Справочники.ОТКНесуществующийОбъект;\nКонецФункции\n")
                    self.assertEqual(platform_tools.cf_pre(self.repo, self.cfg, {}, lambda _: None, False), 1)
                    self.assertEqual(gitdiff.git(self.repo, "ls-files", "-v", "--stage", "--", path), before)
                finally:
                    run(self.repo, "update-index", "--no-" + flag, path)
                    run(self.repo, "restore", "--", path)

    def test_cf_pre_emits_first_blocker_before_analyzer(self):
        from otk_1c.integrations import platform_tools

        self.cfg["hook"] = {"base": "HEAD"}
        write(self.src, self.module, BASE_MODULE + "\nФункция Ошибка() Экспорт\n"
              "Возврат Справочники.ОТКНесуществующийОбъект;\nКонецФункции\n")
        events = []

        def analyze(*args):
            blockers = [line for line in events if line.startswith("OTK_BLOCKER ")]
            self.assertEqual(len(blockers), 1)
            self.assertIn("metadata-ref", json.loads(blockers[0].removeprefix("OTK_BLOCKER ")))
            self.assertIn(self.module, json.loads(blockers[0].removeprefix("OTK_BLOCKER ")))
            return [], {}

        with patch.object(pipeline.analyzers, "run", side_effect=analyze):
            code = platform_tools.cf_pre(self.repo, self.cfg, {}, events.append, False)
        self.assertEqual(code, 1)

    def test_parent_is_part_of_verified_input(self):
        import shutil
        parent = self.root / "parent"
        shutil.copytree(self.src, parent)
        opts = pipeline.GateOptions(base="HEAD", staged=True, parent=str(parent))
        _, result = self.gate(opts, lambda: write(parent, self.module, "changed parent"))
        self.assertEqual(result["code"], 2)
        self.assertEqual(report.from_files(self.run_dir)["code"], 2)

    def test_parent_capture_survives_loss_of_original(self):
        import shutil
        from argparse import Namespace

        from otk_1c import cli
        from otk_1c.errors import InfraError

        parent = self.root / "parent"
        shutil.copytree(self.src, parent)
        opts = pipeline.GateOptions(base="HEAD", staged=True, parent=str(parent))
        _, stable = self.gate(opts)
        self.assertEqual(stable["code"], 0)
        with self.assertRaises(InfraError):
            cli._plan_path(Namespace(plan=str(self.run_dir / "otk.json")), self.cfg, self.repo)
        expected = (parent / self.module).read_bytes()
        captured_paths = []

        def check_captured(captured):
            captured_paths.append(captured)
            self.assertNotEqual(captured, parent)
            self.assertFalse(parent.exists())
            self.assertEqual((captured / self.module).read_bytes(), expected)

        _, changed = self.gate(opts, lambda: parent.rename(self.root / "moved"), check_captured)
        self.assertEqual(len(captured_paths), 1)
        self.assertEqual(changed["code"], 2)
        self.assertFalse(json.loads((self.run_dir / "input-check.json").read_text())["valid"])

    def test_direct_git_reads_request_canonical_objects(self):
        import subprocess

        from otk_1c.sources.git_source import GitSource
        with patch.object(subprocess, "Popen", wraps=subprocess.Popen) as reader:
            sha = gitdiff.rev(self.repo, "HEAD")
            expected = gitdiff.show(self.repo, sha, "src/cf/" + self.module)
            direct = GitSource.open(self.repo, sha, "src/cf", self.root / "read")
            self.assertIsNotNone(direct)
            try:
                self.assertEqual(direct.read(self.module).splitlines(), expected.lstrip("\ufeff").splitlines())
            finally:
                direct.close()
            tree = workspace.materialize(self.repo, sha, "src/cf", self.root / "trees")
            self.assertEqual((tree / "src/cf" / self.module).read_text(encoding="utf-8-sig").splitlines(),
                             expected.lstrip("\ufeff").splitlines())
        for call in reader.call_args_list:
            self.assertIn("--no-replace-objects", call.args[0])

    def test_active_refs_exist_without_history(self):
        def during_run():
            refs = gitdiff.git(self.repo, "for-each-ref", "--format=%(refname)", "refs/otk/active/")
            self.assertEqual(len(refs.splitlines()), 2)
        self.gate(pipeline.GateOptions(base="HEAD", staged=True), during_run)
        self.assertFalse(gitdiff.git(self.repo, "for-each-ref", "refs/otk/active/").strip())
        self.assertFalse((self.run_dir / "history-ref").exists())

    def test_parallel_revision_rejects_checkout_mutation(self):
        run(self.repo, "commit", "-qm", "head")
        opts = pipeline.GateOptions(base="HEAD^", strict_ci=True, exclusive_checkout=True)
        self.cfg["checks"]["analyzers"] = "on"
        self.cfg["environment"]["ciOverlapPlatform"] = True

        def mutate():
            write(self.src, self.module, "changed while platform is running")

        _, result = self.gate(opts, mutate)
        self.assertIn("overlap", result["timings"])
        self.assertEqual(result["code"], 2)
        self.assertFalse(json.loads((self.run_dir / "input-check.json").read_bytes())["valid"])

    def test_gate_shares_only_index(self):
        opts = pipeline.GateOptions(base="HEAD", staged=True, exclusive_checkout=True)
        seen = []

        def probe():
            lease = workspace.verified_checkout.get()
            self.assertIsNotNone(lease)
            with patch.object(workspace, "_tree_entries", side_effect=AssertionError("duplicate index")):
                first = checkout.GitSource.open(*lease.key)
                second = checkout.GitSource.open(*lease.key)
            self.assertIs(first.files, second.files)
            self.assertIsNone(first.process)
            try:
                self.assertEqual(first.read(self.module), second.read(self.module))
                self.assertIsNot(first.process, second.process)
                first.close()
                self.assertIsNotNone(second.read(self.module))
                with self.assertRaises(TypeError):
                    second.files[self.module] = b"bad"
            finally:
                first.close()
                second.close()
            other = checkout.GitSource.open(*lease.key[:3], self.root / "other")
            self.assertIsNot(first.files, other.files)
            other.close()
            seen.append(True)

        self.gate(opts, probe)
        self.assertEqual(seen, [True])
        self.assertIsNone(workspace.verified_checkout.get())

    def test_owned_repeat_reuses_root_and_stat_cache(self):
        opts = pipeline.GateOptions(base="HEAD", staged=True, exclusive_checkout=True)
        with patch.object(workspace, "materialize", side_effect=AssertionError("full extraction")):
            path, first = self.gate(opts)
            with patch.object(checkout, "_raw_matches", side_effect=AssertionError("full content pass")):
                _, second = self.gate(opts)
        self.assertEqual(path, self.repo)
        _, isolated = self.gate(pipeline.GateOptions(base="HEAD", staged=True))
        for field in ("findings", "notChecked", "uncovered", "infra", "code"):
            self.assertEqual(first[field], isolated[field])
            self.assertEqual(second[field], isolated[field])
        self.assertIn("checkout.verify", second["timings"])
        cold, warm = first["checkoutVerification"], second["checkoutVerification"]
        self.assertEqual((cold["signature"], warm["signature"]), ("missing", "hit"))
        self.assertTrue(warm["finalStampValid"])
        self.assertEqual(report.public_summary(second)["checkoutVerification"], warm)
        for key in ("gitTree", "initialStamp", "readSignature", "finalStamp", "finalIndex"):
            self.assertGreaterEqual(warm["seconds"][key], 0)
        for key in ("verifyBlobs", "confirmStamp", "publishSignature"):
            self.assertIn(key, cold["seconds"])
            self.assertNotIn(key, warm["seconds"])
        self.assertEqual(second["timings"]["checkout.materialize"], 0)
        self.assertGreater(isolated["timings"]["checkout.materialize"], 0)

    def test_partial_stage_and_index_change(self):
        write(self.src, self.module, "unstaged")
        opts = pipeline.GateOptions(base="HEAD", staged=True, exclusive_checkout=True)
        index_before = checkout.index_tree(self.repo)
        path, _ = self.gate(opts)
        self.assertNotEqual(path, self.repo)
        self.assertEqual(checkout.index_tree(self.repo), index_before)
        _, result = self.gate(opts, lambda: run(self.repo, "add", "."))
        self.assertEqual(result["code"], 2)
        self.assertEqual(report.from_files(self.run_dir)["code"], 2)

    def test_ignored_extra_and_lost_stability(self):
        opts = pipeline.GateOptions(base="HEAD", staged=True, exclusive_checkout=True)
        extra = self.src / "extra.ignored"
        extra.touch()
        self.assertNotEqual(self.gate(opts)[0], self.repo)
        extra.unlink()
        path, result = self.gate(opts, lambda: write(self.src, self.module, BASE_MODULE))
        self.assertEqual(path, self.repo)
        self.assertEqual(result["infra"][-1]["reasonCode"], "input-changed")

    def test_checkout_detects_moved_source_directory(self):
        opts = pipeline.GateOptions(base="HEAD", staged=True, exclusive_checkout=True)

        def move_source():
            temporary = self.src.with_name(self.src.name + "-temporary")
            self.src.rename(temporary)
            temporary.rename(self.src)

        path, result = self.gate(opts, move_source)
        self.assertEqual(path, self.repo)
        self.assertEqual(result["infra"][-1]["reasonCode"], "input-changed")

    def test_reports_inside_repo_use_isolation_without_input_change(self):
        self.cfg["environment"]["runDir"] = str(self.repo / "runs")
        opts = pipeline.GateOptions(base="HEAD", staged=True, exclusive_checkout=True)
        path, result = self.gate(opts)
        self.assertNotEqual(path, self.repo)
        self.assertFalse(result["infra"])

    def test_staged_parent_change_invalidates_verdict(self):
        opts = pipeline.GateOptions(base="HEAD", staged=True, exclusive_checkout=True)
        _, result = self.gate(opts, lambda: run(self.repo, "commit", "-qm", "moved parent"))
        self.assertEqual(result["code"], 2)
        self.assertEqual(report.from_files(self.run_dir)["code"], 2)

    def test_external_hardlink_uses_isolation(self):
        import os
        os.link(self.src / self.module, self.root / "external.bsl")
        opts = pipeline.GateOptions(base="HEAD", staged=True, exclusive_checkout=True)
        self.assertNotEqual(self.gate(opts)[0], self.repo)

    def test_selected_new_only(self):
        write(self.src, "new file.txt", "selected")
        write(self.src, "other file.txt", "other")
        run(self.repo, "rm", "-q", "src/cf/CommonModules/М.xml")
        new = "src/cf/new file.txt"
        opts = pipeline.GateOptions(base="HEAD", worktree=True, include_new=(new,), exclusive_checkout=True)
        before = checkout.index_tree(self.repo)
        self.assertNotEqual(self.gate(opts)[0], self.repo)
        self.assertEqual(before, checkout.index_tree(self.repo))
        plan = json.loads((self.run_dir / "otk.json").read_text(encoding="utf8"))
        names = gitdiff.git(self.repo, "ls-tree", "-r", "--name-only", plan["headSha"])
        self.assertIn(new, names)
        self.assertNotIn("other file.txt", names)
        self.assertNotIn("CommonModules/М.xml", names)

    def test_ci_ref_moves_and_filtered_bytes_fall_back(self):
        run(self.repo, "commit", "-qm", "head")
        run(self.repo, "branch", "candidate")
        opts = pipeline.GateOptions(base="HEAD~1", head="candidate", exclusive_checkout=True)
        path, result = self.gate(opts, lambda: run(self.repo, "branch", "-f", "candidate", "HEAD~1"))
        self.assertEqual(path, self.repo)
        self.assertFalse(result["infra"])
        write(self.repo, ".gitattributes", "*.txt text eol=crlf\n")
        (self.src / "transformed.txt").write_bytes(b"a\r\n")
        run(self.repo, "add", ".")
        for mode in ("staged", "worktree"):
            with self.subTest(mode=mode):
                opts = pipeline.GateOptions(base="HEAD", exclusive_checkout=True, **{mode: True})
                tree, verdict = self.gate(opts)
                self.assertNotEqual(tree, self.repo)
                self.assertFalse(verdict["infra"])

    def test_interrupted_verification_does_not_publish(self):
        opts = pipeline.GateOptions(base="HEAD", staged=True, exclusive_checkout=True)
        with (patch.object(checkout, "_raw_matches", side_effect=KeyboardInterrupt),
              self.assertRaises(KeyboardInterrupt)):
            self.gate(opts)
        self.assertFalse((self.run_dir / ".completed").exists())
        self.assertEqual(report.from_files(self.run_dir)["code"], 2)
        self.assertFalse((self.run_dir.parent / "cache/checkout-signature-v1").exists())
        path, result = self.gate(opts)
        self.assertEqual(path, self.repo)
        self.assertFalse(result["infra"])

    def test_managed_owner_read_failures_report_config_invalid(self):
        from otk_1c.errors import InfraError
        from otk_1c.sources import managed

        workspace.new_run(self.cfg, self.repo)
        with managed.lease(self.repo, self.cfg) as slot:
            owner = slot / "owner"
            expected = owner.read_bytes()
        owner.write_bytes(b"\xff")
        with self.assertRaisesRegex(InfraError, "owner") as failure:
            with managed.lease(self.repo, self.cfg):
                self.fail("unreadable owner admitted")
        self.assertEqual(failure.exception.code, "config-invalid")
        self.assertEqual(owner.read_bytes(), b"\xff")
        owner.write_bytes(expected)
        original_read = Path.read_text

        def unreadable(path, *args, **kwargs):
            if path == owner:
                raise PermissionError("owner temporarily unreadable")
            return original_read(path, *args, **kwargs)

        with patch.object(Path, "read_text", unreadable):
            with self.assertRaisesRegex(InfraError, "owner") as failure:
                with managed.lease(self.repo, self.cfg):
                    self.fail("unreadable owner admitted")
        self.assertEqual(failure.exception.code, "config-invalid")
        self.assertEqual(owner.read_bytes(), expected)
        with managed.lease(self.repo, self.cfg) as recovered:
            self.assertEqual(recovered, slot)

    def test_managed_initial_filesystem_failures_report_infra_error(self):
        from otk_1c.errors import InfraError
        from otk_1c.sources import managed

        workspace.new_run(self.cfg, self.repo)
        base = workspace.run_dir(self.cfg, self.repo).resolve()
        slot = base / "checkout-v1"
        existing = set(base.iterdir())
        error = OSError("no space left")

        def partial_write(path, *args, **kwargs):
            self.assertEqual(path.name, "owner")
            path.write_bytes(b"partial owner")
            raise error

        for name, operation in (
            ("create", patch.object(tempfile, "TemporaryDirectory", side_effect=error)),
            ("write", patch.object(Path, "write_text", partial_write)),
            ("publish", patch.object(Path, "rename", side_effect=error)),
        ):
            with self.subTest(operation=name):
                with operation, self.assertRaises(InfraError) as failure:
                    with managed.lease(self.repo, self.cfg):
                        self.fail("partially initialized slot admitted")
                self.assertIn(str(slot), str(failure.exception))
                self.assertIn(str(error), str(failure.exception))
                self.assertIs(failure.exception.__cause__, error)
                self.assertEqual(set(base.iterdir()), existing)

        with managed.lease(self.repo, self.cfg) as recovered:
            self.assertEqual(recovered, slot)

    def test_managed_rechecks_owner_after_concurrent_initialization(self):
        from otk_1c.errors import InfraError
        from otk_1c.sources import managed

        workspace.new_run(self.cfg, self.repo)
        base = workspace.run_dir(self.cfg, self.repo).resolve()
        slot = base / "checkout-v1"
        existing = set(base.iterdir())
        owner = slot / "owner"

        def competing_rename(path, target):
            self.assertEqual(target, slot)
            self.assertTrue((path / "owner").is_file())
            slot.mkdir()
            owner.write_text("other repo", encoding="utf-8")
            raise FileExistsError("slot created by another process")

        with patch.object(Path, "rename", competing_rename), self.assertRaises(InfraError) as failure:
            with managed.lease(self.repo, self.cfg):
                self.fail("slot with a foreign owner admitted")
        self.assertEqual(failure.exception.code, "config-invalid")
        self.assertEqual(owner.read_text(encoding="utf-8"), "other repo")
        self.assertEqual(set(base.iterdir()), existing | {slot})
        self.assertFalse((slot / "lease").exists())

    def test_managed_repeat_interrupt_recovery_and_contention(self):
        from otk_1c.errors import InfraError
        opts = pipeline.GateOptions(base="HEAD", staged=True, managed_checkout=True)
        original = workspace._extract_blobs
        def interrupted(*args):
            original(*args)
            raise KeyboardInterrupt()
        with patch.object(workspace, "_extract_blobs", side_effect=interrupted), self.assertRaises(KeyboardInterrupt):
            self.gate(opts)
        slot = workspace.run_dir(self.cfg, self.repo) / "checkout-v1"
        self.assertFalse((slot / "ready").exists())
        path, result = self.gate(opts)
        self.assertTrue(path.samefile(slot / "tree"))
        self.assertFalse(result["infra"])
        def contender():
            outer = self.run_dir
            try:
                refs = gitdiff.git(self.repo, "for-each-ref", "--format=%(refname)", "refs/otk/active").splitlines()
                self.assertTrue(refs)
                self.assertTrue(all(ref.startswith("refs/otk/active/history/") for ref in refs))
                with self.assertRaises(InfraError):
                    self.gate(opts)
                workspace.cleanup_trees(self.run_dir)
                self.assertTrue(path.is_dir())
            finally:
                self.run_dir = outer
        with patch.object(workspace, "_extract_blobs", side_effect=AssertionError("duplicate extraction")):
            self.assertEqual(self.gate(opts, contender)[0], path)
        self.assertFalse(gitdiff.git(self.repo, "for-each-ref", "refs/otk/active").strip())
        original_read = Path.read_bytes
        def unreadable_ready(file):
            if file == slot / "ready":
                raise PermissionError("ready temporarily unreadable")
            return original_read(file)
        with patch.object(Path, "read_bytes", unreadable_ready):
            self.assertFalse(self.gate(opts)[1]["infra"])
        ready = slot / "ready"
        ready.unlink()
        ready.mkdir()
        try:
            with self.assertRaisesRegex(InfraError, "Не удалось восстановить служебный каталог") as failure:
                self.gate(opts)
            self.assertEqual(failure.exception.code, "input-changed")
        finally:
            ready.rmdir()
        write(path / "src/cf", self.module, "corrupted")
        self.assertFalse(self.gate(opts)[1]["infra"])

    def test_history_survives_gc_and_prune_during_active_gate(self):
        self._history_replay(7)

    def test_history_replay_without_retention_survives_cleanup(self):
        self._history_replay(None)

    def test_history_prune_reports_lock_enumeration_failure_without_traceback(self):
        from contextlib import redirect_stderr
        from io import StringIO

        from otk_1c import cli
        from otk_1c.gate import history

        locks = history._lock_dir(self.repo)
        self.assertEqual(history.prune(self.repo, 1), 0)
        locks.mkdir()
        error = PermissionError("lock directory cannot be listed")

        def cannot_iterate(path):
            self.assertEqual(path, locks)
            yield from ()
            raise error

        stderr = StringIO()
        with patch.object(Path, "iterdir", cannot_iterate), redirect_stderr(stderr):
            self.assertEqual(cli.main(["history-prune", "--repo", str(self.repo), "--days", "1"]), 2)
        self.assertIn(str(locks), stderr.getvalue())
        self.assertIn(str(error), stderr.getvalue())
        self.assertNotIn("Traceback", stderr.getvalue())

    def _history_replay(self, retention):
        import subprocess
        import sys
        import time

        from otk_1c.gate import history
        opts = pipeline.GateOptions(base="HEAD", staged=True, history_days=7)
        _, first = self.gate(opts)
        ref = (self.run_dir / "history-ref").read_text().strip()
        (self.run_dir / "summary.json").unlink()
        summary = json.loads(gitdiff.git(self.repo, "show", f"{ref}:summary.json"))
        self.assertEqual(summary["code"], first["code"])
        metadata = json.loads(gitdiff.git(self.repo, "show", f"{ref}:metadata.json"))
        self.assertIn("otk", metadata["versions"])
        self.assertEqual(metadata["profile"]["checks"]["analyzers"], "off")
        old = history.PREFIX + str(time.time_ns() - 2 * 86400 * 10**9) + "-" + "a" * 32
        run(self.repo, "update-ref", old, ref)
        run(self.repo, "update-ref", "-d", ref)
        run(self.repo, "gc", "--prune=now")
        data = gitdiff.git(self.repo, "show", f"{old}^1:src/cf/{self.module}").lstrip("\ufeff")
        self.assertEqual(data.splitlines(), HEAD_MODULE.splitlines())
        self.assertEqual(gitdiff.rev(self.repo, old + "^2"), metadata["base"])

        def cleanup():
            # Simulate an expired completed record while another gate reads the same Git objects.
            cmd = [sys.executable, "-m", "otk_1c", "history-prune", "--repo", str(self.repo), "--days", "1"]
            self.assertEqual(subprocess.check_output(cmd).strip(), b"1")
            pins = gitdiff.git(self.repo, "for-each-ref", "--format=%(objectname)", "refs/otk/active/history")
            self.assertEqual(set(pins.splitlines()), {metadata["base"], metadata["snapshot"]})
            run(self.repo, "gc", "--prune=now")
            self.assertFalse(gitdiff.git(self.repo, "for-each-ref", history.PREFIX).strip())

        self.cfg["checks"]["smoke"] = "off"
        replay = pipeline.GateOptions(base=old + "^2", head=old + "^1", history_days=retention)
        _, second = self.gate(replay, cleanup)
        self.assertEqual(second["code"], first["code"])
        self.assertFalse(gitdiff.git(self.repo, "for-each-ref", "refs/otk/active/history").strip())
        if retention is None:
            self.assertFalse((self.run_dir / "history-ref").exists())
            return
        new = (self.run_dir / "history-ref").read_text().strip()
        self.assertTrue(gitdiff.git(self.repo, "show", new + ":summary.md").strip())
        updated = json.loads(gitdiff.git(self.repo, "show", new + ":metadata.json"))
        self.assertNotEqual(metadata["profile"]["checks"]["smoke"], updated["profile"]["checks"]["smoke"])

    def test_history_is_opt_in_and_records_a_failed_gate(self):
        from otk_1c.gate import history
        self.gate(pipeline.GateOptions(base="HEAD", staged=True))
        self.assertFalse(gitdiff.git(self.repo, "for-each-ref", history.PREFIX).strip())
        self.cfg["history"] = {"days": 3}
        _, failed = self.gate(pipeline.GateOptions(base="HEAD", staged=True),
                              lambda: run(self.repo, "commit", "-qm", "moved parent"))
        ref = (self.run_dir / "history-ref").read_text().strip()
        saved = json.loads(gitdiff.git(self.repo, "show", ref + ":summary.json"))
        self.assertEqual((failed["code"], saved["code"]), (2, 2))
        run(self.repo, "update-ref", "refs/otk/active/history/0/base", "HEAD")
        self.assertEqual(history.prune(self.repo, 3), 0)
        self.assertFalse(gitdiff.git(self.repo, "for-each-ref", "refs/otk/active/history").strip())
