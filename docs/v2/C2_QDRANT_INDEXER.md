# C2.2.2. Индексатор эталонных документов

Индексатор запускается для одного проекта командой `python -m backend.retrieval.indexer --project-id <UUID>`. Он использует только подключение `c1_runtime` и существующий каталог неизменяемых оригиналов. Настройки для запуска читаются из окружения процесса. При старте проверяются роль PostgreSQL и версия Qdrant.

## Коллекции и данные

У проекта есть алиас `reference_chunks_<project_uuid_hex>_active` и неизменяемые поколения `reference_chunks_<project_uuid_hex>_g<manifest_hash>_<suffix>`. В каждом поколении один shard и два именованных вектора. `dense` имеет размерность настроенной embedding-модели и расстояние cosine. `bm25` хранит sparse-веса частоты терма и длины документа. IDF добавляет только Qdrant через `modifier: idf`.

Sparse BM25 поддерживает выбранный минимум Qdrant 1.16 и позволяет зафиксировать собственную токенизацию технических обозначений. Полнотекстовое BM25 в версиях Qdrant с поддержкой scoring вычисляет статистику и веса самостоятельно по текстовому индексу поля. Пилот использует один вариант BM25. Для sparse-поиска следующему этапу понадобятся словарь поколения и бинарные query-веса, без предварительного умножения на IDF. [Sparse-индекс Qdrant](https://qdrant.tech/documentation/manage-data/indexing/) · [Полнотекстовый BM25 Qdrant](https://qdrant.tech/documentation/search/text-search/full-text-search/)

Payload содержит `document_id`, `version_id`, `project_id`, `status`, `authority`, `scope`, `revision`, период действия, `policy_revision`, `eligibility_key=version_id:policy_revision`, `source_hash`, `chunk_id`, текст и XPath с диапазонами. Контекст секции и таблицы, ссылки на снимок, параметр и доказательство B1 сохраняются из chunk. `exact_terms` хранит исходный регистр технических токенов. Метаданные коллекции включают версию модели, размерность, версии парсера, чанкинга, токенизатора, конфигурации, лексикон и параметры BM25.

## Публикация и границы согласованности

1. PostgreSQL выбирает утверждённые версии с опубликованной действующей политикой, актуальной привязкой к проекту и хотя бы одним явным правилом ACL. Снимок B1 выбирается по правилам C1. `build_chunks()` проверяет SHA‑256 и размер оригинала.
2. При неизменном манифесте и полном наборе point ID активное поколение переиспользуется. Для нового манифеста создаётся отдельная коллекция. Загрузка ожидает подтверждения каждого пакета, затем проверяется точный набор point ID. Индексатор сверяет и пустые поколения, в том числе после отзыва всех документов.
3. Перед публикацией транзакционная advisory-блокировка PostgreSQL сериализует переключение для проекта. Под блокировкой индексатор проверяет исходный алиас и повторно читает полный допущенный набор с ревизиями из PostgreSQL. Расхождение требует нового прогона. Алиас переключается одной атомарной операцией Qdrant. [Алиасы Qdrant](https://qdrant.tech/documentation/manage-data/collections/#collection-aliases)
4. Сбой до переключения оставляет прежний алиас. Индексатор сохраняет предыдущие и незавершённые коллекции. При потере ответа на переключение он перечитывает алиас. Если Qdrant недоступен и подтвердить результат нельзя, состояние следует сверить повторным запуском.

Фиксация отзыва после последнего SQL-чтения, но до переключения алиаса всё ещё возможна. Advisory-блокировка защищает от других публикаций индексатора, а не от изменений политик. **Ни наличие точки, ни активный алиас не дают права на выдачу.** Будущий Retrieval API должен перепроверять кандидатов через `check_eligible_versions()` на первичном PostgreSQL с проверенной identity, запрошенной областью и точными парами `version_id + policy_revision`. Отзыв, зафиксированный до этой проверки, исключается независимо от Qdrant. Клиентам не следует предоставлять прямой доступ к Qdrant.

## Локальная проверка

В отдельном тестовом экземпляре Qdrant можно проверить REST-контракт с синтетическими векторами. Команда запускает отдельный контейнер без подключения существующих томов.

```powershell
docker run --pull=never --rm --name inspector-c222-qdrant --tmpfs /qdrant/storage `
  -p 127.0.0.1:16333:6333 qdrant/qdrant:v1.18.3
```

В другой сессии из корня проекта:

```powershell
$env:REFERENCE_QDRANT_TEST_URL = 'http://127.0.0.1:16333'
.\.venv312\Scripts\python.exe -m pytest -m external tests/integration/test_qdrant_index.py
```

Для проверки самого индексатора подготовьте отдельную PostgreSQL с миграциями до `head`, выдачей прав runtime и опубликованной тестовой версией. Нужен уже работающий endpoint, совместимый с OpenAI `/embeddings`, с явно выбранной моделью. URL для HTTP разрешены только на loopback. Удалённые сервисы требуют HTTPS. При необходимости задайте `REFERENCE_QDRANT_API_KEY` и `REFERENCE_EMBEDDING_API_KEY` в окружении процесса.

```powershell
$env:REFERENCE_DATABASE_URL = [System.Net.NetworkCredential]::new(
    '', (Read-Host 'DSN c1_runtime отдельной тестовой БД' -AsSecureString)
).Password
$env:REFERENCE_STORAGE_DIR = Read-Host 'Каталог оригиналов тестовой БД'
$env:REFERENCE_QDRANT_URL = 'http://127.0.0.1:16333'
$env:REFERENCE_EMBEDDING_URL = Read-Host 'Базовый URL готового embedding endpoint, включая /v1'
$env:REFERENCE_EMBEDDING_MODEL = Read-Host 'Идентификатор модели на endpoint'
$env:REFERENCE_EMBEDDING_VERSION = Read-Host 'Закреплённая ревизия модели'
$env:REFERENCE_EMBEDDING_DIMENSION = Read-Host 'Размерность модели'
$indexProjectId = Read-Host 'UUID тестового проекта'
.\.venv312\Scripts\python.exe -m backend.retrieval.indexer --project-id $indexProjectId
.\.venv312\Scripts\python.exe -m backend.retrieval.indexer --project-id $indexProjectId
```

При неизменных данных второй запуск вернёт прежнюю коллекцию и `changed=false`. После архивирования всех утверждённых версий следующий успешный запуск активирует пустую коллекцию. PostgreSQL-интеграцию можно прогнать отдельно командой `.\.venv312\Scripts\python.exe -m pytest -m external tests/integration/test_reference_postgres.py` с `C1_TEST_DATABASE_URL` для отдельной БД на `_test`.

Пилот держит проектный корпус и словарь в памяти и полностью пересобирает поколение при изменении манифеста. Он сохраняет предыдущие коллекции для диагностики и ручного управления сроком хранения. Ревизия модели задаётся оператором. Endpoint должен обслуживать эту ревизию. CLI не загружает модели и прерывает запуск при отсутствии конфигурации или некорректных dense-векторах.
