"""Output arguments are references, not implicit declarations."""
import unittest

from otk_1c.gate import static

PATH = "CommonModules/Example/Ext/Module.bsl"
BODY = """Функция Ф(Данные) Экспорт
    Если Данные.Свойство("Флаг", Флаг) И Флаг Тогда
        Возврат Истина;
    КонецЕсли;
    Возврат Ложь;
КонецФункции
"""


def check(text, *, names=("Ф",), shared=(), parent=None, kind="CommonModule", path=PATH):
    entry = dict(path=path, kind=kind, owner="CommonModule.Example", changedMethods=[dict(name=n) for n in names])
    plan = dict(modules=[entry], removedModules=[], scriptVariant="Russian", metadata=[])
    ix = dict(commonModules={}, globalExports=[], objects={}, globalVars=list(shared), handlers=[])
    findings = static.run(None, plan, ix, lambda _: text, read_parent=parent)
    return [(f["line"], f["severity"]) for f in findings if f["check"] == "undeclared-output-arg"]


class OutputArgumentTest(unittest.TestCase):
    def test_missing(self):
        self.assertEqual(check(BODY), [(2, "error")])

    def test_comparison_does_not_declare_output(self):
        self.assertEqual(check(BODY.replace(" И Флаг Тогда", " И Флаг = Истина Тогда")), [(2, "error")])
        self.assertFalse(check(BODY.replace("    Если", "Если Истина Тогда Флаг = 1; КонецЕсли;\n    Если")))

    def test_current_scope(self):
        for prefix in ("Перем Один, фЛаг;", "Флаг = Ложь;", "Для Каждого Флаг Из Данные Цикл\nКонецЦикла;"):
            self.assertFalse(check(BODY.replace("    Если", prefix + "\n    Если")))
        self.assertFalse(check(BODY.replace("Ф(Данные)", "Ф(Данные, Знач Флаг = Ложь)")))
        self.assertFalse(check("Перем Флаг Экспорт;\n" + BODY))
        self.assertFalse(check(BODY, shared=["флаг"]))
        self.assertFalse(check(BODY.replace(", Флаг)", ", КодировкаТекста)")))

    def test_unrelated_scope_and_changed_methods(self):
        text = "Процедура Другая(Флаг)\nПерем Пример;\nФлаг = Истина;\nКонецПроцедуры\n" + BODY
        self.assertEqual(check(text), [(6, "error")])
        self.assertFalse(check(text, names=["Другая"]))

    def test_multiline_english_nested(self):
        text = 'Procedure Run(X)\nX.Property(Func("a,b", Arr[1]), // ignore\n Missing);\nEndProcedure'
        self.assertEqual(check(text, names=["Run"]), [(3, "error")])
        self.assertFalse(check(text.replace("X.Property", "Var missing;\nX.Property"), names=["Run"]))

    def test_no_bare_argument(self):
        for expr in ['"a"', 'Данные.Поле', 'Массив[1]', 'Ложь', 'Неопределено', 'Флаг + 1', '']:
            self.assertFalse(check(BODY.replace(', Флаг)', ', ' + expr + ')')))
        self.assertFalse(check(BODY.replace(', Флаг)', ')')))
        self.assertFalse(check(BODY.replace('Если Данные.', '// Если Данные.')))
        self.assertFalse(check('Процедура Ф()\nТекст = "Данные.Свойство(Х, Флаг)";\nКонецПроцедуры'))

    def test_implicit_context(self):
        self.assertFalse(check(BODY, parent=lambda _: None))
        self.assertFalse(check(BODY, kind="ManagerModule"))

    def test_manager_output(self):
        for path in ("Documents/D/Ext/ManagerModule.bsl", "InformationRegisters/R/Ext/ManagerModule.bsl"):
            def inspect(text, path=path):
                return check(text, kind="ManagerModule", path=path)
            self.assertEqual(inspect(BODY), [(2, "error")])
            self.assertFalse(inspect(BODY.replace("    Если", "    Перем Флаг;\n    Если")))
            self.assertFalse(inspect(BODY.replace(", Флаг)", ", ЭтотМенеджер)")))
