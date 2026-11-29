"""Read the same configuration from immutable Git and from the extracted revision."""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from otk_1c.sources import index, layout
from otk_1c.sources.git_source import GitSource
from test_collect import FLAGS, write
from test_index_cache import CONFIG


@unittest.skipUnless(os.environ.get("OTK_TEST_GIT") == "1", "requires Git")
class TestGitIndex(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.dict(os.environ))
        for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
                     "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_COMMON_DIR", "GIT_PREFIX",
                     "GIT_NAMESPACE", "GIT_QUARANTINE_PATH"):
            os.environ.pop(name, None)

    def test_cache_uses_subtree_and_invalidates_metadata(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            repo = root / "repo"
            src = repo / "src"
            write(src, "Configuration.xml", CONFIG)
            write(src, "CommonModules/М.xml", FLAGS)
            write(src, "CommonModules/М/Ext/Module.bsl", "Процедура А() Экспорт\nКонецПроцедуры")
            run = root / "run"
            run.mkdir()

            def git(*args):
                return subprocess.check_output(["git", "-C", str(repo), "-c", "user.name=t",
                                                "-c", "user.email=t@example.invalid", *args], text=True).strip()

            def revision():
                git("add", ".")
                git("commit", "-qm", "revision")
                source = GitSource.open(repo, git("rev-parse", "HEAD"), "src", run)
                self.addCleanup(source.close)
                return source

            git("init", "-q")
            first = revision()
            cache = root / "cache"
            expected = index.build(src)
            self.assertEqual(index.cached_git(first, layout.DESIGNER, cache), expected)
            first.close()
            write(repo, "notes", "outside configuration")
            second = revision()
            self.assertEqual(first.oid, second.oid)
            with mock.patch.object(index, "build", side_effect=AssertionError("unexpected rebuild")):
                self.assertEqual(index.cached_git(second, layout.DESIGNER, cache), expected)
            write(src, "Configuration.xml", "<Configuration/>")
            third = revision()
            self.assertNotEqual(first.oid, third.oid)
            self.assertEqual(index.cached_git(third, layout.DESIGNER, cache), index.build(src))
            third.close()
            self.assertFalse((run / "trees").exists())
