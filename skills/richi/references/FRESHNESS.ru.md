# Условный TTL и свежесть знаний

[English](FRESHNESS.md) | Русский

Richi оценивает свежесть карточек локально за 0 токенов LLM и хранит политики свежести, групповые правила, точечные оверрайды и кольцевой аудит-лог в таблице SQLite `metadata` (работает на схемах 1–8 без миграции, не затрагивает `tags[]` и индекс FTS).

`recall`, `brief` и `punisher` вычисляют свежесть детерминированно внутри read-only транзакции SQLite. Локальные проверки Git-дрейфа сравнивают привязанные якоря `source.git` (и разрешимые legacy-ссылки `git:<commit>:<path>`) с локальным `HEAD` без `checkout`, `fetch` и правок рабочей копии.

Когда срок проверки карточки истекает, исходные наблюдения остаются доступны. Если сценарий передаёт сводку `memory.brief` или `memory.recall` в шаг составления плана, в тексте отмечены сведения, которые нужно перепроверить. Карточки в `data.cards` шага brief содержат причины проверки. Шаг recall перечисляет такие записи в `data.recheck_refs`. Исторический результат относится к выборке и условиям исходного опыта. Перед использованием в плане выкладки проверь текущий источник.

## Автоматические классы и исключения

По умолчанию исключены из календарного старения:

- записи в статусе `knowledge_state = 'superseded'` (`class: superseded`);
- заметки трекера `tracker_items` с `role = 'todo'` (`class: tracker_todo`) и активные черновые задачи доски с `role = 'task'` (`class: tracker_task`);
- версионируемые сущности `artifact`, управляемые через `richi artifact put`, без явного оверрайда (`class: artifact`);
- завершённые исторические хроники (`kind` из `task`, `experiment`, `investigation` с `work_state` из `done`, `merged`, `released`) без `pending` `decision_card` и без явного оверрайда (`class: historical`);
- связи `graph_edges` и `relations` без явного оверрайда (`class: link`, проверяются на ошибки даты и явный Git-дрейф для `edge:<id>`).

Живые записи распределяются по четырём встроенным классам, если правило или оверрайд не задают явный режим:

| Класс | Режим по умолчанию | TTL по умолчанию | Опорная дата |
|---|---|---|---|
| `hypothesis_quarantine` | `calendar` | 14 дней | `verified_at`, иначе UTC `updated_at` |
| `code_git` | `git_only` | нет | `verified_at` (дрейф проверяется по байтам Git) |
| `external` | `calendar` | 90 дней | `verified_at` |
| `living_confirmed` | `calendar` | 180 дней | `verified_at` |

Календарный TTL считается истёкшим при `age_days >= ttl_days` (UTC). Закрепление `pinned` навсегда отключает календарное старение, но сохраняет сигнал `git_drift` при изменении привязанных файлов. Отсрочка (`snooze`) действует строго при `as_of < snooze_until`.

## Проверка свежести и Git-дрейфа

```sh
richi freshness status --project service-example
richi freshness status --project service-example --check-git
richi freshness show entry:decision:cache-policy --check-git
```

`richi freshness status` выводит сводку по корзинам и ограниченную по бюджету очередь карточек с их `expected_updated_at`. Флаг `--check-git` запускает ограниченный локальный скан Git-дрейфа против `HEAD` и обновляет приватный кэш `.freshness.json`. `richi freshness show` показывает полный расчёт, источник правила и проверки Git для одной ссылки `entry:`, `entity:` или `edge:`.

## Быстрые действия за одну команду

```sh
richi freshness confirm entry:fact:api-limits --expected-updated-at 2026-01-02T03:04:05.000000Z
richi freshness confirm entry:decision:cache-policy --expected-updated-at 2026-01-02T03:04:05.000000Z --reanchor-git --reason "Проверен косметический рефакторинг"
richi freshness set entry:decision:core-invariant --pin --reason "Архитектурный инвариант"
richi freshness set entry:note:draft-idea --snooze-days 30 --reason "Вернуться после релиза"
richi freshness set entry:decision:core-invariant --clear
richi freshness archive entry:note:stale-hypothesis --expected-updated-at 2026-01-02T03:04:05.000000Z --reason "Гипотеза неактуальна"
```

- `richi freshness confirm` обновляет `verified_at` на сегодняшнюю UTC-дату (или `--verified-at`) с проверкой `--expected-updated-at`, сохраняя историю, `reference`, `measurements`, `locator` и `decision_card`. Обычный `confirm` сверяет привязанные Git-якоря с локальным `HEAD` и отклоняет изменённые или удалённые файлы (`git_drift_requires_reanchor`, `file_deleted_in_head`). При `--reanchor-git` обязателен `--reason`, структурированные `source.git` обновляются по чистому коммиту (`HEAD` или `--rev`), а дрейфующие legacy-ссылки `git:<commit>:<path>` заменяются через `richi sources capture` и `put`.
- `richi freshness set` управляет точечным оверрайдом карточки (`--pin`, `--unpin`, `--mode`, `--ttl-days`, `--snooze-days`, `--snooze-until`, `--clear-snooze`, `--clear`). С `--also-confirm --expected-updated-at TIMESTAMP` в той же транзакции заполняет пустой `verified_at`.
- `richi freshness archive` переводит черновую внетрекерную `hypothesis` в `superseded`. Подтверждённые записи и элементы трекера отклоняются.

## Политики и групповые правила

Наследование идёт сверху вниз: точечный оверрайд → правило проекта → правило workspace → дефолты проекта → дефолты workspace → встроенные дефолты ядра.

```sh
richi freshness policy show --project service-example
richi freshness policy set --workspace --external-days 60 --hypothesis-days 14 --notify-threshold 5
richi freshness policy set --project service-example --code-git-mode git_and_calendar --code-git-days 120
richi freshness policy set --project service-example --clear-code-git-days
richi freshness policy reset --project service-example
richi freshness policy rule-add core-schemas --project service-example --mode pinned --path "src/schema*.sql" --kind decision --reason "Инварианты схемы хранения"
richi freshness policy rule-remove core-schemas --expected-updated-at 2026-01-02T03:04:05.000000Z
```

`richi freshness policy show` показывает действующие пороги, правила, оверрайды и неподдерживаемые строки будущих версий (`requires`). `richi freshness policy set`, `richi freshness policy reset`, `richi freshness policy rule-add` и `richi freshness policy rule-remove` пишут в `metadata` и фиксируют аудит в `freshness-log:`.

## Пакет для сервисного чата

```sh
richi freshness handoff --project service-example
richi freshness handoff --ref entry:decision:cache-policy --format json
```

`richi freshness handoff` формирует детерминированный пакет разбора (промпт или JSON) с точными ссылками, статистикой diff, `expected_updated_at` и командами `richi sources diff` для сервисного чата обслуживания знаний.

## Экран в карте и уведомления

Открой **Настройки → Обслуживание → Память и свежесть** (`#settings/punisher`) в `richi map`, чтобы разобрать очередь, посмотреть локальный diff, выполнить 1-клик действия, настроить политики TTL и проверить структурные находки Punisher. Просроченный TTL остаётся тихим в центре уведомлений до порога `notify_threshold` или Git-дрейфа у `decision`/`procedure`. При любом интервале фоновых проверок диска Санитайзер не запускает Git для проверки свежести знаний и не отправляет о ней системные уведомления. См. [Диагностика](DIAGNOSTICS.ru.md).
