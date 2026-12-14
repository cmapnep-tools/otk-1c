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

## 7. Ревью e162196: входы плана вне диффа, нестроковый reasonCode, некритичные замечания

- [x] 7.1 `gate/collect.py`, `sources/changes.py`, `model.py`, `plan.schema.json`: `collect` и `collect_dirs`
  записывают прочитанные пути-входы (`inputPaths` — файл конфигурации, описания объектов/форм, включая файлы вне
  диффа) и включают их содержимое в `inputDigest`; для каталогов хешируются обе стороны («было»/«стало»), для git
  рабочего дерева — файлы на диске (включая неотслеживаемые), `baseSha` фиксирует «было». Изменение метаданных,
  одинаково сделанное в обоих каталогах, и появление описания вне git diff отклоняют старый план с
  `input-changed` до открытия базы.
- [x] 7.2 `sources/changes.py`: безопасное хеширование файлов — обычные файлы; symlink на обычный файл читается
  по цели; каталог, FIFO, устройство, сокет и symlink на не-обычный файл дают маркер типа без открытия; старый
  план без `inputPaths` отклоняется как план без отпечатка входов.
- [x] 7.3 `gate/report.py`: перед проверкой `reasonCode` в `BLOCKING_VERDICTS` — `isinstance(..., str)`; `reasonCode`
  списком/объектом в `run.json` не роняет `report --json`, `dbAdmission` опускается, явные блоки `notChecked` и
  код 2 сохраняются; сквозной тест с блоком и без.
- [x] 7.4 Некритичные замечания: `runner.run` добавляет `base_notes` в успешной ветке рабочей базы; `doctor`
  показывает/учитывает `yaxunit-admission` только там, где допуск нужен (не в копии ИБ, не у расширения, не при
  `loadProject = true`); документация RU/EN, OpenSpec, CHANGELOG.
- [x] 7.5 Тесты (метаданные в обоих каталогах и вне git diff, `inputPaths`, специальные файлы, `reasonCode`
  []/{}, `base_notes` рабочей базы, `doctor`), ruff, mypy, openspec validate, полный unittest.

## 8. Ревью 5828589: входы родителя, снятие префикса путей, reasonCode notChecked

- [x] 8.1 `gate/collect.py`, `sources/changes.py`, `model.py`, `plan.schema.json`, `cli.py`: `collect` и
  `collect_dirs` с `--parent` (родитель расширения) записывают `parentDir`, прочитанные пути родителя
  `parentPaths` (файл конфигурации и описания объектов/форм из `module_kinds`) и `parentInputDigest`; отпечаток
  считается по текущему содержимому файлов родителя. `verify_plan_inputs` сверяет входы родителя до открытия
  базы и проб (для `--worktree`, `--dir` и коммита Git); план со снимком `gate` (`parentDigest`) проверяет gate.
  Изменение флага `Server` в родителе после `collect --parent` отклоняет старый план с `input-changed` и
  рекомендацией `otk collect`.
- [x] 8.2 `sources/changes.py`, `gate/collect.py`: один контракт путей — относительно корня выгрузки; префикс
  `source` снимается один раз в `collect` и в сверке (`relative_changes`), `worktree_digest` получает
  относительные пути и применяет `prefix` только как каталог выгрузки. Тест вложенного одноимённого каталога
  (`src/src/fixture.txt`) при `source = src` и `cf`, плюс `inputPaths` и последующая правка.
- [x] 8.3 `gate/report.py`, `gate/reasons.py`, `public.py`: аудит `reasonCode` из `notChecked`/`dbAdmission`/`infra`/
  `static`/`run` — нестроковые значения нормализуются по тексту причины в `report.build`, `reasons.entry`/`item`/
  `gate_result` и не публикуются в `summary.json`/`report-result.v1`/`gate-result.v1`; поиск в
  `BLOCKING_VERDICTS`, `remediation` и публичная проекция не падают на списках/объектах. Сквозной тест
  `notChecked` с испорченными кодами и корректным `base-not-applied`: сводка и итоги валидны по схемам, код 2.
- [x] 8.4 Некритичное: гонка между `stat` и `open` в `_file_hash` отмечена в отчёте (не чинилась).
- [x] 8.5 Документация RU/EN, OpenSpec, CHANGELOG; тесты, `test_review82.py`, ruff, mypy, openspec validate,
  полный unittest.

## 9. Ревью 73e38e3: один разрешённый родитель для проверки и исполнения, относительный --parent

- [x] 9.1 `sources/changes.py`, `gate/runner.py`, `gate/pipeline.py`, `config.py`: `verify_plan_inputs(repo, plan,
  parent=...)` сверяет `parentDir` плана с эффективным родителем запуска (`project.parent`/`--parent`) и
  отклоняет с `input-changed` до `Platform`/`Session` и пробы: подмена пути A на B, план с родителем при запуске
  без него, старый план без полей родителя при настроенном родителе. `runner.run`/`_run` и `static_step`
  проверяют и используют один и тот же разрешённый каталог.
- [x] 9.2 `config.py`, `cli.py`: относительный `--parent` разрешается от текущего каталога во всех командах (как
  остальные пути CLI), `project.parent` — от корня проекта; `collect` с заданным, но несуществующим или
  неразрешимым родителем завершается `no-parent`, а не молча без родителя.
- [x] 9.3 Тесты через CLI: подмена пути A на B (`--parent` и `project.parent`), план без родителя при запуске без
  него, старый план без parent-полей при настроенном `parent`, `static --plan` с чужим родителем; `collect
  --parent` с `--repo` из другого каталога и отсутствующий/неразрешимый родитель.
- [x] 9.4 Документация RU/EN, OpenSpec, CHANGELOG; тесты, `test_review82.py`, ruff, mypy, openspec validate,
  полный unittest.
