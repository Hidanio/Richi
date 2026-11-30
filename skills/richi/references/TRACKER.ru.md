# Проектные to-do и бэклог

[English](TRACKER.md) | Русский

Мысль можно сохранить, как только она появилась. Когда понятен ожидаемый результат, её можно оформить в задачу проекта. В общем бэклоге и внутри проекта у задачи один ID.

## Записать мысль

После проверки workspace и репозитория по инструкции навыка укажите зарегистрированный ID проекта и путь к нему. Достаточно одной строки. Если мысль возникла при работе над конкретной задачей или пользователь указал источник, передайте существующую ссылку на узел графа либо HTTP(S) URL.

```sh
richi --project-path /work/demo tracker capture "Сохранять отчёты замеров" --project demo --request-id capture-demo-1
richi --project-path /work/demo tracker capture "Сравнить память между прогонами" --project demo --source entry:task:EXAMPLE-17 --request-id capture-demo-2
richi --project-path /work/demo tracker list --view todos --project demo
```

Для каждого нового действия выберите отдельный идентификатор запроса и сохраните его до отправки. Если ответ потерян, повторите команду с **тем же идентификатором и аргументами**. Изменение аргументов при прежнем ключе вызовет ошибку. В следующих командах используйте реальные ID из ответа на создание или из списка. Ниже `todo:example` обозначает такой ID.

## Разобрать to-do

Мысль можно отложить и позже вернуть в открытый список. Её ID и источник сохраняются.

```sh
richi --project-path /work/demo tracker defer todo:example --project demo --request-id defer-demo-1
richi --project-path /work/demo tracker list --view deferred --project demo
richi --project-path /work/demo tracker restore todo:example --project demo --request-id restore-demo-1
```

Когда пользователь хочет оформить задачу, поищите в проекте уже заведённую. Если она подходит, привяжите её по точному ID. Для новой задачи сформулируйте ожидаемый результат. Для одного to-do выберите один из двух вариантов оформления.

```sh
richi --project-path /work/demo tracker list --project demo --view tasks --query замер
richi --project-path /work/demo tracker promote todo:example --project demo --task-id task:EXAMPLE-17 --request-id link-demo-1
richi --project-path /work/demo tracker promote todo:example --project demo --outcome "Открыть сохранённый отчёт из другого чата" --request-id promote-demo-1
richi --project-path /work/demo tracker list --project demo --view promoted
richi --project-path /work/demo tracker list --project demo --view promoted --task-id task:EXAMPLE-17
```

Новая задача указывает на исходное to-do связью `originated_from`. При выборе существующей задачи to-do получает ссылку `linked_to_task` на эту карточку. Её первоначальное происхождение и рабочее состояние сохраняются. По ID задачи можно открыть полную карточку и историю. Если результат уже понятен, создайте задачу сразу в бэклоге, указав название и ожидаемый результат.

```sh
richi --project-path /work/demo tracker add "Замерить память индекса" --project demo --outcome "Приложить отчёт с пиком памяти на тестовом корпусе" --request-id add-demo-1
richi --project-path /work/demo entry get task:EXAMPLE-17 --history
```

## Работать с доской

Доска доступна на схеме 5. В проекте три колонки — «Запланировано», «В работе» и «Завершено». Виды проекта и рабочего пространства показывают один ID задачи, одного исполнителя и одну ревизию доски, в том числе у задачи нескольких проектов. Запланированная задача остаётся видна в бэклоге как выбранная. Этап доски описывает исполнение назначения. Техническое состояние задачи отдельно отражает реализацию, слияние или выпуск.

```sh
richi --project-path /work/demo tracker plan task:EXAMPLE-17 --project demo --request-id plan-demo-1
richi --project-path /work/demo tracker list --view planned --project demo
richi --project-path /work/demo tracker claim task:EXAMPLE-17 --project demo --revision 1 --request-id claim-demo-1
richi --project-path /work/demo tracker list --view in_progress --project demo
```

Подставьте фактическую ревизию задачи из списка. Лаунчер передаёт идентификатор привязанного чата при каждом вызове. На доске виден исполнитель `chat:<ID чата>`, а при работе человека из обычного терминала или редактируемой карты — `human:local`. При успешном захвате команда возвращает закрытый `claim_id` и новую ревизию. Сохраните их вместе с первоначальным ключом запроса для этого назначения. В общедоступной строке доски отображаются исполнитель и ревизия.

Чтобы завершить задачу, укажите фактический результат. Чтобы уступить задачу другому исполнителю, верните её в «Запланировано». Ниже два варианта действия с одним назначением. Подставьте закрытый ID и ревизию из его квитанции.

```sh
richi --project-path /work/demo tracker finish task:EXAMPLE-17 --project demo --revision 2 --claim-id CLAIM_ID --result "Приложен отчёт о пике памяти" --request-id finish-demo-1
richi --project-path /work/demo tracker release task:EXAMPLE-17 --project demo --revision 2 --claim-id CLAIM_ID --request-id release-demo-1
richi --project-path /work/demo tracker list --view done --project demo
```

Если ответ потерялся, повторите исходную команду с прежними аргументами и ключом запроса. Квитанция описывает результат на момент этой операции. Перед продолжением перечитайте текущее состояние доски. Если задачу уже передали новому исполнителю, прежнее назначение завершено. Когда агент недоступен, человек может сверить текущую ревизию и явно вернуть задачу в «Запланировано». Старый захват утратит силу, а в истории задачи появится событие возврата.

```sh
richi --project-path /work/demo tracker requeue task:EXAMPLE-17 --project demo --revision 2 --request-id recover-demo-1
```

## Найти задачу или мысль

Чтобы восстановить порядок событий в новом чате, откройте историю трекера по ID задачи или to-do. Свежие события идут первыми, у каждого указаны время записи, действие и результат. В истории задачи также видны действия над связанными мыслями с момента их создания. В квитанции оформления указаны оба ID. Чтобы проследить одну мысль, откройте историю её to-do. У существующей задачи история трекера может быть пустой. Повтор команды с тем же ключом сохраняет исходное время и появляется в истории один раз.

```sh
richi --project-path /work/demo tracker history task:EXAMPLE-17 --project demo
richi --project-path /work/demo tracker history todo:example --project demo --limit 25
```

Бэклог проекта включает задачи трекера, ожидающие отбора или уже запланированные. В представление `tasks` входят и существующие задачи проекта на любом этапе, а в `all` также видны проектные мысли. По умолчанию выводятся открытые мысли (`todos`). Выберите проект, чтобы ограничить поиск его данными. При проверке пути репозитория чтение по умолчанию использует этот проект. Для поиска по всему текущему workspace опустите и путь, и проект. Открытая мысль или запланированная задача находится по ID при любом состоянии знания.

```sh
richi --project-path /work/demo tracker list --project demo --view backlog --limit 25
richi tracker list --view backlog
richi tracker list --view all --query замер --limit 25 --offset 0
```

Если `has_more` истинно, для следующей страницы передайте выданный `next_offset`. Каждая страница содержит текущие данные. При одновременных изменениях карточки могут перемещаться между страницами. Задача в бэклоге описывает намерение. Проверяя, что действительно было сделано, откройте её источники и результаты. [Карточки записей](ENTRY_WRITE.ru.md) · [Выбор workspace](WORKSPACES.ru.md)
