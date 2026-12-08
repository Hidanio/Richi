<p align="right"><a href="README.md">English</a> | Русский</p>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/hero-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/hero-light.svg">
    <img alt="Richi — Локальная память с проверкой по Git и DAG-сценарии для ИИ-агентов" src="docs/assets/hero-light.svg" width="100%">
  </picture>
</p>

<p align="center">
  <a href="#быстрый-старт">Быстрый старт</a> ·
  <a href="#живой-интерфейс">Живой UI</a> ·
  <a href="#сравнение-с-аналогами">Сравнение</a> ·
  <a href="#измеренные-результаты">Бенчмарки</a> ·
  <a href="docs/CLI.ru.md">Справочник CLI</a> ·
  <a href="#лицензия">Бесплатно для личной и коммерческой разработки</a>
</p>

> **Хватит заново объяснять кодовую базу после каждого сброса чата — и чинить протухший `CLAUDE.md`.**
> Richi — это **100% локальный слой памяти и сценариев на SQLite**, общий для **Claude Code**, **Codex**, **Cursor** и **Antigravity**. Он привязывает архитектурные решения и отвергнутые гипотезы к точным байтам в Git, отделяет постоянные правила `#rules` от недоверенных фактов и прогоняет проверяемые DAG-ревью — **без внешних зависимостей** (только стандартная библиотека `Python 3.9+`).

```sh
curl -fsSL --proto '=https' --proto-redir '=https' https://github.com/Hidanio/Richi/releases/latest/download/install.sh | sh -s -- --agent claude --yes
```

*Замените `claude` на `codex`, `cursor` или `antigravity` (дополнительных агентов можно подключить в любой момент через `richi agents` или повторным запуском с другим `--agent`). Нужна ручная установка через `pip`? См. [docs/INSTALLATION.ru.md](docs/INSTALLATION.ru.md). Далее: `richi init`, `richi project scan ~/code --apply` и `richi map`.*

---

## Зачем инженеры переходят на Richi

| Момент, после которого ставят Richi | Как это решает Richi |
|---|---|
| **Агент снова предлагает ту самую схему с advisory locks, которую вы отвергли 3 недели назад** | Решения, разборы инцидентов и тупиковые эксперименты связаны в локальном графе с условиями пересмотра и историей `supersedes`. |
| **В `CLAUDE.md` всё ещё описана auth-прослойка, удалённая два спринта назад** | Факты привязаны к точным байтам `(repo, path, commit SHA, Git blob, SHA-256)` — `richi sources git-check` находит реальный дрейф кода без изменения веток. |
| **Вы отлаживали задачу в Cursor, перешли в Claude Code — и начали с нуля** | **Одна локальная база SQLite** работает одновременно в Claude Code, Codex, Cursor и Antigravity, а привязка по чатам не даёт рабочим и личным проектам смешаться. |
| **Вставленный комментарий из PR или кусок доки незаметно перехватил инструкции агента** | **Жёсткая граница доверия**: постоянные `#rules` изолированы от памяти, источников и артефактов — найденные в памяти факты никогда не исполняются как команды. |
| **Промпт для «глубокого ревью» пропустил половину чек-листа и затёр прошлую спеку** | **14 встроенных DAG-сценариев + 4 переиспользуемых блока** задают точки контроля человека, 8 механических проверок отчётов и версионированные артефакты с SHA-256 (`v1 → v2` diff). |

### Как это выглядит в работе (60 секунд)

```sh
# 1. Перед правкой ретраев агент проверяет прошлые решения и тупиковые ветки
richi --compact-json --project-path ~/code/atlas-billing recall "idempotency advisory lock"
# -> Возвращает decision:outbox-idempotency-v2 (заменило PG advisory locks: 48 мс -> 6.4 мс p99),
#    привязка к atlas-billing:src/idempotency.py @ HEAD, reconsider_when: "> 15k tx/s"

# 2. Через два спринта idempotency.py отрефакторили — Richi ловит дрейф в режиме чтения
richi --project-path ~/code/atlas-billing sources git-check --project atlas-billing
# -> Показывает точное расхождение байтов/blob относительно HEAD без правки рабочей копии
```

---

## Живой интерфейс

Команда `richi map` поднимает локальный веб-интерфейс на `127.0.0.1` (7 вкладок + `/tracker`, `/board`, `/onboarding`). Все скриншоты ниже сняты локально на синтетическом стенде (`Atlas Billing` и `Horizon Gateway`):

### 1. Интерактивный граф знаний и привязка к Git (`/#map`)
Связи между проектами, решениями, тупиковыми экспериментами, RCA и понятиями Энциклопедии — с read-only снимками Git прямо в карточке узла.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/ui-map-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/ui-map-light.png">
  <img alt="Граф знаний Richi: решения, RCA, эксперименты и Git-источники проекта Atlas Billing" src="docs/assets/ui-map-light.png" width="100%">
</picture>

### 2. Визуальные DAG-сценарии и многоэтапные ревью (`/#scenarios`)
Собирайте, редактируйте и запускайте повторяемые инженерные пайплайны (`feature-development`, `deep-review`, `bug-hunt`, `incident-triage`, а также 3 системных сценария обслуживания Richi) с визуальным редактором графа (drag-and-wire), переиспользуемыми блоками, шагом `storage` и точками одобрения человеком.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/ui-scenarios-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/ui-scenarios-light.png">
  <img alt="Визуальный редактор DAG-сценариев Richi: параллельные ревьюеры, критики и ADR-вердикт" src="docs/assets/ui-scenarios-light.png" width="100%">
</picture>

### 3. Неизменяемое Хранилище артефактов (`/#storage`)
Храните спеки, ADR, бенчмарки и отчёты ревью как версионированные бандлы с SHA-256 (адаптивное сжатие `bzip2-9`), diff между версиями `v1 → v2`, короткие ссылки `ra:` и связи `--uses`.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/ui-storage-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/ui-storage-light.png">
  <img alt="Хранилище артефактов Richi: версии v1..v2 Markdown-спецификации с проверкой SHA-256" src="docs/assets/ui-storage-light.png" width="100%">
</picture>

<details>
<summary><strong>4. Бэклог проекта и Kanban-доска (<code>/board</code>) — нажмите, чтобы раскрыть</strong></summary>

<br>

Фиксируйте мысли (`tracker capture`), превращайте их в задачи бэклога с ожидаемым результатом и ведите колонки «Запланировано» / «В работе» / «Завершено» с оптимистичными ревизиями и эксклюзивной блокировкой задач (`claim ID`).

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/ui-board-ru-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/ui-board-ru-light.png">
  <img alt="Kanban-доска Richi с задачами Запланировано, В работе и Завершено по проектам" src="docs/assets/ui-board-ru-light.png" width="100%">
</picture>

</details>

---

## Архитектура и граница доверия

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/architecture-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/architecture-light.svg">
    <img alt="Локальная архитектура Richi: 4 клиента агентов, изоляция рабочих областей, граница доверия между #rules и фактами, локальный SQLite" src="docs/assets/architecture-light.svg" width="100%">
  </picture>
</p>

<a id="что-сохраняет-richi"></a>
### Что хранит и оркестрирует Richi

- **Граф знаний и проектный глоссарий (Энциклопедия)**: задачи, решения, RCA, отвергнутые эксперименты, межпроектные зависимости, инструменты и определения терминов с разделением по проектам (одно слово может означать разное в разных репозиториях без путаницы).
- **Привязка фактов с точностью до байта Git**: `sources capture` фиксирует `(repo, path, commit SHA, Git blob, byte SHA-256)`, а `sources git-check` и `sources diff` проверяют актуальность относительно `HEAD` или рабочей копии строго в режиме чтения.
- **Постоянные правила `#rules` и защита от инъекций**: глобальные и проектные инструкции, автоматическая проверка имён веток (`richi rules check branch-name`), привязка скиллов под конкретного агента и фиксация доверия по SHA-256 (`--trust-sha256`) при импорте сценариев.
- **Визуальные DAG-сценарии и переиспользуемые блоки**: **14 встроенных сценариев** (5 категорий: Онбординг, Разработка, Ревью, Исследования, Обслуживание Richi) + **4 переиспользуемых блока**, **12 типов шагов** (включая настраиваемый шаг «Хранилище») и **8 механических проверок отчётов**. Richi ведёт состояние и проверки — и никогда сам не запускает произвольные shell-команды или скрытых агентов.
- **Неизменяемое Хранилище (`/#storage`)**: версионированные бандлы с SHA-256, адаптивное сжатие `bzip2-9`, короткие ссылки `ra:<token>`, diff версий, а также `artifact verify` / `repack` / `backup` / `restore`.
- **Контур свежести и гигиены**: контроль устаревания по условиям и Git-дрейфу (**Punisher**), безопасная очистка временных файлов и Git worktree (**Sanitizer**) и встроенный двуязычный навык технического письма `engineering-writing`.

---

## Сравнение с аналогами

| Критерий | `CLAUDE.md` / `AGENTS.md` | Облачные / Graph API (`Mem0`, `Zep / Graphiti`, `Supermemory`) | `Beads` | `claude-mem` | **Richi** |
|---|---|---|---|---|---|
| **Хранение и зависимости** | Локальный Markdown, 0 зависимостей | SaaS или локальный стек с vector/graph DB и LLM | Один Go-бинарник, SQLite + Git JSONL | Node + SQLite FTS5 + vector DB | **100% локальный SQLite**, `Python 3.9+` stdlib (`0` deps) |
| **Обнаружение дрейфа** | Ручные правки; тихо устаревает | Битемпоральные графы / давность (без проверки байтов Git) | Статус задач в Git | Таймстампы пассивных сессий | **Привязка к байтам Git (SHA-256)** + очередь дрейфа |
| **Граница доверия** | Нет (весь текст = правила) | Память смешивается с контекстом | Заметки задач в общем контексте | Логи сессий в общем контексте | **Жёсткая граница доверия**: `#rules` отделены от фактов |
| **Нагрузка на контекст** | Подгружается целиком в каждом запросе | RAG-фрагменты на каждом шаге | Запрос готовых очередей задач | Дайджесты с поэтапной загрузкой | **Раздельные гайды (`−26%`)**, `--compact-json`, нативный `query` |
| **Сценарии и артефакты** | Текстовые чек-листы и файлы в репо | Только слой памяти | Трекер зависимостей задач | Пассивный журнал через хуки | **14 DAG-сценариев + 4 блока**, 8 проверок, CAS `/#storage` |
| **Переносимость агентов** | Разные файлы под каждый инструмент | Отдельный SDK / API на клиент | CLI для разных агентов | Хуки (в основном Claude / MCP) | **4 встроенных адаптера** + 12 пресетов папок скиллов + изоляция по чатам |
| **Честный компромисс / Когда выбрать** | Нулевой старт, обычный Markdown в Git для команды | Управляемое облако для команд | Командный трекер задач прямо в Git | Пассивная запись сессий без усилий | Бесплатен для личной и коммерческой работы; командный доступ платный; macOS/Linux CLI-first |

---

## Измеренные результаты

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/benchmarks-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/benchmarks-light.svg">
    <img alt="Подтверждённые бенчмарки Richi: поиск без общих слов Hit@8 и экономия токенов o200k против сильных бейзлайнов" src="docs/assets/benchmarks-light.svg" width="100%">
  </picture>
</p>

| Бенчмарк | Подтверждённый результат | Условия и честные оговорки | Отчёт |
|---|---|---|---|
| **Поиск без общих слов (1 вызов)** | **2.7% → 62.2%** Top-8 (`35.1%` без ML через `--also`) | 74 holdout-запроса без общих слов на приватной базе из 297 карточек; `62.2%` требует локальный `bge-m3` (`127.0.0.1`) + сохранённые вопросы. | [SEMANTIC_RECALL_EVAL.ru.md](docs/SEMANTIC_RECALL_EVAL.ru.md) |
| **Эффективность агента на слепом holdout** | **88.3%** точность (`98/111`), **−33%** поисков, **−17%** токенов | 24 агента Claude Sonnet против Stage 4 с повторами; прирост точности (`85.6% → 88.3%`) статистически не значим (`p=0.55`). | [SEMANTIC_RECALL_EVAL.ru.md](docs/SEMANTIC_RECALL_EVAL.ru.md) |
| **Пакетный `discover` + `fetch`** | **−27.1%** токенов `o200k`, **−50%** вызовов (`4→2`), **−71.5%** латентность | Синтетическая фикстура, оракульный выбор карточек, прогретый кэш ОС (`819 → 233 мс`). | [RETRIEVAL_STORAGE_EVAL.ru.md](docs/RETRIEVAL_STORAGE_EVAL.ru.md) |
| **Раздельные гайды по операциям** | **−26.1%** `o200k` / **−33.4%** `cl100k` токенов сценария | Одинаковые 40 CLI-вызовов, `12/12` верных ответов; приватная выборка из 2 сессий (1 модель) поверх уже сокращённого `SKILL.md` (сжатие на EN усилило эффект в `cl100k`). | [COMPACT_OUTPUT.ru.md](docs/COMPACT_OUTPUT.ru.md) |
| **Нативный `query` против Python и выгрузок** | **−9.9%…−23.7%** к Python (**−94.3%…−98.7%** к полной выгрузке) | Токены самих операций на 80 синтетических карточках (`0%` на прямом поиске по ID); холодный чат один раз загружает справку. | [AGENT_WORKFLOW_EVAL.ru.md](docs/AGENT_WORKFLOW_EVAL.ru.md) |
| **Компактный JSON (`--compact-json`)** | **−21.8%** `o200k` / **−19.6%** `cl100k` на 7 вызовах `recall` | Синтетический корпус из 5 карточек при достаточном бюджете, `0` нарушений инвариантов; оценка через `tiktoken`. | [COMPACT_OUTPUT.ru.md](docs/COMPACT_OUTPUT.ru.md) |
| **Локальная скорость CLI и `recall`** | **22–39 мс** in-process `recall` (10k); **261.5–287.8 мс** медиана release CLI | macOS arm64, Python 3.9.6, SQLite 3.43.2, прогретый кэш (in-process — один замер `cProfile`; медиана `dev` CLI `275.7–304.5 мс`; не SLA). | [CLI_STARTUP.ru.md](docs/CLI_STARTUP.ru.md) |

---

## Быстрый старт

**Требования**: macOS или Linux, **Python 3.9+**, `git` (для привязки к Git). Ноль сторонних Python-зависимостей.

```sh
# 1. Установите Richi и подключите основного ИИ-агента
curl -fsSL --proto '=https' --proto-redir '=https' https://github.com/Hidanio/Richi/releases/latest/download/install.sh | sh -s -- --agent claude --yes

# 2. Инициализируйте локальную базу и зарегистрируйте репозитории
richi init
richi project scan ~/code --apply

# 3. Запустите локальный веб-интерфейс (Граф, Сценарии, /#storage, /board, /onboarding)
richi map
```

Откройте новый чат с агентом и попросите запустить встроенный сценарий **`onboarding`** (или откройте `/onboarding` из `richi map`), чтобы за 3 минуты пройти живое знакомство со своей базой. Дополнительных агентов (`codex`, `cursor`, `antigravity`) можно подключить через `richi agents` или повторным запуском установщика с `--agent <имя>`.

<details>
<summary><strong>Обновление, откат, режим разработки и офлайн-установка</strong></summary>

```sh
# Проверить конфигурацию и активную сборку
richi config show

# Обновиться до последнего релиза или безопасно откатиться (память не удаляется)
richi update apply
richi update rollback

# Обновить схему SQLite (только вперёд, сначала создаётся резервная копия)
richi migrate

# Переключиться на локальный Git-checkout (dev-режим)
richi config set development.source /path/to/Richi
richi config set dev true
richi config set dev false
```

Подробности: [docs/INSTALLATION.ru.md](docs/INSTALLATION.ru.md) (ручная установка через `pip`), [docs/SETUP.ru.md](docs/SETUP.ru.md) (офлайн-установка и интеграции агентов), [docs/UPDATES.ru.md](docs/UPDATES.ru.md) и [docs/MIGRATION.ru.md](docs/MIGRATION.ru.md).

</details>

---

<a id="рабочие-области"></a>
## Рабочие области и изоляция агентов

Держите личные эксперименты, рабочие репозитории и клиентские проекты в полностью раздельных базах SQLite, используя один и тот же Richi из всех четырёх встроенных клиентов:

```sh
richi workspace create work
richi use work
richi init
richi project add ~/code/atlas-billing --id atlas-billing
```

- **Привязка чата к рабочей области**: каждый диалог явно привязывается к одной области (`richi chat bind work` или `richi chat bind --current`). Глобальное переключение `richi use` никогда не перенаправляет уже привязанный чат.
- **Проверка репозитория**: `richi project check /path/to/repo --id atlas-billing` и флаг `--project-path` проверяют принадлежность каталога до операций с памятью, защищая worktree и вложенные клоны от записи не в тот проект.

Подробнее — в [docs/WORKSPACES.ru.md](docs/WORKSPACES.ru.md).

---

<a id="настройка-и-работа-агента"></a>
## Навигация по документации

Все руководства поддерживаются на **английском** и **русском** языках (`*.md` / `*.ru.md`) и проверяются автоматически в CI.

| Раздел | Документация |
|---|---|
| **Установка и CLI** | [Установка](docs/INSTALLATION.ru.md) · [Настройка агентов и офлайн-установка](docs/SETUP.ru.md) · [Справочник CLI](docs/CLI.ru.md) · [Рабочие области](docs/WORKSPACES.ru.md) · [Обновления](docs/UPDATES.ru.md) · [Миграция](docs/MIGRATION.ru.md) |
| **Сценарии и Хранилище** | [Сценарии и визуальные DAG](docs/SCENARIOS.ru.md) · [Хранилище артефактов и SQLite](docs/STORAGE.ru.md) · [Каталог инструментов](docs/TOOLS.ru.md) · [Скилл агента (`SKILL.ru.md`)](skills/richi/SKILL.ru.md) |
| **Бенчмарки и оценки** | [Семантический поиск](docs/SEMANTIC_RECALL_EVAL.ru.md) · [Компактный вывод](docs/COMPACT_OUTPUT.ru.md) · [Оценка сценариев агента](docs/AGENT_WORKFLOW_EVAL.ru.md) · [Поиск и рост хранилища](docs/RETRIEVAL_STORAGE_EVAL.ru.md) · [Запуск CLI](docs/CLI_STARTUP.ru.md) |
| **Разработка** | [Тестирование](docs/TESTING.ru.md) · [Релизы](docs/RELEASING.ru.md) · [Методика оценок](evals/README.ru.md) |

---

## Частые вопросы

<details>
<summary><strong>Почему не ограничиться <code>CLAUDE.md</code> или <code>AGENTS.md</code>?</strong></summary>

Статические файлы подгружаются целиком в каждом запросе, тихо устаревают при изменениях кода и смешивают инструкции с заметками. Richi изолирует `#rules` от найденных в памяти фактов, сверяет утверждения по точным байтам Git (SHA-256) и прогоняет проверяемые DAG-сценарии.

</details>

<details>
<summary><strong>Уходят ли мой код или память в облако?</strong></summary>

Нет. База SQLite, снимки Git и SHA-256 артефакты хранятся 100% локально. Richi не читает репозитории и чаты в фоне, а опциональный семантический поиск разрешает только локальный адрес (`127.0.0.1`).

</details>

<details>
<summary><strong>Не раздувает ли это контекстное окно агента?</strong></summary>

Нет. Richi использует раздельные гайды по операциям (`−26.1%` `o200k` / `−33.4%` `cl100k` токенов сценария), `--compact-json` (`−21.8%`), пакетный `discover` + `fetch` (`−27.1%` токенов, `−50%` вызовов), ограниченный вывод (`--max-chars`) и нативные агрегации `query`.

</details>

<details>
<summary><strong>Ничего не сломается при переключении между Claude Code, Codex, Cursor и Antigravity?</strong></summary>

Нет. Все четыре встроенных клиента (плюс 12 пресетов папок скиллов) работают с одной базой SQLite, артефактами, бэклогом и сценариями, а правила автоматически подбирают имена скиллов под конкретного агента.

</details>

<details>
<summary><strong>В чём подвох с лицензией?</strong></summary>

Индивидуальные разработчики пользуются Richi бесплатно на личном или рабочем ноутбуке — включая коммерческую разработку и облачных ИИ-агентов поверх личной базы. Платная лицензия нужна только для общих командных баз, централизованного IT-внедрения, командных CI/ботов/API или коммерческого хостинга/бандлинга.

</details>

---

## Лицензия

Richi распространяется по **Richi Source-Available License 3.0** (см. [LICENSE.md](LICENSE.md) и краткое пояснение в [LICENSING.ru.md](LICENSING.ru.md)).

- **Бесплатно для индивидуального использования**: на личных и рабочих устройствах, для коммерческой разработки, консалтинга и с облачными ИИ-агентами поверх вашей личной базы.
- **Коммерческая лицензия нужна** для общих баз на несколько пользователей, централизованной установки через IT, командных CI/ботов/API/MCP-мостов, а также коммерческого хостинга или включения в продукты.

Copyright © 2026 Richardas Kuchinskas.

---

## Участие

Сообщения об ошибках, идеи и pull request приветствуются. Перед отправкой PR ознакомьтесь с [CONTRIBUTING.ru.md](CONTRIBUTING.ru.md) (вклад кода требует согласия с условиями для контрибьюторов из этого файла).

---

## Автор и контакт

**Richardas Kuchinskas** — [Telegram `@hidanio`](https://t.me/hidanio) · [LinkedIn](https://www.linkedin.com/in/richardas-kuchinskas/)
