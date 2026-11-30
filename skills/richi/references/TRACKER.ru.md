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
