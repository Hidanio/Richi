# Вердикты ревью, обмен сценариями и golden eval

[English](SCENARIOS_EVAL.md) | Русский

Этот справочник описывает операции после запуска сценариев: запись вердиктов по
находкам и паттернов ложных срабатываний, закрепление baseline, метрики
выполнения, fork запусков, обмен сценариями через репозиторий и golden-оценки.
Создание и пошаговое выполнение описаны в [SCENARIOS.ru.md](SCENARIOS.ru.md).

## Вердикты по находкам и паттерны ложных срабатываний

Список канонических идентификаторов находок (`f:<12-hex>`) получай через
`scenario status`, а затем записывай вердикты (`actionable_bug`, `valid_nit`,
`false_positive`) и статусы разрешения (`open`, `fixed`, `wont_fix`,
`unreviewed_dismissed`):

```sh
richi --compact-json scenario status run-review-20261127-0001 --findings
richi --compact-json --project-path /path/to/service-example scenario feedback run-review-20261127-0001 \
  --finding f:a1b2c3d4e5f6 --verdict actionable_bug --resolution fixed --note 'Добавлена проверка на None'
richi --compact-json --project-path /path/to/service-example scenario feedback run-review-20261127-0001 \
  --finding f:b2c3d4e5f6a1 --verdict false_positive --resolution wont_fix \
  --remember-pattern --scope-path src/cache --safety-condition 'Вызывающий код проверяет непустой ключ до чтения' \
  --rev 2222222222222222222222222222222222222222 --note 'Намеренный fallback кеша'
richi --compact-json --project-path /path/to/service-example scenario feedback run-review-20261127-0001 --batch - <<'EOF'
[{"finding_id":"f:a1b2c3d4e5f6","verdict":"actionable_bug","resolution":"fixed"},{"finding_id":"f:c3d4e5f6a1b2","verdict":"valid_nit","resolution":"wont_fix"}]
EOF
```

- `--remember-pattern` (только CLI, недоступен через `richi map`) сохраняет
  ограниченную областью путей подтверждённую запись `fact` для будущих шагов
  `memory.brief` (`include_learnings: true`). Требуются
  `--verdict false_positive`, 1–10 относительных префиксов `--scope-path`,
  `--safety-condition` (10–500 символов), необязательный `--rev REV`
  (фиксирует коммит, на котором проверили паттерн), необязательный
  `--title TEXT` (<= 180 символов) и опциональная
  однострочная заметка `--note` (<= 500 символов; без `--remember-pattern` до
  1000 символов).
  При записи Richi разрешает имя ветки, выражение вроде `HEAD~1` или короткий
  SHA в полный идентификатор коммита. Полный SHA можно передать и для коммита,
  которого пока нет в локальном клоне.
  При повторном подтверждении сохраняются источники и метки паттерна. Прежние
  название, ревизия и объяснение сохраняются, если пользователь их не менял.
  Если объединённые данные превышают лимит, Richi отклоняет весь запрос.
- При обычной разметке вердиктов проверяй ответ на `unmatched_finding_ids`
  (неизвестные или ошибочные ID находок завершаются с кодом 0 без привязки к
  находкам запуска; с `--remember-pattern` неизвестный ID завершается с кодом 1
  и `not_found`). Обратная связь запрещена для `eval` (допустима для `prod` и
  `fork`); `--remember-pattern` и агрегация в Review Hub применяются только к
  `prod`.

## Закрепление baseline и статистика выполнения

```sh
richi --compact-json scenario baseline run-review-20261127-0001
richi --compact-json scenario baseline run-review-20261127-0001 --clear
richi --compact-json scenario stats --scenario review --project service-example --last 20 --kind prod
richi --compact-json scenario review-hub --project service-example --limit 30
```

- `scenario baseline` закрепляет (или снимает с `--clear`) завершённый запуск
  `prod` как эталон для шагов `compare` в паре `(scenario_id, project_id)`.
  Запуски `eval` и `fork` закреплять нельзя.
  В режиме `as_of_commit` сравнение использует указанный в шаге `baseline_run`,
  если он завершился к моменту отсечки. Иначе выбирается самый поздно созданный
  из подходящих запусков `prod`. Закрепление эталона и последующая привязка
  задачи не меняют этот выбор. Для старых запусков время завершения определяется
  по меткам завершения всех шагов. Запуски с неполными метками исключаются.
- `scenario stats` считает долю успешных завершений, долю прохождения с первой
  попытки, медиану p50 длительности, число отклонений отчётов и частые причины
  сбоев/блокировок (`--kind`: `prod`, `eval`, `fork` или `all`; `--last` 1–200;
  необязательный `--version`).
  Запуск прошёл с первой попытки, если до завершения не было отклонённых отчётов
  и повторов после сбоя. Каждый разрешённый повтор шага после сбоя расходует
  один из `retry.max` повторов. Передача аренды и восстановление заблокированного
  шага сохраняют этот лимит. Длительность измеряется до перехода в `done`.
  Для старых запусков Richi берёт время завершения последнего шага и восстанавливает
  повторы из журнала. После очистки журнала действует прежняя оценка по числу захватов.
- `scenario review-hub` возвращает read-only снимок Review Hub (`--project ID`
  или глобальный `--project-path PATH`; `--limit` 1–200): `kpis` (баланс
  сигналов, открытые блокеры `P0`/`P1`, доля сигнала по шагам, эффективность
  критика и полная по области проекта сводка `kpis.fp_health` с полями `total`,
  `fresh`, `stale`), дедуплицированные `findings` (помеченные `likely_fixed`
  идут после актуальных) и до 50 записей `fp_patterns`.

## Fork запуска с промежуточного шага

```sh
richi --compact-json scenario fork run-review-20261127-0001 --from merge --dry-run
richi --compact-json scenario fork run-review-20261127-0001 --from merge --use-latest
```

- `scenario fork` замораживает совместимые завершённые шаги строго по DAG
  `needs` и пересчитывает `--from`, всех его потомков, а также любые
  незавершённые, отсутствующие или сменившие форму/матрицу параллельные ветки
  (и их потомков), возвращая `run_id` (при записи), `parent_run_id`,
  `fork_from`, `frozen_steps` и `recompute_steps`. Если выбрать блок, Richi
  повторит все его шаги, включая вложенные блоки. Завершённые шаги перед
  блоком сохранят свои результаты. Перед записью проверь план через `--dry-run`.
- `--use-latest` берёт последнюю сохранённую версию сценария вместо снимка
  исходного запуска. Прежний отчёт должен удовлетворять новой схеме обязательных
  полей, их типов и списка файлов. Richi также сверяет зависимости, условия
  входа, параметры работы после подстановки, настройки исполнителя и проверки
  отчёта. Если работа изменилась или её соответствие нельзя подтвердить, шаг
  нужно выполнить заново. Для матрицы должны совпадать комбинации
  параметров и их индексы. Richi сохраняет согласование, только если по прежним
  входам и отчётам может подтвердить тот же текст вопроса или пунктов чек-листа
  после подстановки значений и те же правила ответа. Если зависимость несовместима,
  предварительная проверка и запуск показывают шаг, от которого надо начать пересчёт.
- Fork рабочего запуска создаёт изолированный запуск `run_kind='fork'` с пустым
  `task_entry_id` (запись `task` не создаётся, а `memory.record` понижается до
  изолированных записей `"hypothesis"` без изменения существующих
  `false-positive` или карточек вне проекта). Fork запуска `eval` сохраняет
  `run_kind='eval'`, `case_id`, `memory_mode`, `current_fp`, `commit_time`,
  `base_rev` и `head_rev`.

## Экспорт и импорт общих сценариев (2 шага с проверкой хеша)

Общие сценарии репозитория (`.richi/scenarios/*.json`) всегда передавай через
`scenario export` (`--out` записывает переносимый JSON `definition`) и
`scenario import`, а не через `scenario apply`, чтобы все исполняемые элементы,
тексты промптов и метаданные были привязаны к проверенному SHA-256 хешу:

```sh
richi --compact-json scenario export review --out .richi/scenarios/review.json
richi --compact-json scenario import .richi/scenarios/review.json --project service-example --inspect
richi --compact-json scenario import .richi/scenarios/review.json --project service-example \
  --trust-sha256 0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef
```

1. **Шаг 1 — read-only предпросмотр (`--inspect`)**: вызови
   `scenario import FILE --project ID --inspect` (или `--global --inspect`). Richi
   откроет хранилище только на чтение (`exit 0`) и вернёт `sha256`,
   `requires_trust`, `already_trusted` и `security_summary` по всем
   `sub_scenarios`, командам, скиллам, инструкциям, чтениям и записям памяти,
   вопросам человеку, секретам, проверкам, условиям/матрицам, входам, метаданным и
   `layout`. Вызов
   `scenario import` без `--inspect` и `--trust-sha256` на неодобренном файле
   завершается с ошибкой `code: "trust_required"` (`exit 1` в `stderr`).
2. **Шаг 2 — явное одобрение пользователя**: покажи сводку пользователю. Только
   после его согласия повтори `scenario import` с точным 64-символьным
   `--trust-sha256` (`digest_mismatch`, если файл изменился; добавь `--replace`
   для обновления существующего ID). Доверие привязано к
   `(scope, project_id, sha256)`; не доверяй непроверенному файлу.

## Golden-кейсы с фиксированными коммитами и `eval`

Golden-кейсы фиксируют Git SHA коммитов (7–64 hex-символа, не плавающие имена
веток), чтобы воспроизводимо оценивать сценарии ревью:

```sh
richi --compact-json scenario golden add --json - <<'EOF'
{"id":"auth-bug-1","title":"Разыменование None-сессии","project_id":"service-example","base_rev":"1111111111111111111111111111111111111111","head_rev":"2222222222222222222222222222222222222222","commit_time":"2026-11-20T12:00:00Z","expected_bugs":[{"id":"nil-session","file":"src/auth.py","line_range":[40,45],"symbols":["session"],"description":"Нет проверки на None перед session.user"}],"known_traps":[{"id":"safe-fallback","file":"src/cache.py","line_range":[10,18],"symbols":["cache_get"],"description":"Намеренный fallback"}]}
EOF
richi --compact-json scenario golden list --project service-example
richi --compact-json scenario golden remove auth-bug-1 --project service-example
```

Каждый кейс (<= 64 КиБ) хранится глобально (`--global`) или в области проекта
(`project_id` в JSON либо `--project ID`), поэтому одинаковые ID не конфликтуют
между проектами (`scenario golden remove` требует соответствующий `--project ID`
или `--global`). Кейс содержит 1–50 `expected_bugs` и 0–50 `known_traps`;
элементу нужны относительный `file` и `line_range` (`[start, end]`) и/или
`symbols`. Необязательный `commit_time` (ISO-8601 UTC с часовым поясом) задаёт
границу видимости памяти для режимов `as_of_commit` и `with_fp_only`.

Запусти изолированный прогон, выполни его шаги (`scenario next RUN --claim` и
`scenario report` с `--project-path`), а затем посчитай оценку:

```sh
richi --compact-json --project-path /path/to/service-example scenario eval bug-hunt --case auth-bug-1 --memory-mode clean
richi --compact-json --project-path /path/to/service-example scenario eval bug-hunt --case auth-bug-1 --memory-mode with_fp_only --current-fp
# Выполни все готовые шаги возвращённого eval run_id с --project-path перед оценкой:
richi --compact-json scenario eval bug-hunt --case auth-bug-1 --score run-bug-hunt-20261127-0001
richi --compact-json scenario eval bug-hunt --case auth-bug-1 --score run-bug-hunt-20261127-0002 --compare-run run-bug-hunt-20261127-0001
```

| `--memory-mode` | Что видят `memory.recall` / `memory.brief` во время eval |
|---|---|
| `clean` (по умолчанию) | Чтения памяти пропущены; оценивается качество сценария без внешней памяти |
| `as_of_commit` | Записи, рёбра и паттерны ложных срабатываний на момент `commit_time` или раньше, чей `created_rev` является предком `head_rev` (без утечек из будущего) |
| `with_fp_only` | Только паттерны ложных срабатываний в выбранной области. Richi проверяет дату записи и указанную ревизию Git. |

Флаг `--current-fp` в режимах `as_of_commit` и `with_fp_only` (отклоняется с
`clean`) явно включает текущие активные паттерны ложных срабатываний на
исторических коммитах (`current_fp: true` в запуске и оценке).
Флаг снимает ограничение по дате записи для подсказок о ложных срабатываниях в `memory.brief`.
Для поисковой выдачи обоих шагов сохраняется ограничение по дате. Если у паттерна указан
`created_rev`, эта ссылка должна указывать на `head_rev` или его предка.
Для паттернов без ревизии применяется отбор по дате согласно режиму.
Если в старом паттерне сохранено символическое имя или короткий SHA,
историческая оценка пропустит паттерн. Чтобы включить его, повторно
подтверди паттерн с полным SHA исходного коммита.
Запуски `eval` оставляют `task_entry_id` пустым, проверяют `findings_grounded`
по снимку зафиксированного коммита `head_rev`, выполняют `memory.record` в
режиме dry-run (`simulated_eval`) и выполняют взаимно однозначное сопоставление
без учёта `severity`, плюс `extra_unjudged` и парное сравнение по багам через
`--compare-run` (`newly_caught`, `regressed_missed`).

Golden-кейс передаёт базовый SHA, конечный SHA и диапазон сравнения в текстовые
параметры `base`, `branch` и `target`. Явно переданное значение такого параметра
должно совпадать с кейсом. В своём сценарии можно назначить параметру типа
string или text роль `eval_role` со значением `base`, `head` или `range`.
Для обычного пользовательского параметра с таким же именем укажи
`"eval_role": "input"`. Встроенный `pre-commit-review` в eval выдаёт агенту
исторический diff, а при обычном запуске — изменения в индексе и рабочем дереве.

В обеих позициях сравнения нужен eval-прогон, привязанный к тому же кейсу,
области и Git-ревизиям. Fork исторического eval сохраняет эту привязку.
Поле `labels_sha256` в ответе идентифицирует текущий набор ожидаемых багов
и известных ложных срабатываний. После редактирования разметки оценка
сохранённых находок пересчитывается. Для воспроизведения прежнего результата
сохрани использованную разметку вместе с оценкой.
