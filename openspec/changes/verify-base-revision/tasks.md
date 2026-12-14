## 1. Сверка редакции

- [x] 1.1 Добавить `probes/revision.py`: изменённый набор из плана/gitdiff, частичная выгрузка из базы и
  сравнение по слоям с деталями; служебные файлы выгрузки не блокируют, чтение выгрузки — с обработкой ошибок.
- [x] 1.2 В `gate/runner.py` объединить `КонфигурацияИзменена()` (после выгрузки) и результат сверки;
  блокировать только намеченные `RUNTIME`-проверки с фактическими целями (без целей сверку не запускать);
  сверять `tree_root / plan.source`, а не `parent`/`config_root`; `--vendor` не сверять.
- [x] 1.3 Добавить `reasonCode` `revision-missing`, `base-not-applied`, `base-check-failed` в причины, схему и
  документацию; блок по состоянию базы — отдельный исход (не `infra`) с приоритетом после ошибки статики и
  кодом 2 при чистой статике, в обоих режимах auto и on.

## 2. Проверка

- [x] 2.1 Матрица исходов `probes/revision` с подделкой выгрузки: present/mismatch/unknown, BOM/CRLF, EDT-форма,
  удаление, сбой и пустая выгрузка, ошибка чтения выгрузки, служебные файлы, полный прогон новых файлов.
- [x] 2.2 Матрица `applied × matches`, порядок выгрузки до COM, `--vendor`, тест уровня `report` (код 2 при
  блоке и код 0 при present + applied) и проверка, что рабочая база за прогон только выгружается.
- [x] 2.4 Границы через `pipeline.gate_run`: `parent` не подменяет источник сверки (расхождение и совпадение),
  пустые `queries`/`smoke`/`scenarios` без выгрузки и блокировок, приоритет ошибки статики в auto и on, сбой
  частичной выгрузки и `restore-failed` дают код 2 даже при ошибках статики.
- [x] 2.3 Документация и OpenSpec; unittest, ruff, mypy, openspec validate.
- [x] 2.5 Границы зависимостей и `parent`: тесты `gate_run`/`_run` для `smoke`/`queries` без YAxUnit и
  `ExternalConnection`, `--vendor --connection`, формата `parent` новее платформы и `metadata-ref` по объекту
  только из `parent` у основной конфигурации; существующие тесты расширения с `parent` зелёные.
- [x] 2.6 Документация: исключение про COM для `КонфигурацияИзменена()`, `not-checked` при блоке базы в `on`
  (ориентир CI — код выхода), сверка только выполнимых проверок.
- [x] 2.7 Выполнимость `probes-server` по возможностям исполнителей (COM-only модули не исполняет YAxUnit),
  тест COM-only цели без COM / при `server = "yaxunit"`; режимы `gate --designer` основной конфигурации не
  зависят от `parent`; документация EN/RU и CHANGELOG.

## 3. Ревью 362fa58: COM-сеанс и пустой список проб YAxUnit

- [x] 3.1 `runtime_targets`: COM-сеанс (`Connect`) при любом непустом `server` `Com.select` и для `queries` через
  COM требует сверки; YAxUnit `probes-server` — только по фактическому элементу `build_items`
  (`missing-method`/`create-object`), `needsPlainServerProbe` сам пробу не гарантирует; `session-start` даёт
  `probes-client`; учтены `ib`, `ExternalConnection`, `executors.server`, `--vendor --connection`.
- [x] 3.2 Тесты через `_run`/`gate_run` с реальными `select` и подменой только запуска платформы: порядок
  `/DumpConfigToFiles` раньше COM-сеанса, отсутствие выгрузки/блока при пустом списке проб YAxUnit, цель
  `probes-client` для `session-start`, COM-only и `queries` через COM, `--vendor --connection`.
- [x] 3.3 Документация, CHANGELOG и OpenSpec: фактическая модель исполнения.

## 4. Ревью 6fce76b: без Connect после отрицательной сверки

- [x] 4.1 `_apply_db_config`: при `mismatch`/`unknown` не вызывать `db_config_changed` (Connect) — сразу блок
  `revision-missing`; для `present` и `--vendor --connection` поведение прежнее.
- [x] 4.2 Тесты: отсутствие `com.run` и `db_config_changed` при расхождении/неподтверждённой редакции;
  документация различает `com.available` и `Connect`.

## 5. Ревью PR #82: свежесть входов, зарезервированные имена, dbAdmission в публичной сводке

- [x] 5.1 `sources/changes.py`: сверка текущего диффа с планом для `collect --worktree` (git) и `collect_dirs`
  (`headDir`/`baseDir`) до открытия базы; расхождение или недоступность входов — `input-changed` с рекомендацией
  `otk collect`; `gate --worktree` опирается на снимок `headSha`.
- [x] 5.2 Зарезервированные имена расширений ОТК (`otk`, `YAXUNIT`, `otk_check`, `otkc_control`, `otk_avail`,
  без учёта регистра): проверка в `runner`, `scenarios`, `userbase.load_project_extension`, `designer_step`,
  `build` до любой загрузки и до guard/платформы; тесты сценария, расширения проекта и регистра.
- [x] 5.3 `dbAdmission` в публичной сводке (`public.py`): allowlist полей схемы; тест `report --json` и
  записанного `summary.json`.
- [x] 5.4 `doctor`: строка `yaxunit-admission` при `executors.server = "yaxunit"` (наличие YAxUnit и допуск через
  него различаются); `base_notes` не утверждает про «было» в рабочей базе; документация, OpenSpec, CHANGELOG.

## 6. Ревью fbd0015: отпечаток содержимого входов, валидный dbAdmission, некритичные замечания

- [x] 6.1 `sources/changes.py`, `gate/collect.py`, `model.py`, `plan.schema.json`: отпечаток содержимого входов
  `inputDigest` (SHA-256 по статусам, путям и содержимому изменённых файлов; для git — рабочее дерево, для
  каталогов — «было» и «стало»); повторная правка уже изменённого файла отклоняется с `input-changed`; удаление,
  добавление и переименование проверяются по списку путей и отпечатку; старый план без `inputDigest` не
  пропускается молча; снимок `headSha` и выгрузки `--vendor` не пересчитываются.
- [x] 6.2 Явная проверка наличия и читаемости `headDir`/`baseDir` (даже при пустом исходном диффе) в сверке входов.
- [x] 6.3 `public.py`, `gate/report.py`: `dbAdmission` публикуется только объектом целиком по схеме (все
  обязательные поля и допустимые значения), иначе опускается целиком; строка/non-dict или неполный объект в
  `run.json` не роняет `report --json`, явные блоки `notChecked` и код 2 сохраняются; сквозной тест схем и
  повреждённых входов.
- [x] 6.4 Некритичные замечания: `--vendor` проверяет имя `project.extension` до `vendor.prepare`; `doctor` в
  рабочей базе без `loadProject` учитывает `yaxunit-admission` в доступности зависящих от YAxUnit проверок;
  `base_notes` при `loadProject = true` и `--base-dir` поясняет допущение частичной загрузки.
- [x] 6.5 Тесты (повторная правка git/каталоги, удаление/добавление/переименование, старый план, исчезнувшие
  каталоги, `report --json`, `doctor`, `--vendor`, `base_notes`), документация RU/EN, OpenSpec, CHANGELOG; ruff,
  mypy, openspec validate, полный unittest.
