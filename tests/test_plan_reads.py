"""detect_plan_extension читает блоб коммита один раз: тот же адрес — тот же текст.

Повторное чтение допустимо только для неизменяемого Git-объекта: repo, ref коммита и путь внутри вызова
не меняются, а gitdiff.show зовёт git с --no-replace-objects. Рабочее дерево и другие ревизии не кешируются.
"""
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from otk_1c.gate import pipeline


def config_xml(name):
    return ('<?xml version="1.0" encoding="UTF-8"?><MetaDataObject><Configuration><Properties>'
            f"<Name>{name}</Name><ConfigurationExtensionPurpose>Customization</ConfigurationExtensionPurpose>"
            "<ScriptVariant>Russian</ScriptVariant></Properties></Configuration></MetaDataObject>")


def git(repo, *args):
    done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True)
    if done.returncode:
        raise AssertionError(done.stderr.decode("utf-8", "replace"))


def write(repo, rel, text):
    path = Path(repo) / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\xef\xbb\xbf" + text.replace("\n", "\r\n").encode("utf-8"))


class ReadCounter:
    """Подмена revision.read_head: считает чтения и отдаёт текст по пути."""

    def __init__(self, texts):
        self.texts = texts
        self.calls = []

    def __call__(self, repo, plan):
        def read(rel):
            self.calls.append(rel)
            return self.texts.get(rel)
        return read


class DetectPlanExtensionReads(unittest.TestCase):
    def detect(self, plan, texts, project=None):
        counter = ReadCounter(texts)
        cfg = {"project": {} if project is None else project}
        with mock.patch.object(pipeline.revision, "read_head", counter):
            pipeline.detect_plan_extension(Path("."), cfg, plan)
        return counter.calls, cfg

    def test_same_blob_is_read_once(self):
        """detect_read и properties спрашивают один и тот же Configuration.xml одного коммита."""
        calls, cfg = self.detect({"source": "src/cf", "headSha": "a" * 40},
                                 {"Configuration.xml": config_xml("Расширение")})
        self.assertEqual(calls, ["Configuration.xml"])
        self.assertEqual(cfg["project"]["extension"], "Расширение")
        self.assertTrue(cfg["project"]["extensionDetected"])

    def test_worktree_is_not_cached(self):
        """Без headSha чтение идёт из рабочего дерева: файл может измениться, повторный read обязателен."""
        calls, cfg = self.detect({"source": "src/cf"},
                                 {"Configuration.xml": config_xml("Расширение")})
        self.assertEqual(calls, ["Configuration.xml", "Configuration.xml"])
        self.assertEqual(cfg["project"]["extension"], "Расширение")

    def test_movable_ref_is_not_cached(self):
        """HEAD и короткий sha — подвижный адрес: файл может смениться, читаем дважды."""
        for ref in ("HEAD", "a1b2c3d"):
            with self.subTest(ref=ref):
                calls, cfg = self.detect({"source": "src/cf", "headSha": ref},
                                         {"Configuration.xml": config_xml("Расширение")})
                self.assertEqual(calls, ["Configuration.xml", "Configuration.xml"])
                self.assertEqual(cfg["project"]["extension"], "Расширение")

    def test_head_dir_with_full_sha_is_not_cached(self):
        """Каталог вместо коммита (headDir) читается с диска, даже если в плане остался полный sha."""
        plan = {"source": "src/cf", "headSha": "a" * 40, "headDir": "D:/dump"}
        calls, _cfg = self.detect(plan, {"Configuration.xml": config_xml("Расширение")})
        self.assertEqual(calls, ["Configuration.xml", "Configuration.xml"])

    def test_upper_case_full_sha_is_read_once(self):
        """Полный SHA в верхнем регистре — тот же неизменяемый адрес: одно чтение."""
        calls, _cfg = self.detect({"source": "src/cf", "headSha": "A" * 40},
                                  {"Configuration.xml": config_xml("Расширение")})
        self.assertEqual(calls, ["Configuration.xml"])

    def test_distinct_paths_are_read_separately(self):
        """Кеш не склеивает разные пути: формат ищется по Configuration.xml, затем по Configuration.mdo."""
        calls, cfg = self.detect({"source": "src/cf", "headSha": "a" * 40},
                                 {"Configuration/Configuration.mdo": "<Project/>"})
        self.assertEqual(calls, ["Configuration.xml", "Configuration/Configuration.mdo"])
        self.assertNotIn("extension", cfg["project"])

    def test_cache_does_not_outlive_the_call(self):
        """Другой план (другой коммит) читается заново: кеш живёт только внутри вызова."""
        plan_a = {"source": "src/cf", "headSha": "a" * 40}
        plan_b = {"source": "src/cf", "headSha": "b" * 40}
        counter = ReadCounter({"Configuration.xml": config_xml("Расширение")})
        first, second = {"project": {}}, {"project": {}}      # у каждого плана свой project: иначе ранний выход
        with mock.patch.object(pipeline.revision, "read_head", counter):
            pipeline.detect_plan_extension(Path("."), first, plan_a)
            pipeline.detect_plan_extension(Path("."), second, plan_b)
        self.assertEqual(counter.calls, ["Configuration.xml", "Configuration.xml"])
        self.assertEqual(first["project"]["extension"], "Расширение")
        self.assertEqual(second["project"]["extension"], "Расширение")

    def test_explicit_extension_skips_reads(self):
        calls, cfg = self.detect({"source": "src/cf", "headSha": "a" * 40},
                                 {"Configuration.xml": config_xml("Расширение")},
                                 {"extension": "Заданное"})
        self.assertEqual(calls, [])
        self.assertEqual(cfg["project"], {"extension": "Заданное"})


class DetectPlanExtensionGit(unittest.TestCase):
    """Разные деревья дают разные свойства: текст берётся из коммита плана, а не из прошлого чтения."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name) / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "master")
        git(self.repo, "config", "user.email", "t@t")
        git(self.repo, "config", "user.name", "t")
        write(self.repo, "src/cf/Configuration.xml", config_xml("РасширениеА"))
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "a")
        self.sha_a = self.head()
        write(self.repo, "src/cf/Configuration.xml", config_xml("РасширениеБ"))
        git(self.repo, "commit", "-qam", "b")
        self.sha_b = self.head()

    def head(self):
        return subprocess.run(["git", "-C", str(self.repo), "rev-parse", "HEAD"], capture_output=True,
                              check=True, text=True).stdout.strip()

    def test_reads_belong_to_the_plan_commit(self):
        first, second = {"project": {}}, {"project": {}}
        pipeline.detect_plan_extension(self.repo, first, {"source": "src/cf", "headSha": self.sha_a})
        pipeline.detect_plan_extension(self.repo, second, {"source": "src/cf", "headSha": self.sha_b})
        self.assertEqual(first["project"]["extension"], "РасширениеА")
        self.assertEqual(second["project"]["extension"], "РасширениеБ")

    def test_missing_config_is_not_invented_by_cache(self):
        empty = subprocess.run(["git", "-C", str(self.repo), "commit-tree", "4b825dc642cb6eb9a060e54bf8d69288fbee4904",
                                "-m", "empty"], capture_output=True, check=True, text=True).stdout.strip()
        cfg = {"project": {}}
        pipeline.detect_plan_extension(self.repo, cfg, {"source": "src/cf", "headSha": empty})
        self.assertEqual(cfg["project"], {})
