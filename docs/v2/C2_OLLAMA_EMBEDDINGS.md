# C2.3.2. Локальные embeddings Ollama

Индексатор и Retrieval API используют одну конфигурацию провайдера. Для Nomic выберите `REFERENCE_EMBEDDING_PROVIDER=ollama`. Адаптер проверяет полный digest установленного тега через `GET /api/tags` до и после каждого батча. `POST /api/show` подтверждает назначение модели, размерность и верхнюю границу контекста. Базовый URL Ollama указывается без `/v1`.

| Параметр | Проверенная локальная конфигурация |
|---|---|
| Ollama | `0.40.19` |
| Модель | `nomic-embed-text:latest` |
| Digest из `/api/tags` | `0a109f422b47e3a30ba2b10eca18548e944e8a23073ee3f3e947efcf3c45e59f` |
| Вектор и метрика | 768 чисел, Cosine |
| Endpoint | `POST http://127.0.0.1:11434/api/embed` |
| Параметры запроса | `truncate: false`, `options.num_ctx: 2048`, пакет до 32 документов |
| Префиксы Nomic | `search_document: ` для фрагмента, `search_query: ` для запроса |

Ollama `/v1/embeddings` вернул совместимую структуру `data[].embedding`, правильное имя модели и индексы. В локальной проверке ввод из 306 токенов с `options.num_ctx=128` и `truncate=false` через этот endpoint получил 200. Нативный `/api/embed` отклонил тот же ввод с 400. Поэтому для Ollama используется нативный API. [OpenAI-совместимость Ollama](https://docs.ollama.com/api/openai-compatibility) · [Нативный API embeddings](https://docs.ollama.com/api/embed) · [Префиксы Nomic](https://huggingface.co/nomic-ai/nomic-embed-text-v1.5)

Контекст 2048 выбран по метаданным установленного `nomic-bert.context_length`. Настройка `num_ctx=8192` в параметрах тега оставлена на стороне Ollama, а адаптер явно передаёт 2048. Тестовый фрагмент на максимальные 1200 символов с девятью уровнями заголовков дал 2649 символов входа и 1835 токенов по счётчику Ollama. Алгоритм не предполагает универсального соответствия символов токенам. Слишком длинный ввод прерывает индексацию до публикации алиаса или даёт 422 в Dense/Hybrid API. Повтора с усечением нет.

Действующие поколения связываются с полным digest, именем, URL, размерностью и политикой контекста и префиксов. При смене любого из этих параметров заново запустите индексатор. Генерация нового манифеста также проверяет контрольные векторы. Существующий generic OpenAI-совместимый режим сохраняется, для него лимиты ввода задаёт сам поставщик.

## Повтор сквозной проверки

Проверка использует синтетические DOCX с IP67, M12×1,5, 24 V, 24 N·m, A‑010/2 и ГОСТ 29322‑2014. Тест создаёт собственную схему PostgreSQL, утверждает документы и публикует политики. Затем он индексирует DOCX через установленный Ollama и проверяет BM25, Dense и Hybrid RRF через REST API. Identity подставляется только через штатный механизм FastAPI dependency override в тесте. Отдельно проверяются отказ на поддельный заголовок и исключение архивированной версии при старом индексе.

Если подходящая модель отсутствует, установка выполняется отдельно, по решению оператора: `ollama pull nomic-embed-text`. Для уже установленной модели достаточно узнать digest в `GET /api/tags`. Проверьте, что учётные данные PostgreSQL ведут в отдельную базу с именем на `_test`. Для локального Qdrant используйте отдельный экземпляр по [инструкции индексатора](C2_QDRANT_INDEXER.md).

```powershell
$env:C1_TEST_DATABASE_URL = [System.Net.NetworkCredential]::new(
    '', (Read-Host 'DSN отдельной PostgreSQL базы с именем на _test' -AsSecureString)
).Password
$env:REFERENCE_QDRANT_TEST_URL = 'http://127.0.0.1:16333'
$env:REFERENCE_OLLAMA_TEST_URL = 'http://127.0.0.1:11434'
$env:REFERENCE_OLLAMA_TEST_MODEL = 'nomic-embed-text:latest'
$ollamaModels = Invoke-RestMethod "$env:REFERENCE_OLLAMA_TEST_URL/api/tags"
$nomicModel = $ollamaModels.models | Where-Object name -eq $env:REFERENCE_OLLAMA_TEST_MODEL
if (-not $nomicModel) { throw 'Указанный тег Nomic отсутствует в Ollama' }
$env:REFERENCE_OLLAMA_TEST_DIGEST = $nomicModel.digest
.\.venv312\Scripts\python.exe -m pytest -s -m external tests/integration/test_ollama_embeddings.py tests/integration/test_reference_postgres.py::test_ollama_hybrid_end_to_end
```

Для штатного запуска CLI и API в обеих сессиях задайте:

```powershell
$env:REFERENCE_EMBEDDING_PROVIDER = 'ollama'
$env:REFERENCE_EMBEDDING_URL = $env:REFERENCE_OLLAMA_TEST_URL
$env:REFERENCE_EMBEDDING_MODEL = $env:REFERENCE_OLLAMA_TEST_MODEL
$env:REFERENCE_EMBEDDING_VERSION = $env:REFERENCE_OLLAMA_TEST_DIGEST
$env:REFERENCE_EMBEDDING_DIMENSION = '768'
$env:REFERENCE_EMBEDDING_CONTEXT = '2048'
```

Настройки PostgreSQL, Qdrant и каталога оригиналов для CLI описаны в [инструкции индексатора](C2_QDRANT_INDEXER.md). В штатном API успешный запрос требует действующей доверенной аутентификации. Три семантические пары служат smoke-проверкой. Они не оценивают полноту, ранжирование на реальном корпусе или качество поиска на русском языке.
