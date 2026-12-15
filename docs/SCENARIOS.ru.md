# Сценарии в Richi

[English](SCENARIOS.md) | Русский

Сценарии превращают повторяемую многошаговую работу агентов — код-ревью,
проверки перед релизом, исследования, поиск багов и регрессионные прогоны — в
структурированные процедуры с памятью Richi, явными зависимостями шагов,
вопросами человеку и проверкой отчётов.

| Механизм | Назначение | Как загружается и выполняется |
|---|---|---|
| **Постоянное правило** | Короткое ограничение для каждого подходящего чата | Всегда загружается через `rules show`; может рекомендовать сценарий |
| **Запись `procedure`** | Справочный рецепт в базе знаний | Находится через `recall` или `tools get` как свидетельство |
| **Сценарий** | Исполняемый многошаговый DAG с состоянием, арендой и проверками | Запускается только по просьбе или подтверждению через `scenario run` |

## Как устроены сценарии

- **Выполняет агент в чате, состояние и проверки держит Richi.** Richi сам не
  запускает shell-команды и не поднимает агентов. Агент начинает запуск, берёт
  готовые шаги по одному, выполняет их в своей песочнице и с учётом своих
  разрешений и отправляет JSON-отчёт на проверку.
- **Расширяемые строительные блоки.** Команда `richi scenario catalog` показывает
  активные возможности платформы, блоки шагов (флаги `available` / `authorable`),
  проверки отчётов и предметные разделы, а `richi scenario templates` — встроенные
  шаблоны Richi. Сценарии с тегом `"block"` служат переиспользуемыми заготовками
  («кубиками»), а шаг `"scenario"` встраивает другой сценарий в родительский DAG
  (при запуске разворачивается в единый плоский граф глубиной до 5 уровней и до
  100 шагов, где узел блока агрегирует `summary`, `status`, `data`, `files` и
  `artifacts`). Шаг `"storage"` выполняет кастомные операции с Хранилищем
  артефактов Richi (`/#storage`) с автоподстановкой живого контекста
  HEAD-версии (`step.storage.recommended_base`,
  `step.storage.commands.put_stdin`) и необязательной проверкой
  `artifacts_required`.
- **Безопасные шаблоны и секреты.** Выражения `{{path | filter}}` и условия `if`
  разбираются без `eval`. Каждая подстановка внутри `command.params.command`
  обязана заканчиваться на `| shell`. Поля типа `secret` передаются через
  `--secret-env KEY=ENV_VAR` при запуске или взятии шага (предпочтительнее
  `--secret`, чтобы значения не попадали в `argv`) и никогда не пишутся в
  SQLite, задачи или журнал.
- **Записи запусков и журнал.** Каждый рабочий запуск (`run_kind='prod'`) создаёт
  запись `task` в состоянии `hypothesis` с тегом `scenario-run` и обновляет её на
  ключевых переходах; запуски `eval` и `fork` оставляют `task_entry_id` пустым,
  чтобы изолированные эксперименты не засоряли граф знаний. Все правки определений
  и события запусков пишутся в `scenario_events` (`richi scenario log`).

## Быстрый старт

Новые базы сразу создаются со схемой 8; команда `richi migrate` нужна только для
обновления баз схем 1–7 (перед миграцией она делает резервную копию SQLite). В
инициализированном workspace с зарегистрированным проектом встроенный шаблон
`review` в режиме `depth=fast` не требует внешних скиллов:

```sh
richi scenario plan review --input depth=fast
richi --project-path /path/to/service-example scenario run review --input depth=fast
# Подставьте run_id, который вернула команда scenario run:
richi --project-path /path/to/service-example scenario next run-review-20261127-0001 --claim
richi --project-path /path/to/service-example scenario report run-review-20261127-0001 fast_check --json - <<'EOF'
{"status":"done","summary":"Проверен текущий diff; проблем не найдено.","data":{"findings":[]}}
EOF
richi --project-path /path/to/service-example scenario answer run-review-20261127-0001 decision approve_as_is --comment 'Проверено'
```

## Сценарии в `richi map`

Откройте `richi map` и перейдите на вкладку **«Сценарии»**. Внутри пять разделов:

- **Ревью**: сводка по запускам ревью, список находок по всем запускам,
  запомненные паттерны ложных срабатываний и разбор вердиктов (`actionable_bug`,
  `valid_nit`, `false_positive` + `wont_fix`, `fixed`/`open`) на странице,
  открытой командой `richi map` (страница из закладки складывает пометки в
  корзину только для чтения и формирует `richi scenario feedback <run_id> --batch -`).
  Полный набор статусов (`unreviewed_dismissed`, `wont_fix` для подтверждённых
  находок, заметки) и `--remember-pattern` (только CLI; `richi map` никогда не
  пишет записи в память знаний) записываются через `richi scenario feedback`.
- **Запуски**: активные и завершённые запуски с группировкой по задачам Бэклога
  (плюс секция непривязанных прогонов с привязкой или созданием задачи в 1 клик и
  через `richi scenario link-task`), статусы шагов, разворачиваемые блоки
  прогонов прямо внутри карточек задач на `/tracker` и `/board`, переход к узлу
  `task` на графе и копируемая команда `richi scenario answer` для ожидающих
  вопросов человеку (ответ записывается в чате, не в браузере).
- **Сценарии**: каталог глобальных, проектных и встроенных определений с
  группировкой по категориям (`onboarding`, `development`, `review`, `research`,
  пользовательские категории через `richi scenario category list` / `add` /
  `update` / `remove` с необязательным `--clear-scenarios` и сворачиваемый
  системный блок `system` для обслуживания самого Richi: `knowledge-validation` и
  `workspace-hygiene`), а также визуальный редактор графа и
  списка (включая сохранение выбранных шагов в кубики и развёртку узла `scenario`
  в редактируемые шаги). Страница, открытая через `richi map`, сохраняет
  определения и категории напрямую; страница из закладки собирает команды
  `richi scenario apply` и `richi scenario category`. Если другой шаг читает
  сводный результат кубика, перед разворачиванием измените эту ссылку.
  Зависимости `needs` переходят к развёрнутым шагам.

  | Категория | Встроенные шаблоны | Когда выбирать |
  |---|---|---|
  | `onboarding` | `onboarding`, `project-onboarding` | Интерактивное знакомство со всеми возможностями Richi после установки (со страницей `/onboarding`), а также изучение существующего репозитория с проверкой команд, досье архитектуры в `/#storage` и привязанная к файлам база знаний |
  | `development` | `feature-development`, `release-notes` | Разработка фичи по спеке (`code-explorer`, 2–3 варианта архитектуры в `/#storage`, Red-Green TDD, проверка Default-FAIL, двухфазный кубик `block-grounded-review`) и выпуск релизов с аудитом `git diff` и changelog в `/#storage` |
  | `review` | `review`, `deep-review`, `bug-hunt` | Масштабируемое ревью diff и PR (`depth=fast` перед коммитом или `depth=standard` параллельные линзы + валидатор `>= 80`), 9-этапное исследовательское ревью кода и архитектуры с дебатами в `/#storage` и охота на баги по ортогональным траекториям с Red-Green фиксом |
  | `research` | `engineering-research`, `incident-triage` | Масштабируемые исследования и сверка с baseline (`baseline_only` / `standard` / `deep` параллельная разведка, замеры в `/#storage`, `compare` дельты, сверка цифр и Pre-mortem) и системная отладка инцидентов (конкурирующие гипотезы RCA, предохранитель 3 попыток) |
  | `system` | `knowledge-validation`, `workspace-hygiene` | Периодическое обслуживание самого Richi (в отдельном чистом сервисном чате): единый аудит условного TTL, Git-дрейфа, противоречий, карантина гипотез и CAS-дедупликации (Gate D4), а также чистка SQLite, `/#storage` (`verify`/`repack`/`backup`), временных папок и журналов |

- **Кубики**: библиотека переиспользуемых последовательностей шагов
  (`tags: ["block"]`, включая встроенные `block-context-preflight`,
  `block-grounded-review` и `block-evidence-anchor`), создание заготовок, вставка кубика в сценарий единым
  узлом `scenario` или развёрнутыми шагами, а также переносимый экспорт и импорт
  `.json` с проверкой поверхности безопасности (на странице из закладки формируются
  команды `richi scenario import --inspect` / `--trust-sha256`).
- **Журнал**: лента правок определений и событий запусков от новых к старым.

## Контроль оператора и безопасность

- **Хуки жизненного цикла.** Хуки `SessionStart` в Claude Code и Cursor сами
  напоминают о запусках после привязки чата к workspace. В новом чате
  сначала выберите workspace. Привязанный чат увидит свои активные запуски (`active_scenarios`) и запуски из
  терминала, ожидающие привязки к чату (`unclaimed_runs`). При желании можно подключить хуки `Stop`
  (напоминает агенту завершить взятые шаги с лимитом `--max-continuations`, по
  умолчанию 5) и `PreCompact` (передача состояния перед сжатием контекста) через
  `richi scenario hook` (`--format` принимает ID любого настроенного агента или
  имя протокола из `agents.HOOK_PROTOCOLS`, например `hook-specific-output`,
  `cursor-v1`, `richi`, `claude`, `cursor`, `codex`, `antigravity`; передайте
  `--chat ID`, если в окружении хука нет `RICHI_CHAT_ID`):

```sh
richi scenario hook session-start --agent claude
richi scenario hook stop --agent claude --format claude
richi scenario hook pre-compact
```

  Пауза (`scenario pause`), отмена (`scenario cancel`) или открытый вопрос
  человеку (`waiting_human`) при отсутствии взятых шагов немедленно
  останавливают продолжения хука `Stop`.
- **Импорт общих сценариев.** Экспортированные файлы `.richi/scenarios/*.json`
  хранят `definition` сценария и могут содержать промпты, shell-команды, скиллы
  и запись в память. Сначала проверьте файл в режиме чтения через `--inspect`
  (код возврата 0; импорт требующего доверия сценария без `--trust-sha256`
  завершается с кодом 1 и `code="trust_required"`), изучите вычисленный `sha256`
  и `security_summary`, а затем передайте полный 64-символьный SHA-256 хеш для
  привязки доверия к `(scope, project_id, sha256)`:

```sh
richi scenario import .richi/scenarios/review.json --project service-example --inspect
richi scenario import .richi/scenarios/review.json --project service-example --trust-sha256 0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef
```

- **Хранение.** Определения лежат в `metadata` workspace и никогда не попадают в
  `recall` или `search`. Состояние запусков хранится в `scenario_runs`,
  `scenario_steps` и `scenario_events`, входит в `richi backup`,
  `richi artifact backup` (включая версии артефактов, на которые ссылаются
  `scenario_steps`) и учитывается в `richi storage stats --deep`.

Полные процедуры для агентов см. в
[SCENARIOS.ru.md](../skills/richi/references/SCENARIOS.ru.md) и
[SCENARIOS_EVAL.ru.md](../skills/richi/references/SCENARIOS_EVAL.ru.md).
