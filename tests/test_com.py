"""COM: сбой подключения не из-за кода — обход через тонкий клиент; ошибка компиляции при подключении — находка."""
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

try:
    import pythoncom
    import win32com.client  # noqa: F401
except ImportError:          # pragma: no cover - не Windows
    pythoncom = None

from otk_1c.gate import output, reasons, report
from otk_1c.probes import com_extension
from otk_1c.probes.executors import com


class FakePlatform:
    user, password, ib = "Администратор", "", "D:/ib"

    def unlock(self):
        pass

    def com_connection(self):
        return 'File="D:/ib";'


def connector_failing(text):
    class Connector:
        def Connect(self, _):
            raise pythoncom.com_error(-2147352567, "Ошибка", (0, "V83.COMConnector.1", text, None, 0, -2147467259),
                                      None)
    return Connector()


class ComPrivacyTest(unittest.TestCase):
    """Run on non-Windows CI too, using the same exception shape as pywin32."""

    def setUp(self):
        class Failure(Exception):
            def __init__(self, text):
                self.excepinfo = (0, "connector", text, None, 0, -1)

        self.failure = Failure
        self.client = mock.Mock()
        self.enterContext(mock.patch.dict(sys.modules, {
            "pythoncom": SimpleNamespace(com_error=Failure),
            "win32com": SimpleNamespace(client=self.client),
            "win32com.client": self.client,
        }))
        self.secret = "TEST-REG-12345 File=C:/private Usr=OTKTESTUSER Pwd=OTKTESTPWD"

    def test_connection_categories_never_echo_provider_text(self):
        for text, cause in (("Не найдена лицензия", "лицензия 1С"), ("License not found", "лицензия 1С"),
                            ("Несоответствие версий", "версий"), ("Authentication failed", "аутентификации"),
                            ("Access denied", "отказано"), ("unexpected", "доступность")):
            with self.subTest(text=text):
                self.client.Dispatch.return_value.Connect.side_effect = self.failure(text + " " + self.secret)
                with self.assertRaises(com.Unavailable) as error:
                    com.run(FakePlatform(), {}, [], [])
                self.assertIn(cause, str(error.exception))
                self.assertNotIn("TEST-REG", str(error.exception))

    def test_dispatch_and_extension(self):
        self.client.Dispatch.side_effect = self.failure(self.secret)
        with mock.patch.object(com, "WINDOWS", True):
            ok, note = com.available()
        self.assertFalse(ok)
        self.assertNotIn("TEST-REG", note)
        with self.assertRaises(com.Unavailable):
            com.run(FakePlatform(), {}, [], [])
        self.client.Dispatch.side_effect = None
        self.client.Dispatch.return_value.Connect.side_effect = self.failure("No license " + self.secret)
        with mock.patch.object(sys, "platform", "win32"):
            code, _, note = com_extension.set_unsafe("connection", "ext", "connector")
        self.assertEqual(code, 1)
        self.assertIn("лицензия", note)
        self.assertNotIn("TEST-REG", note)

    def test_compile_failure_remains_a_finding(self):
        text = "{ОбщийМодуль.Глобальный.Модуль(12,5)}: Переменная не определена (Х) " + self.secret
        self.client.Dispatch.return_value.Connect.side_effect = self.failure(text)
        rows, note = com.run(FakePlatform(), {}, [], [])
        self.assertEqual(rows[0]["outcome"], "compile-error")
        self.assertEqual(rows[0]["owner"], "ОбщийМодуль.Глобальный.Модуль")
        self.assertEqual(rows[0]["line"], 12)
        self.assertNotIn("TEST-REG", str((rows, note)))

    def test_license_failure_during_probe_and_query(self):
        connection = self.client.Dispatch.return_value.Connect.return_value
        error = self.failure("Не найдена лицензия " + self.secret)
        connection.NewObject.side_effect = error
        connection.target.create.side_effect = error
        entry = {"path": "m", "probe": {"target": "target", "method": "create", "strategy": "create-object"}}
        query = {"module": "m", "line": 1, "id": "q", "text": "SELECT 1"}
        rows, _ = com.run(FakePlatform(), {}, [entry], [query])
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertNotEqual(row["outcome"], "ok")
            self.assertNotIn("TEST-REG", row["message"])
            self.assertEqual(reasons.classify(row["message"]), "no-license")

    def test_no_provider_text_in_reports(self):
        self.client.Dispatch.return_value.Connect.side_effect = self.failure("Не найдена лицензия " + self.secret)
        with self.assertRaises(com.Unavailable) as error:
            com.run(FakePlatform(), {}, [], [])
        note = str(error.exception)
        plan = {"source": "src/cf", "base": "a", "head": "b", "modules": [], "queries": [],
                "removedModules": [], "metadata": []}
        summary = report.build(plan, None, {"results": [], "notes": [note]}, {})
        with tempfile.TemporaryDirectory() as d:
            output.write(summary, Path(d), Path(d))
            for path in Path(d).iterdir():
                text = path.read_text(encoding="utf-8")
                for marker in ("TEST-REG", "C:/private", "OTKTESTUSER", "OTKTESTPWD"):
                    self.assertNotIn(marker, text, path.name)
            self.assertIn("лицензия", (Path(d) / "summary.json").read_text(encoding="utf-8"))

    def test_fallback_does_not_claim_external_connection(self):
        self.client.Dispatch.return_value.Connect.side_effect = self.failure("Не найдена лицензия " + self.secret)
        server = {"path": "m", "contexts": ["Server", "ExternalConnection"]}
        external = {"path": "e", "contexts": ["ExternalConnection"]}
        items = dict(note="", modules=[server, external], session=[], queries=[], progid="V83.COMConnector",
                     ecOff=False, server=True)
        for fallback in (True, False):
            ctx = SimpleNamespace(platform=FakePlatform(), plan={}, have={"com": True, "yaxunit": fallback},
                                  gate=mock.Mock(), hand=mock.Mock())
            rows, note = com.Com().run(ctx, items)
            self.assertFalse(ctx.have["com"])
            self.assertNotIn("TEST-REG", str((rows, note, ctx.gate.mock_calls)))
            if fallback:
                ctx.hand.assert_any_call("yaxunit", "server", [server])
                self.assertIn("лицензия", note)
                self.assertIn("YAxUnit", note)
                self.assertEqual([(r["module"], r["outcome"]) for r in rows], [("e", "skipped")])
            else:
                ctx.hand.assert_not_called()
                ctx.gate.lack.assert_called_once()
                self.assertIn("лицензия", ctx.gate.lack.call_args.args[1])


@unittest.skipUnless(pythoncom, "нужен pywin32")
class ComConnectTest(unittest.TestCase):
    def test_version_mismatch_is_unavailable(self):
        failing = connector_failing("Несоответствие версий клиента и сервера")
        with mock.patch("win32com.client.Dispatch", return_value=failing):
            with self.assertRaises(com.Unavailable) as c:
                com.run(FakePlatform(), {}, [], [], "V83.COMConnector")
        self.assertIn("Несоответствие версий", str(c.exception))

    def test_compile_error_on_connect_is_finding(self):
        text = "{ОбщийМодуль.Глобальный.Модуль(12,5)}: Переменная не определена (Х)"
        with mock.patch("win32com.client.Dispatch", return_value=connector_failing(text)):
            res, note = com.run(FakePlatform(), {}, [], [], "V83.COMConnector")
        self.assertEqual((res[0]["kind"], res[0]["outcome"], res[0]["line"]), ("session", "compile-error", 12))


if __name__ == "__main__":
    unittest.main()
