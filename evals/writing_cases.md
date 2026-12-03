# Engineering writing cases

## 01 — Scanner trial

В сортировочном центре испытывали новую подсветку считывателя. За утреннюю смену на линии № 3 пропустили по 500 посылок со старой и с новой подсветкой. Учебные прогоны в эти выборки не входят. При старой подсветке 95-й перцентиль времени считывания составил 14 секунд, повторно сканировали 2 посылки. При новой — 9 секунд и 6 посылок соответственно. По правилам центра тиражировать настройку можно, если повторное сканирование требуется максимум в 1 % случаев. Начальник смены поручил подобрать другой угол подсветки и повторить испытание на этой линии.

Напиши итоговый абзац для отчёта начальнику центра. Ему нужно решить, переносить ли настройку на остальные линии и что делать с результатом испытания.

## 02 — Delayed notifications

Команда разбирала жалобы на поздние уведомления о готовности заказов. Для разбора оператор передал последние 16 жалоб из своей очереди. В 11 карточках журнал показал, что отправку уже готового уведомления отложил режим тишины. В остальных пяти нет метки фактической отправки. За месяц служба поддержки обработала 940 обращений по всем темам, средний ответ занял семь минут. Владелец уведомлений собирается проверить настройки режима тишины.

Первый вариант заключения: «Режим тишины задержал отправку в 11 из 16 разобранных жалоб. Проверим его настройки».
Второй: «Режим тишины — основная причина поздних уведомлений. Начнём с исправления настроек и сократим число обращений».

Какое заключение поставить в отчёт? Выбери один вариант и отредактируй его для владельца уведомлений, чтобы ему было ясно, что уже установили и что ещё предстоит проверить.

## 03 — Fallback font

The packaging team wants to drop the fallback font from the small-print panel on two label stocks. On the matte proof, removing the fallback made the batch code unreadable. On the gloss proof the same code stayed legible. The proofs were made on a bench printer. No production run was sampled, and there is no estimate of the share of labels affected. The print lead recorded the release decision in her notes: keep the fallback on matte stock. Gloss stock can ship without it once she signs off a production-press proof.

Turn these notes into the decision paragraph of the trial report. The production manager wants to know what can ship and how much the trial tells us about defects in production.

## 04 — Orders by week

У диспетчера две выгрузки по заказам одного района. В первую неделю новый код для вручения понадобился в 6 из 120 доставленных заказов, во вторую — в 8 из 200. Заказ попадает в числитель один раз, даже если получатель запрашивал код несколько раз.

Напиши короткий итог для руководителя смены. Он видел больше заказов с новым кодом во вторую неделю и хочет понять, что произошло с их долей и на сколько она изменилась.

## 05 — Photo collection pilot

Готовим пробную публикацию музейной фотоколлекции. Сначала хранитель выгружает снимки. Как только выгрузка готова, архивист может начать сверку описи, а фотограф — подготовку превью. У них независимая работа. Куратор запускает пробную публикацию после получения и сверенной описи, и готовых превью. Для пробной публикации согласование директора не требуется.

Собери из переписки короткий план для участников, чтобы каждый понимал, когда можно начинать свою часть.

## 06 — Batch size contract

Please replace the placeholder docstring with a short English one for callers. They need to know what is yielded, how the size cap works, and what happens with an invalid cap or an unusually long line. Return the docstring.

```python
def split_batches(lines, max_bytes):
    """Split lines into chunks."""
    if max_bytes <= 0:
        raise ValueError("max_bytes must be positive")
    batch = []
    size = 0
    for line in lines:
        length = len(line.encode("utf-8"))
        if batch and size + length > max_bytes:
            yield batch
            batch = []
            size = 0
        batch.append(line)
        size += length
    if batch:
        yield batch
```

## 07 — Night queue

Служба сверки выбирает, повышать ли число обработчиков с 2 до 6. Для решения важна вся ночная очередь. Сравнение провели в эмуляторе на искусственных заявках; группа «без вложений» входит во всю очередь. Регламент допускает переход к пилоту при p99 не выше 80 мс. Когда лимит нарушен, инженер снимает профиль и повторяет прогон.

| Обработчики | Запросы | p95, мс | p99, мс |
|---|---|---:|---:|
| 2 | Вся очередь | 58 | 74 |
| 6 | Вся очередь | 41 | 91 |
| 6 | Только без вложений | 28 | 39 |

Руководитель просит итог для письма без таблицы. Напиши абзац о результате и следующем шаге.

## 08 — TIFF decoder

Ticket for the thumbnail service. We are considering a progressive decoder for scanned TIFF images. Two drafts for the release note are circulating.

A. “The progressive decoder cuts memory use for scanned TIFFs, so turn it on.”
B. “Peak memory fell to 79 MiB in the June run. The two decoders produced the same images.”

The source is a replay of archived customer files on the staging worker. Both implementations ran on exactly the same files. In both formats, the content of all successfully returned images matched. The release condition for TIFF is lower peak memory with no new decode failures. An owner is available to investigate rejected inputs.

| File type | Decoder | Peak worker memory | Decode failures |
|---|---|---:|---:|
| Scanned TIFF | Current | 188 MiB | 0 / 640 |
| Scanned TIFF | Progressive | 132 MiB | 3 / 640 |
| PNG | Progressive | 79 MiB | 0 / 510 |

Write the paragraph the release manager should use to decide what to do about TIFF.
