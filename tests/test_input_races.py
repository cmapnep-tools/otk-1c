"""Сохранение модуля EDT во время расчёта плана или исполнения запроса."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from otk_1c import checks, config
from otk_1c.errors import InfraError
from otk_1c.gate import collect, pipeline, report, runner
from otk_1c.probes.executors import yaxunit
from otk_1c.probes.executors.base import query_result, result
from otk_1c.sources import dirdiff
from test_edt_index import edt_files, write
from test_runner_db_config import MODULE, Platform

GOOD = 'Процедура Тест()\n    З = Новый Запрос("ВЫБРАТЬ 1 КАК Число");\n    З.Выполнить();\nКонецПроцедуры\n'
BAD = GOOD.replace("1 КАК Число", "Ссылка ИЗ Справочник.НетТакогоСправочника")
REL = "CommonModules/М/Module.bsl"


class Race(unittest.TestCase):
    def exercise(self, at):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            old, new = root / "old", root / "new"
            for folder, text in [(old, "// before"), (new, BAD if at == "control" else GOOD)]:
                files = {k: v for k, v in edt_files().items() if k.startswith(("Configuration/", "CommonModules/М/"))}
                files[REL] = text
                write(folder, files)
            cfg = config._merge(
                config.DEFAULTS,
                dict(
                    environment=dict(
                        connection="/Ftest",
                        preinstalledTools=True,
                        executors={"server": "yaxunit"},
                        contexts=["Server", "ThinClient"],
                    ),
                    checks={k: ("on" if k == "queries" else "off") for k in checks.BY_NAME},
                ),
            )
            db = Platform(files={MODULE: BAD if at in ("collect", "control") else GOOD})
            seen = []

            def save():
                (new / REL).write_text(BAD, encoding="utf-8-sig")

            real_collect = collect._collect

            def during_collect(*args, **kw):
                plan = real_collect(*args, **kw)
                if at == "collect":
                    save()
                return plan

            def execute(platform, items, *args, **kw):
                if at == "execution":
                    save()
                q = items[0][0]["query"]
                seen.append(q["text"])
                msg = "Ошибка запроса" if "НетТакого" in q["text"] else ""
                return [
                    query_result("yaxunit", q, "Server", msg)
                    if msg
                    else result("yaxunit", "query", items[0][0], "Server", "ok")
                ], ""

            with (
                patch.object(collect, "_collect", during_collect),
                patch.object(runner, "Platform", return_value=db),
                patch.object(yaxunit, "application_changed", return_value=False),
                patch.object(yaxunit, "run", execute),
            ):
                if at == "collect":
                    with self.assertRaises(InfraError) as error:
                        pipeline.gate_run(root, cfg, root / "run", pipeline.GateOptions(head_dir=new, base_dir=old))
                    self.assertEqual(error.exception.code, "input-changed")
                    self.assertEqual(seen, [])
                    return
                res = pipeline.gate_run(
                    root, cfg, root / "run", pipeline.GateOptions(head_dir=new, base_dir=old), log=lambda *x: None
                )
            if at == "execution":
                self.assertEqual(res["code"], 2)
                self.assertIn("input-changed", {i["reasonCode"] for i in res["infra"]})
                self.assertEqual(report.from_files(root / "run", tree=new)["code"], 2)
            else:
                self.assertEqual(res["code"], 1)
            self.assertIn("НетТакого", (new / REL).read_text("utf-8-sig"))

    def test_change_after_line_diff(self):
        with tempfile.TemporaryDirectory() as tmp:
            old, new = Path(tmp) / "old", Path(tmp) / "new"
            for folder, text in ((old, "// old"), (new, GOOD)):
                write(folder, {"Configuration/Configuration.mdo": "<Configuration/>", REL: text})
            original = dirdiff.fill_lines

            def mutate(*args):
                original(*args)
                (new / REL).write_text(BAD, encoding="utf-8")

            with patch.object(dirdiff, "fill_lines", mutate), self.assertRaises(InfraError) as error:
                collect.collect_dirs(old, new, ["Server"])
            self.assertEqual(error.exception.code, "input-changed")

    def test_control(self):
        self.exercise("control")

    def test_collect(self):
        self.exercise("collect")

    def test_execution(self):
        self.exercise("execution")


if __name__ == "__main__":
    unittest.main()
