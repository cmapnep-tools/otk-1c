import unittest

from otk_1c.gate.report import query_downgrades
from otk_1c.probes.executors.base import query_result
from otk_1c.sources import bsl, queries, query_batches

MODULE = '''Процедура Подготовить(Запрос)
    Запрос.Текст = "";
    Имена = СписокШагов();
    Для Каждого Имя Из Имена Цикл
        Шаг(Запрос, Имя);
    КонецЦикла;
КонецПроцедуры

Функция СписокШагов()
    Возврат СтрРазделить("Создать
    |Прочитать", Символы.ПС);
КонецФункции

Процедура Шаг(Запрос, Имя)
    Результат = Вычислить(СтрШаблон("%1(Запрос)", Имя));
    Запрос.Выполнить();
    Запрос.Текст = "";
КонецПроцедуры

Функция Прочитать(Запрос)
    Запрос.Текст = Запрос.Текст + "ВЫБРАТЬ
    |Т.Код КАК Код ИЗ Т КАК Т";
    Возврат Истина;
КонецФункции

Функция Создать(Запрос)
    Запрос.Текст = Запрос.Текст + "ВЫБРАТЬ 1 КАК Код ПОМЕСТИТЬ Т";
    Возврат Истина;
КонецФункции
'''


def resolve(source):
    module = bsl.parse(source)
    target = next(i for i, line in enumerate(source.splitlines(), 1) if 'Т.Код КАК' in line) - 1
    found = queries.extract(module, {target})
    query_batches.resolve(module, found)
    return found[0]


class QueryBatchTest(unittest.TestCase):
    def test_prefix_order_and_positions(self):
        q = resolve(MODULE)
        self.assertTrue(q["complete"])
        self.assertEqual(q["text"], "ВЫБРАТЬ 1 КАК Код ПОМЕСТИТЬ Т\n;\nВЫБРАТЬ\nТ.Код КАК Код ИЗ Т КАК Т")
        q.update(id="q1", module="Example")
        self.assertEqual(query_downgrades({"queries": [q]}), {})
        for position, expected in ((1, 27), (4, 22)):
            result = query_result("com", q, "Server", f"{{({position}, 1)}}: Синтаксическая ошибка")
            self.assertEqual(result["line"], expected)
            self.assertEqual(result["outcome"], "compile-error")

    def test_unsupported_chain_keeps_gap(self):
        for old, new in [
            ('Запрос.Текст = "";', 'Запрос.Текст = Текст;'),
            ('Запрос.Выполнить();', ''),
            ('Запрос.Выполнить();', 'Запрос.Выполнить(); Запрос = Новый Запрос;'),
            ('%1(Запрос)', '%1(Другой)'),
            ('СтрРазделить', 'ДругаяФункция'),
            ('"Создать', '"Неизвестно'),
            ('"Создать', '"Прочитать'),
            ('ВЫБРАТЬ 1 КАК', 'ВЫБРАТЬ " + Выражение + " КАК'),
            ('Результат = Вычислить', 'Если Проверка Тогда Результат = Вычислить'),
            ('Функция Создать', '#Если Сервер Тогда\nФункция Создать'),
        ]:
            with self.subTest(new=new):
                q = resolve(MODULE.replace(old, new))
                self.assertFalse(q["complete"])
                self.assertNotIn("batchLines", q)

    def test_external_table_in_other_statement_does_not_mask_local_field_error(self):
        prefix = "ВЫБРАТЬ Код ПОМЕСТИТЬ Внешние ИЗ &Параметр;\n"
        for projection, outcome in (("1 КАК Код", "compile-error"), ("Данные.*", "skipped")):
            with self.subTest(projection=projection):
                text = prefix + f"ВЫБРАТЬ {projection} ПОМЕСТИТЬ Т ИЗ Внешние КАК Данные;\n"
                text += "ВЫБРАТЬ А.НетКолонки ИЗ Т КАК А"
                query = dict(id="q", module="m", text=text, line=42, batchLines=[[1, 9], [2, 20], [3, 42]])
                result = query_result("com", query, "Server", '{(3, 9)}: Поле не найдено "А.НетКолонки"')
                self.assertEqual(result["outcome"], outcome)
                self.assertEqual(result["line"], 42)

    def test_same_step_in_two_chains_is_ambiguous(self):
        loop = MODULE.split("Функция СписокШагов")[0]
        q = resolve(MODULE + loop.replace("Подготовить(", "ПодготовитьЕще("))
        self.assertFalse(q["complete"])

    def test_no_dropped_steps_and_no_execution_of_dynamic_code(self):
        q = resolve(MODULE.replace('ВЫБРАТЬ 1 КАК', 'ВЫБРАТЬ 123 КАК'))
        self.assertIn("ВЫБРАТЬ 123 КАК Код ПОМЕСТИТЬ Т", q["text"])
        self.assertNotIn("Вычислить", q["text"])
