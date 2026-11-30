# Артефакты workspace

[English](ARTIFACTS.md) | Русский

Работайте установленным CLI в привязанном workspace. Дерево команд открывает `richi help artifact`. Опубликовать можно отдельный файл или каталог обычных файлов. Для отчёта укажите точный JSON замера через `--uses report.md FILE_URI`. Комплект может выбрать стартовый файл через `--entry-path`. Адрес содержит UUID workspace и UUID конкретной публикации. Копируйте адреса из квитанции. В примерах приведены вымышленные значения.

```sh
richi artifact put ./report.md --id demo --base 0 --type report --title Report --project service-example --request-id trial1
richi artifact receipt trial1
richi artifact link demo --project service-example
richi artifact list --project service-example
richi artifact show richi://artifact/a22c0000-0000-4000-8000-000000000001/demo/versions/47b83ce9-b808-4b31-adce-a88e299da2e2 --section files
richi artifact cat richi://artifact/a22c0000-0000-4000-8000-000000000001/demo/versions/47b83ce9-b808-4b31-adce-a88e299da2e2/report.md
richi artifact export richi://artifact/a22c0000-0000-4000-8000-000000000001/demo/versions/47b83ce9-b808-4b31-adce-a88e299da2e2/report.md ./report-copy.md
richi artifact verify richi://artifact/a22c0000-0000-4000-8000-000000000001/demo/versions/47b83ce9-b808-4b31-adce-a88e299da2e2
richi artifact backup --output ./richi-bundle
richi artifact restore ./richi-bundle
```

Для первой версии передайте `--base 0`. Для обновления используйте version_uid из предыдущей квитанции, тот же ID артефакта и новый ключ запроса. При повторе передайте исходный ключ и те же файлы. Если исходных файлов уже нет, прочитайте квитанцию. Публикация с задачей фиксирует, какую версию она произвела. Другая задача может использовать эту версию. Отбор по проекту действует также при чтении квитанции и файла. Экспорт по URI версии создаёт новый каталог, а по URI файла сохраняет его байты.

Если имя файла начинается с дефиса, передайте `--uses ./-report.md FILE_URI`. В манифесте сохранится имя `-report.md`. Для версии с привязкой к измеренному Git-коммиту команда `artifact show` и строки истории `--section versions` возвращают проект `repo_project` и полный идентификатор `commit_oid`.

## Восстановление

При переносе в другой домашний каталог измените также внешний ключ записи в JSON. Для workspace с конфигурацией замените `config:/old/profile/config.json` на `config:/new/profile/config.json`, подставив абсолютный путь к восстановленному конфигу. При прямом выборе БД замените `database:/old/data/memory.sqlite3` на `database:/new/data/memory.sqlite3` с абсолютным путём к целевой БД. В той же записи обновите `database` и `data_dir` согласно новой конфигурации. Сохраните исходный `uuid`, состояние `active` и записи остальных workspace. При переименовании удалите старый ключ. Выполняйте перенос при остановленном Richi.

Для обновления схемы явно выполните migrate. Команда резервного копирования артефактов включает основную БД workspace, все достижимые версии объектов, локальные Git-снимки и манифест. Отдельно сохраните конфигурацию workspace и приватный файл регистрации `artifact-stores.json` рядом с `workspaces.json`. Для переноса в чистый профиль офлайн восстановите конфигурацию и соответствующую запись с исходным UUID. Сопоставьте поля database и data_dir с новыми пустыми путями. Права файлов регистрации и конфигурации — 0600. Для каждого UUID допустима одна регистрация. Восстановление проверяет отсутствие целевой БД и вспомогательных файлов SQLite. Повтор с тем же комплектом завершает прерванную операцию. Из терминала владелец может передать `--resume-pending ATTEMPT_UUID` после установки или `--abort-pending ATTEMPT_UUID` до неё. После восстановления прочитайте исторический файл по его URI и обычную запись памяти.

Если первая миграция прервалась и исходный файл заменён копией старой схемы, воспользуйтесь [процедурой владельца для незавершённой регистрации](../../../docs/UPDATES.ru.md#pending-legacy-copy).
