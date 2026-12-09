# C1. Реестр эталонных документов

База C1 — `cda989b`, принятый B1. Ветка — `feature/v2-c1`. При заданном `REFERENCE_DATABASE_URL` FastAPI подключает отдельный реестр. PostgreSQL хранит метаданные и историю, а оригиналы лежат в управляемом каталоге. Реестр использует существующий B1, а MLflow продолжает работать с SQLite. C1.1 закрывает все операции реестра без проверенной identity, разделяет роли БД и добавляет автоматические миграции в профиль `references`.

## Модель хранения

```mermaid
erDiagram
    REFERENCE_DOCUMENTS ||--o{ REFERENCE_VERSIONS : has
    REFERENCE_VERSIONS ||--o{ REFERENCE_EXTRACTIONS : has
    REFERENCE_VERSIONS ||--o{ REFERENCE_PARAMETERS : owns
    REFERENCE_EXTRACTIONS ||--o{ REFERENCE_PARAMETERS : contains
    REFERENCE_PARAMETERS ||--|| REFERENCE_EVIDENCE : proves
    REFERENCE_VERSIONS ||--o{ REFERENCE_LIFECYCLE_EVENTS : records
```

| Таблица | Данные и ограничения |
|---|---|
| `reference_documents` | UUID логического документа, название, тип, внешнее обозначение, даты создания и обновления |
| `reference_versions` | UUID версии, документ, уникальный номер в рамках документа, SHA-256, ключ файла, имя и размер оригинала, даты и субъекты изменения статуса. Частичный уникальный индекс ограничивает число действующих версий одним на документ |
| `reference_extractions` | UUID снимка, версия, идемпотентный `request_id`, результат, провайдер и модель, версии промпта, экстрактора и схемы, настройки и коды ошибок |
| `reference_parameters` | UUID, порядок, версия и снимок, исходное и нормализованное значения, единица, ограничение, подтверждение и флаг неоднозначности. Составной FK связывает параметр со снимком именно этой версии |
| `reference_evidence` | Одно доказательство на параметр с XPath, короткой ссылкой, XPath ячейки названия, точной цитатой, символьными границами, статусом grounding и происхождением цитаты |
| `reference_lifecycle_events` | События утверждения и архивации с версией, временем и субъектом. Событие фиксируется в той же транзакции, что и переход |

Нормализованные значения хранятся в JSONB в формате B1. Числа и границы диапазонов остаются каноническими десятичными строками, включая дробные значения. Запись оригинала представлена ссылкой внутри версии. Текст всего DOCX и сырой ответ LLM в БД не копируются. Сведения об извлечении хранятся на уровне снимка и доступны параметрам по FK.

### Оригиналы и миграции

Сервис проверяет загрузку существующим валидатором DOCX. Ключ файла строится из SHA-256, полученного сервером. Временный файл записывается и синхронизируется до публикации через hard link без замены целевого файла. При повторном сохранении проверяются существующие размер и хеш. При чтении и утверждении также проверяются размер и SHA-256. Ключи и пути из HTTP-запросов не используются. Каталог рассчитан на доверенного оператора, права ОС должны исключать стороннюю запись.

Файл публикуется до коммита метаданных. При сбое хранилища транзакция БД откатывается. При сбое после публикации возможен файл без ссылки в БД. Повтор загрузки с тем же хешем переиспользует проверенный файл. Автоматическое удаление исключено из горячего пути, поскольку тот же хеш могут использовать другие версии. Допустима сверка невостребованных файлов при остановленной записи и с резервной копией. Резервное копирование должно охватывать PostgreSQL и каталог оригиналов.

Миграция `0001_reference_registry` создаёт таблицы, ключи, частичный индекс и триггеры. Миграция `0002_audit_owner` переводит триггер смены статуса в `SECURITY DEFINER` с фиксированным `search_path` и отзываемым публичным доступом к функции. Триггер пишет аудит от имени владельца. Alembic использует отдельную таблицу `reference_schema_revision`. Повторный `upgrade head` оставляет схему в той же ревизии. [Частичные индексы PostgreSQL](https://www.postgresql.org/docs/16/sql-createindex.html), [настройка функции PostgreSQL](https://www.postgresql.org/docs/16/sql-alterfunction.html)

## Жизненный цикл

1. Создание логического документа отделено от загрузки. Логические метаданные можно изменить. Удаление разрешено до появления версий.
2. Загрузка создаёт `draft`. Повтор той же версии с тем же SHA-256 возвращает существующую запись. Другой файл под тем же номером даёт 409.
3. Извлечение запускается отдельной операцией на черновике. Используются Docling + OOXML, `b1-technical-v3`, `source_ref` и JSON Schema для Ollama по умолчанию. Для vLLM применим обычный JSON. Сохраняются только поля B1 со статусом `verified` и проверенным срезом источника. `request_id` позволяет повторно получить тот же снимок. Новый UUID создаёт новую попытку. Неудачная попытка остаётся доступной по ID и не вытесняет пригодный снимок. По умолчанию выбирается последний `completed`, при его отсутствии — последний `partial` с подтверждёнными полями.
4. Явное утверждение требует проверенной identity с правом управления и ожидаемого UUID текущей версии. Для первого утверждения передаётся `null`. При смене действующей версии предыдущая архивируется в той же транзакции. Блокировка логического документа и проверка ожидаемого UUID переводят конкурирующую устаревшую операцию в 409. Утверждение возможно с одним оригиналом. В таком случае выдача характеристик вернёт 404 до появления новой редакции с извлечением.
5. Утверждённая и архивная версии сохраняют оригинал и историю. PostgreSQL блокирует изменение метаданных оригинала, удаление версии, редактирование снимков и добавление результатов после перехода из `draft`. Архивация утверждённой версии снимает её с выдачи `current` и сохраняет историю. Явная повторная архивация и повтор утверждения текущей версии возвращают существующий результат.

## API

Префикс — `/reference-documents`. Переменные `{doc}` и `{ver}` обозначают UUID документа и версии.

| Метод и путь | Назначение |
|---|---|
| `POST /`, `GET /` | Создать документ (201), список с пагинацией (200). Для корня API используйте путь без завершающего слеша |
| `GET /{doc}`, `PUT /{doc}`, `DELETE /{doc}` | Получить и заменить логические метаданные (200), удалить документ без версий (204) |
| `POST /{doc}/versions`, `GET /{doc}/versions` | Multipart-загрузка `file` и `version_number` (201, при повторе 200), список версий (200) |
| `GET /{doc}/current`, `GET /versions/{ver}` | Действующая версия и метаданные версии (200) |
| `GET /versions/{ver}/original` | Скачивание с проверкой SHA-256 (200) |
| `POST /versions/{ver}/extractions` | Явный синхронный запуск B1 или получение результата повтора (200) |
| `GET /versions/{ver}/parameters?extraction_id={id}` | Снимок и параметры с доказательствами (200). Параметр запроса опционален |
| `POST /versions/{ver}/approve`, `POST /versions/{ver}/archive` | Смена статуса (200), требует проверенной identity |

Недопустимый символ в имени файла даёт 400, отсутствие identity — 401, недостаточные права — 403, отсутствие записи — 404, конфликт версии или состояния — 409, нарушение схемы или структуры DOCX — 422. Неподдерживаемый тип файла даёт 415, превышение лимита — 413, потеря целостности или ошибка БД — 500. Встроенный `verified_identity` возвращает отсутствие identity. Сетевой адрес, заголовки и поля HTTP сами по себе не предоставляют доступа. `GET` требует `may_read_references`, создание, загрузка, удаление, изменение, extraction и переходы статусов требуют `may_manage_references`. Права независимы. Внешняя интеграция может заменить зависимость `verified_identity` в приложении и вернуть `Identity` только после проверки credentials, субъекта и прав. Тесты внедряют identity через FastAPI dependency overrides. В production механизм проверки остаётся отдельной интеграцией.

С C3.2.4 этот HTTP-интерфейс обслуживает глобальных операторов с доверенной идентичностью без области организации. Доступ пользователей организаций к эталонам проходит через проектные проверки C2/C3. [Границы доступа C3.2.4](C3_POSTGRES_SECURITY.md)

### Границы пилота

Реестр по умолчанию выключен. Compose публикует отдельный C1 API на loopback. Права по проектам остаются отдельной работой. Операция B1 синхронная и выполняется за пределами транзакции БД. Конкурентный повтор может вызвать модель дважды, но фиксируется один снимок для одного `request_id`. Оригиналы рассчитаны на файловую систему с hard links. Интерфейс `OriginalStorage` позволяет заменить реализацию объектным хранилищем. RAG, Qdrant и фоновые очереди остаются за пределами C1.

## Роли PostgreSQL

| Роль | Назначение и доступ |
|---|---|
| `POSTGRES_USER` | Bootstrap отдельной БД C1. DSN используется одноразово оператором. |
| `c1_migrator` | Владелец схемы `public` выделенной БД, таблиц, функций, последовательности аудита и ревизии Alembic. Сервис миграций подключается этой ролью. |
| `c1_runtime` | `CONNECT`, `USAGE` схемы, чтение рабочих таблиц и разрешённые вставки. `UPDATE` ограничен логическими метаданными и переходами версии. `DELETE` возможен только для логического документа, связанным версиям перед удалением мешает FK. |

Bootstrap создаёт роли без SUPERUSER, CREATEDB, CREATEROLE, REPLICATION, BYPASSRLS и членства в других ролях. Он отзываёт `CREATE` и `TEMP` runtime в выделенной БД, включая публичные права, и передаёт мигратору существующие объекты C1 в `public`. Сервис миграций применяет именованные гранты на имеющиеся объекты после каждого `upgrade head`. У runtime нет прямой записи аудита, доступа к его последовательности, `TRUNCATE`, права создавать триггеры или изменять снимки, параметры и доказательства. Триггер аудита работает с правами мигратора. Проверка при старте отклоняет неправильную роль, членство, расширенные права и незавершённую настройку схемы.

Переменные C1 отфильтровываются при построении окружения подпроцессов проверки DOCX, LLM-анализа и LibreOffice. DSN удалён из сериализованных настроек. Сетевой доступ и резервное копирование БД контролирует оператор. Каталог оригиналов и БД C1 следует держать отдельно от других сервисов. [Права PostgreSQL и PUBLIC](https://www.postgresql.org/docs/16/sql-revoke.html)

## Запуск Compose

Цепочка `reference-db → migrations → references-api` входит только в профиль `references`. Мигратор ждёт TCP healthcheck PostgreSQL, запускает Alembic, выдаёт runtime-права и завершается. API ждёт его успешного выхода и подключается своей ролью. Контейнер API получает только runtime DSN. Базовые API, Streamlit, MLflow и vLLM используют прежний стек. Оригиналы хранятся в отдельном named volume, БД сохраняет прежний `reference_db_data`. Target `migrations` содержит зависимости и код для Alembic и настройки ролей. Target `references` содержит драйвер PostgreSQL и зависимости B1, включая Docling для извлечения из DOCX. Эти образы можно собрать по отдельности. [Порядок запуска Compose](https://docs.docker.com/compose/how-tos/startup-order/)

## Ручная приёмка из Git Bash

Из корня репозитория подготовьте Python 3.12:

```bash
py -3.12 -m venv .venv-c1
C1_PY=./.venv-c1/Scripts/python.exe
"$C1_PY" -m pip install --require-hashes -r requirements.txt
"$C1_PY" -m pip install -c requirements.in -r requirements-c1.txt -r requirements-b1.txt
"$C1_PY" -m pip check
```

Первичную настройку ролей выполните один раз на выделенной БД. При существующем томе используйте его текущий bootstrap-пароль и выполните операцию в окне без записей C1. Команда `prepare` меняет пароли только двух ролей C1 на введённые значения и передаёт владельцу уже существующие таблицы C1. Если оригиналы ранее хранились на хосте, перед переключением сохраните прежний каталог через локальный Compose override с bind mount в `/app/results/reference-originals` либо перенесите его в новый том с правами записи пользователя API. Метаданные сами по себе файлы не переносят.

```bash
export REFERENCE_DB_USER=inspector_refs REFERENCE_DB_NAME=inspector_refs REFERENCE_DB_PORT=15432
read -rs -p "Пароль bootstrap PostgreSQL: " REFERENCE_DB_PASSWORD; printf '\n'
read -rs -p "Пароль c1_migrator: " REFERENCE_MIGRATOR_PASSWORD; printf '\n'
read -rs -p "Пароль c1_runtime: " REFERENCE_RUNTIME_PASSWORD; printf '\n'
export REFERENCE_DB_PASSWORD REFERENCE_MIGRATOR_PASSWORD REFERENCE_RUNTIME_PASSWORD
c1_dsn() {
  "$C1_PY" -c 'import os,sys; from sqlalchemy.engine import URL; user,key,host,port,db=sys.argv[1:]; print(URL.create("postgresql+psycopg", username=user, password=os.environ[key], host=host, port=int(port), database=db).render_as_string(hide_password=False))' "$@"
}
REFERENCE_BOOTSTRAP_DATABASE_URL=$(c1_dsn "$REFERENCE_DB_USER" REFERENCE_DB_PASSWORD reference-db 5432 "$REFERENCE_DB_NAME")
REFERENCE_MIGRATION_DATABASE_URL=$(c1_dsn c1_migrator REFERENCE_MIGRATOR_PASSWORD reference-db 5432 "$REFERENCE_DB_NAME")
REFERENCE_DATABASE_URL=$(c1_dsn c1_runtime REFERENCE_RUNTIME_PASSWORD reference-db 5432 "$REFERENCE_DB_NAME")
export REFERENCE_BOOTSTRAP_DATABASE_URL REFERENCE_MIGRATION_DATABASE_URL REFERENCE_DATABASE_URL
unset REFERENCE_MIGRATOR_PASSWORD REFERENCE_RUNTIME_PASSWORD

docker compose --progress plain --profile references build migrations
docker compose --profile references up -d --wait --no-build reference-db
docker compose --profile references run --rm --no-deps \
  -e REFERENCE_BOOTSTRAP_DATABASE_URL -e REFERENCE_MIGRATION_DATABASE_URL -e REFERENCE_DATABASE_URL \
  migrations python -m backend.references.roles prepare
unset REFERENCE_BOOTSTRAP_DATABASE_URL

# Отдельная сборка API с Docling и официальными CPU-колёсами PyTorch.
docker compose --progress plain --profile references build references-api
docker run --rm --pull=never --network none document-ai-inspector:c1 python -m pip check
docker run --rm --pull=never --network none -e HF_HUB_OFFLINE=1 document-ai-inspector:c1 \
  python -m pytest -m external tests/integration/test_b1_extraction.py::test_b1_docling_real_conversion
docker compose --profile references up -d --no-build references-api
docker compose --profile references ps -a reference-db migrations references-api
curl -fsS http://127.0.0.1:18001/health
```

Ожидаются здоровая БД, выход `migrations` с кодом 0 и здоровый API. При отказе миграции сначала проверьте наличие созданных ролей и DSN на `reference-db:5432`, затем повторите сервис. Ручной повтор Alembic и выдача грантов доступны отдельно:

```bash
docker compose --profile references run --rm migrations
docker compose --profile references run --rm migrations
docker compose --profile references run --rm migrations \
  python -m alembic -c backend/references/alembic.ini current
```

Ожидается `0002_audit_owner (head)`. Через узел можно запустить Alembic тем же способом, подставив в `REFERENCE_DATABASE_URL` DSN мигратора с `127.0.0.1:15432`, затем выполнить `python -m backend.references.roles grant-runtime` с тем же DSN.

Проверьте обязательную авторизацию и фактическую роль API:

```bash
C1_API=http://127.0.0.1:18001/reference-documents
curl -sS -o /dev/null -w '%{http_code}\n' "$C1_API"
curl -sS -o /dev/null -w '%{http_code}\n' "$C1_API" -H 'Content-Type: application/json' \
  -d '{"title":"Synthetic controller","document_type":"specification"}'
curl -sS -o /dev/null -w '%{http_code}\n' \
  "$C1_API/versions/00000000-0000-0000-0000-000000000001/original"
docker compose --profile references exec -T references-api python -c \
  'import os; from backend.references.database import create_registry_engine,verify_runtime_role; e=create_registry_engine(os.environ["REFERENCE_DATABASE_URL"],role="c1_runtime"); verify_runtime_role(e); print("Runtime privileges OK"); e.dispose()'
```

Ожидаются три ответа `401` и `Runtime privileges OK`. Доверенную identity для успешных HTTP-операций предоставляют PostgreSQL integration tests.

Для проверки сохранности запишите синтетический маркер операторской командой с runtime-ролью, перезапустите оба сервиса и прочитайте его снова. Команда использует разрешённое DML, а не HTTP-заглушку авторизации.

```bash
C1_MARKER=$("$C1_PY" -c 'from uuid import uuid4; print(uuid4())')
docker compose --profile references exec -T -e C1_MARKER="$C1_MARKER" references-api python -c \
  'import os; from uuid import UUID; from sqlalchemy import text; from backend.references.database import create_registry_engine; e=create_registry_engine(os.environ["REFERENCE_DATABASE_URL"]); c=e.connect(); c.execute(text("INSERT INTO reference_documents (id,title,document_type) VALUES (:id,:title,:kind)"),dict(id=UUID(os.environ["C1_MARKER"]),title="Synthetic restart marker",kind="fixture")); c.commit(); c.close(); e.dispose()'
docker compose --profile references restart reference-db
docker compose --profile references up -d --wait reference-db
docker compose --profile references restart references-api
docker compose --profile references up -d --wait references-api
docker compose --profile references exec -T -e C1_MARKER="$C1_MARKER" references-api python -c \
  'import os; from uuid import UUID; from sqlalchemy import text; from backend.references.database import create_registry_engine; e=create_registry_engine(os.environ["REFERENCE_DATABASE_URL"]); c=e.connect(); assert c.scalar(text("SELECT title FROM reference_documents WHERE id=:id"),dict(id=UUID(os.environ["C1_MARKER"])))=="Synthetic restart marker"; c.close(); e.dispose(); print("Persistence OK")'
```

Создайте тестовую БД один раз. Тесты требуют имя с суффиксом `_test` и используют временную схему и роли мигратора и приложения. Временные объекты удаляются в пределах этой тестовой БД. Административный DSN нужен фикстуре только для подготовки и очистки.

```bash
docker compose --profile references exec -T reference-db sh -ec 'createdb -U "$POSTGRES_USER" inspector_refs_test'
C1_TEST_DATABASE_URL=$(c1_dsn "$REFERENCE_DB_USER" REFERENCE_DB_PASSWORD 127.0.0.1 "$REFERENCE_DB_PORT" inspector_refs_test)
export C1_TEST_DATABASE_URL
REFERENCE_DATABASE_URL= "$C1_PY" -m pytest -q -o addopts= tests/integration/test_reference_postgres.py
REFERENCE_DATABASE_URL= "$C1_PY" -m pytest -v -m "not external" \
  --cov=backend --cov-report=term-missing --cov-fail-under=80
```

Адресная регрессия C1.1 и существующих DOCX/B1-маршрутов дала `67 passed, 1 deselected`. Восемь PostgreSQL-тестов собраны. Проверены offline SQL, синтаксис Python, структура Compose и команды Git Bash. Критерии ручной приёмки — 8 PostgreSQL-тестов без пропусков, повтор Alembic, отказ в DDL и редактировании утверждённых характеристик от runtime-роли, корректные гонки и rollback, `Persistence OK` после перезапуска и проход порога покрытия CI. Docker build, старт контейнеров, соединение с реальным PostgreSQL и полный pytest выполняются оператором.
