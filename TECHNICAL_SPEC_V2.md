# Техническое задание v2 — Document AI Inspector
## LLM Inference Serving, Document Intelligence и проверка по эталонным документам

**Статус:** проектное ТЗ для поэтапной реализации; реализация v2 не начата.  
**Дата:** 28.11.2026.  
**Основа:** `docs/NWIRE_ARCHITECTURE_AUDIT.md` (аудит от 28.11.2026), существующий `TECHNICAL_SPEC.md` и код MVP.  
**Назначение:** развитие исследовательского/портфолио-проекта, ориентированное на практические компетенции инфраструктуры LLM inference из обратной связи NWIRE. Не утверждать, что система уже используется в production или соответствует корпоративным SLA.

## 1. Цель и приоритеты

**Главная цель (A):** приобрести и показать измеримый hands-on опыт запуска и эксплуатации GPU inference serving: контейнерное развёртывание модели, конфигурация runtime, работа под конкурентной нагрузкой, анализ KV-cache, batching, memory footprint, latency, throughput, ошибок, cold/warm и восстановления.

**Дополнительная цель (B):** расширить извлечение из DOCX/PDF готовыми document-парсерами и LLM, с валидируемыми полями и привязкой к источникам. Сравнить локальную Qwen/Ollama, локальный vLLM и доступный по API GigaChat. Не смешивать оценку качества extraction с оценкой сервера.

**Дополнительная цель (C):** создать проверку загруженного документа относительно утверждённых эталонных версий ТЗ/спецификаций с PostgreSQL, Qdrant и воспроизводимым retrieval-оцениванием. Для точных значений сначала использовать структурированные поля/SQL и детерминированные сравнения, а не только векторную близость.

**Приоритеты:** сначала A0–A3; затем B1; затем C1–C2. Без тяжёлого инфраструктурного расширения ради демонстрации библиотек. Без обязательного LangGraph/агента, Go, Яндекс Трекера, Huawei Ascend и Kubernetes на ранних этапах.

## 2. Зафиксированное исходное состояние (AS-IS)

Аудит установил:

- Streamlit → FastAPI → subprocess worker → проверка DOCX и OOXML → формальные замечания → опциональные безопасные правки `w:sz` → PDF через LibreOffice; оригинал сохраняется неизменным с SHA-256.
- `python-docx`/`lxml` извлекают структуру DOCX; текст таблиц частично уплощён. Нет полноценного извлечения полей из бизнес-документов, Docling, OCR, токенного chunking/overlap, семантики таблиц.
- Ollama, YandexGPT и vLLM существуют как **HTTP-клиенты/адаптеры**. Своего vLLM inference runtime, streaming, GPU-метрик, KV-cache и batching в составе проекта нет.
- Текущая LLM-задача — противоречия внутри **одного** документа. Форматированные фрагменты ограничены 200 элементами / 20 000 символов списка; строгие цитаты и JSON проходят валидацию.
- PostgreSQL, Qdrant, embeddings, retrieval, корпоративный реестр эталонов отсутствуют. MLflow использует отдельный SQLite для экспериментов, а исходные DOCX/отчёты — named Docker volume `documents_data`.
- Текущий синтетический benchmark: 24 кейса, offline rescore Qwen 2.5 7B: TP=9, FP=3, FN=3, F1=0,75, пять отклонений по цитатам; нельзя выдавать это за production-качество. Текущий latency включает subprocess, разбор документа, транспорт и валидацию — это **не чистый inference latency**.
- Подтверждена проверка 199 тестов и покрытия backend 88,34% на момент аудита; актуальное состояние пересчитывать после изменений.

См. точные функции и ограничения в `docs/NWIRE_ARCHITECTURE_AUDIT.md`. **Не подменять код результатами этого ТЗ:** любое утверждение «реализовано» при сдаче подтверждать коммитом, тестом и измерениями.

## 3. Оборудование и режимы среды

### 3.1. Локальный стенд (подтверждено)

- Windows, Git Bash, WSL2 Ubuntu, Docker Desktop Linux Engine.
- NVIDIA GeForce RTX 3050 Laptop GPU: **4096 MiB VRAM**, Compute Capability **8.6**, driver **566.07**, driver-reported CUDA capability **12.7**; ранее свободно около 3429 MiB.
- Системная RAM: 16 GB DDR4-3200 (два модуля 8 GB); Docker сообщил **4 CPU / 9.715 GiB RAM**.
- `wsl.exe -d Ubuntu -- nvidia-smi` — успешно.
- `docker run --rm --gpus all nvidia/cuda:12.4.1-base-ubuntu22.04 nvidia-smi` — **успешно**; наличие GPU в CUDA-контейнере подтверждено.
- Ollama и LM Studio доступны на Windows при запуске пользователем.

**Ограничения:** GPU passthrough подтверждён, но установка/работоспособность конкретного vLLM wheel, модели и quantization kernels пока не подтверждены. Не обещать 7B в GPU VRAM и не выводить throughput из теоретических оценок.

### 3.2. Профили запуска

1. `cpu_mock`: тесты, API-контракт, небольшие PostgreSQL/Qdrant и синтетические документы без загрузки GPU.
2. `local_gpu_smoke`: vLLM/совместимый runtime на минимальной поддерживаемой модели приблизительно 0,5–1,5B, короткий контекст, одна последовательность; выбор конкретной версии и модели обосновать измерениями. Если vLLM не стартует в 4 ГБ, зафиксировать причину и сохранить воспроизводимый конфиг; использовать Ollama как функциональный baseline, **не подменяя его успешным тестом vLLM**.
3. `remote_gpu_benchmark` (опционально, только при наличии ресурса/бюджета): Linux NVIDIA GPU ориентировочно 16–24+ GiB VRAM, 7–8B модель и конкурентная нагрузка; точные требования определяются benchmark workload.
4. `cloud_gigachat`: только функциональный extraction/quality benchmark на синтетических или явно разрешённых данных, без вывода об on-prem serving.

В профилях указать ограничения CPU/RAM/GPU, длины контекста и максимальной concurrency. Не запускать Ollama, LM Studio, vLLM, PostgreSQL и тяжёлый парсер одновременно без расчёта ресурсов.

## 4. Целевая модульная архитектура (TO-BE)

```text
                              Streamlit / FastAPI
                                      |
                 +--------------------+--------------------+
                 |                    |                    |
          Document pipeline      Serving adapter      Document registry
          OOXML rules/editor     Ollama / vLLM        PostgreSQL (versions,
          LibreOffice PDF        GigaChat (cloud)     approvals, ACL, jobs)
                 |                    |                    |
       Parsed fragments +     Inference server     Object/file storage
       provenance/anchors     GPU, metrics API      for immutable bytes
                 |                    |                    |
                 +--------- Typed extraction -----------+
                                      |
                            Approved sources + chunks
                                      |
                         Qdrant / lexical search (RAG)
                                      |
                  Source-aware comparison and citations
                                      |
                       JSON/CSV + DOCX/PDF + audit

            Prometheus/Grafana + MLflow + benchmark harness
```

**Принципы:**

- Сохранить исходные маршруты, поведение безопасного редактирования и обратную совместимость MVP. Новые функции — отдельные, опциональные этапы/модули и Compose profiles/override, по умолчанию выключены.
- На каждом этапе сопоставлять extracted finding с документом, его SHA-256/версией и исходной цитатой; не позволять LLM напрямую менять оригинал.
- Разделить **model/provider**, **document extraction**, **retrieval**, **comparison** и **editing** контрактами; не внедрять агентный фреймворк вместо детерминированного workflow.
- В production-like режиме запросы документов и embeddings должны оставаться в контролируемой сети; внешние API отключены по умолчанию.
- MLflow — хранилище экспериментов; PostgreSQL — прикладные метаданные; Qdrant — производный индекс. Не смешивать роли БД.

## 5. Общие инженерные требования для каждого этапа

1. Начать с сверки текущего кода и аудита; перечислить уже существующие классы и точки расширения. Не дублировать адаптеры и validators без необходимости.
2. Каждую работу выполнять в отдельной ветке `feature/v2-<stage>` и логических коммитах; перед изменениями фиксировать `git status`, HEAD, версии инструментов.
3. Не коммитить реальные документы, токены, `.env`, `.pem`, веса моделей, большие benchmark artifacts, личные данные. Для примеров — синтетические документы и fake keys.
4. Все новые API/CLI — документированный контракт, типизированные Pydantic-модели, машиночитаемые ошибки, явные timeout/retry и безопасная обработка секретов.
5. Unit + integration + smoke + regression. Сохранять существующие 199 тестов (число ориентировочное) и действующий порог CI backend coverage >=80%. Не утверждать конкретное число успешных тестов до запуска.
6. Для экспериментальных/внешних зависимостей отдельные markers/profiles; обычный `pytest -m 'not external'` и CPU-only CI не должны требовать GPU, облака или скачивания весов.
7. Документировать минимум: команды запуска и остановки, health, ограничения, актуальные версии/драйверы, расходы на ресурсы, воспроизведение измерений, rollback.
8. Раздельно сохранять raw predictions (только синтетические/разрешённые данные), принятые/отклонённые цитаты, reference anchors и безопасную причину rejection; не утекать текстам в общие логи или телеметрию.
9. До каждого этапа Codex составляет короткий план с изменяемыми файлами и тестами; после — перечень изменений и реальные результаты тестов, без вымышленных показателей.
10. Секреты и доступ к сети: egress-deny по умолчанию для защищённого стенда; cloud operations только при явном разрешении. Для публичного on-prem сервиса необходимы auth/ACL, retention и квоты до допущения реальных корпоративных документов.

## 6. Этапы реализации и критерии приёмки

### Этап A0. Baseline, контроль ресурсов и проектирование serving

**Задачи**

- Зафиксировать baseline `main`/audit, зависимости, тесты, Compose, метрики, доступную RAM/VRAM.
- Повторить безопасный GPU smoke через NVIDIA CUDA контейнер; записать команду, digest образа, driver/runtime и вывод без личных путей.
- Изучить текущие `backend/llm/providers.py`, `backend/llm/runner.py`, `evaluation/benchmark.py`: определить, где возможен отдельный inference harness без изменения API документов.
- Выбрать *одну* конкретную проверяемую версию vLLM и модель для 4 ГБ; зафиксировать источник, license, размер, tokenizer, dtype/quantization и GPU compatibility. Не скачивать её до утверждения плана и свободного места.
- Подготовить CPU/mock конфигурацию и строгую матрицу реалистичных нагрузок.

**Результаты:** `docs/v2/A0_SERVING_BASELINE.md`, env template без секретов, `docs/v2/EXPERIMENT_MATRIX.md`.  
**Приёмка:** реальные команды/версии/ограничения и план сравнения; zero regressions; GPU доступен внутри Docker. При невозможности vLLM — зафиксированный blocker вместо фиктивного pass.

### Этап A1. Настоящий on-prem inference serving

**Задачи**

- Создать опциональный Compose profile/override **отдельного** vLLM-сервиса либо документированный вариант WSL2 Linux, не изменяя основную сборку API/UI/MLflow.
- Локальная bind/listen конфигурация без публичного открытия сетевого порта; фиксировать версию runtime, модель и revision, seed, chat template, context, dtype/quantization, gpu_memory_utilization, max_num_seqs и лимиты генерации, **только если поддерживаются выбранной версией**.
- Проверить `GET /v1/models`, OpenAI-compatible `/v1/chat/completions`, штатное health и `/metrics` при наличии; интегрировать с существующим `VLLMProvider`.
- Реализовать явный режим startup/OOM failure без повреждения DOCX, проверку ответа и сохранение формального отчёта при отказе LLM.
- Сравнить небольшой одинаковый синтетический запрос с Ollama; режим temperature/seed/context/output фиксировать, неполное совпадение семантики API отмечать.

**Результаты:** separate serving config, reproducible smoke script, `docs/v2/A1_SERVING_SMOKE.md`.  
**Приёмка:** локальный vLLM при реальном успехе возвращает структурированный ответ и собирает runtime evidence; либо представлен точный hardware/software blocker и альтернативный remote GPU план. Успешный Ollama smoke не подменяет критерий vLLM.

### Этап A2. Нагрузочный benchmark и наблюдаемость

**Задачи**

- Создать самостоятельный generator запросов и нагрузочный harness **не зависящий от DOCX pipeline** (поддерживать отдельный end-to-end DOCX сценарий для сравнений).
- Профили: короткий/средний/длинный prompts, короткий/длинный output, cold/warm, повторяемые и уникальные prefixes, одинаковый набор для движков. Ограничения под локальную VRAM.
- Concurrency: 1 для local smoke, затем 2/4 и выше **только если нет OOM**; на удалённом GPU дополнительно 1/2/4/8/16 (не фиксировать достижимый максимум заранее).
- Измерять: TTFT (только streaming first token), TPOT и/или ITL, end-to-end p50/p95/p99, req/s, output tokens/s, input tokens/s если доступны, timeouts/errors/OOM, queue time, GPU utilization, peak VRAM, batch/cache metrics если их отдаёт runtime.
- Разделить latency client / transport / server / DOCX worker. Указать метод вычисления tokens/s и источники token counts. Если метрика недоступна — `not_measured`, не оценка на глаз.
- Prometheus/Grafana могут подключаться через optional profile; сырые измерения и графики должны также сохраняться в CSV/JSON; MLflow для сравнения конфигураций.
- Сценарии деградации: остановка сервера, нехватка памяти, timeout, восстановление, отказ при конкуренции, повторный запуск; измерение порядка и безопасности обработки.

**Результаты:** standalone benchmark CLI, набор конфигов, CSV/JSON + графики, `docs/v2/A2_PERFORMANCE_REPORT.md`.  
**Приёмка:** минимум один **фактически выполненный** воспроизводимый baseline с серверными и клиентскими метриками, либо GPU blocker со smoke доказательствами. Все значения сопровождаются железом, моделью, контекстом, входными и выходными токенами, concurrency, версиями и единицами измерения. Не подменять один sequential benchmark нагрузочным.

### Этап A3. Оптимизация inference и честное сравнение

**Задачи**

- Отдельными контролируемыми экспериментами исследовать параметры scheduler/continuous batching, KV-cache capacity, prefix caching, token budget, max concurrency и (при совместимости) dtype/квантование.
- Сравнить baseline vs tuning на **одинаковых** запросах и нагрузочных профилях; фиксировать cold/warm, cache hit, p95/throughput/peak VRAM и качество ответа.
- Для квантования отдельно проверять точность extraction/contradictions на неизменном наборе кейсов. Не приписывать разницу scorer или prompt улучшениям serving.
- Запуск экспериментального 7B на удалённом GPU только при реальном доступе; не выдавать 4 ГБ локальную конфигурацию за production-like масштаб.
- Зафиксировать trade-offs и рекомендацию, не только «самая быстрая модель».

**Результаты:** `docs/v2/A3_OPTIMIZATION_REPORT.md`, конфигурации и reproducible benchmark manifest.  
**Приёмка:** >=2 проверенных конфигурации на одной реальной модели/стенде с корректными сравнительными метриками, **если** оборудование позволяет; иначе documented experiment-blocked с измеренной причиной. Не объявлять победителя без интервалов и условий сравнения.

### Этап B1. LLM-based document extraction и GigaChat

**Задачи**

- Реализовать отдельный **read-only** extraction pipeline и провайдер-независимый контракт `ExtractedField`: field name/type, raw value, normalized value/unit, ambiguity/missing, confidence (только если обосновано), document/version hash, source quote, element/section/page anchor, extractor/model/prompt version.
- Для DOCX сохранить существующий безопасный `python-docx`/OOXML-парсер как truth для редактирования; в experiment режиме сравнить текущий parser и Docling на таблицах, объединениях, вложенных элементах и сложных документах. Для PDF можно использовать PyMuPDF/Docling; OCR/vision подключать **только** при наличии проверочного набора и необходимости.
- LLM не должна заменять валидацию ZIP/OOXML, редактирование и проверку инвариантов. Нормализация значений, единиц, диапазонов и дат — типизированный Python-код.
- Ввести структурные chunks с source anchors и лимитом токенов, fallback при неоднозначной привязке; измерить recall, field precision/recall/F1 или accuracy по типам полей, цитирование, coverage и скорость на одинаковых тестах.
- **Провайдеры:** Qwen через Ollama, Qwen/другая совместимая модель через локальный vLLM, GigaChat через официальный API. Не путать облачный GigaChat с on-prem serving.
- **GigaChat:** сперва изучить в соседнем проекте `C:/workplace/Medical_AI_New` только интерфейсы интеграции и тесты **без чтения, копирования, вывода или коммита содержимого секретов**. Повторно использовать совместимые абстракции только по осознанному design review, без жёсткой связности репозиториев. Настройка отдельными `GIGACHAT_*` env vars / secret store, cloud **opt-in** по умолчанию off, TLS verify on; авторизация по актуальной официальной схеме (Authorization Key→OAuth access token), token refresh, timeout, quota/rate limit, отсутствие автоматических отправок реальных документов. Не хранить API key в исходниках, логах или MLflow.
- Документы для GigaChat — исключительно синтетические либо явно разрешённые для передачи в облако. Если API недоступен/лимит — тесты помечаются `skipped_external` и функция не блокирует локальные проверки.
- При необходимости работы с PDF через загрузку файлов в облако учитывать официальные лимиты, условия обработки и явное согласие; сначала достаточно текстового extraction API по разрешённым фрагментам.

**Результаты:** extraction contracts, адаптер GigaChat и тесты mock OAuth/completions, benchmark corpus, `docs/v2/B1_EXTRACTION_EVALUATION.md`.  
**Приёмка:** демонстрация извлечения предопределённых полей из синтетических DOCX/PDF, проверка цитат и нормализации, сравнение минимум локальной модели и mock GigaChat; live GigaChat только отдельно по согласию и валидному ключу. Никаких секретов в Git; старый DOCX editor без изменений.

### Этап C1. PostgreSQL: реестр документов, версии и утверждение

**Задачи**

- Ввести PostgreSQL как опциональный локальный сервис в отдельном profile/stack. Миграции (например Alembic), конфигурация из env и проверки health. Исходные байты хранить отдельно от SQL в защищённом файловом/object storage; БД — ссылки, SHA-256 и состояние.
- Минимальная схема: `document`, immutable `document_version`, `artifact`, `extraction`, `reference_status`/approval, `job`, `audit_event`, `source_relation`; проект/владелец и права доступа в scoped access layer. Для локального синтетического пилота допустима упрощённая auth-заглушка **только в явно маркированном dev режиме**.
- Статусы `draft → approved → superseded/revoked`, применение документа к изделию/проекту/дате; уникальные id и idempotent upload; lifecycle/retention план.
- Рабочий `POST` для загрузки новой версии и read-only выбор утверждённой версии; недопустима тихая замена approved bytes. При отсутствии реальной auth — запрет публичного bind и реальных данных.
- Отдельно решить durable queue: не внедрять Celery/Redis до проверки требуемой конкурентности, но описать и протестировать восстановление/идемпотентность, если вводятся фоновые задания.

**Результаты:** DB schema/migrations/CRUD tests, `docs/v2/C1_DOCUMENT_REGISTRY.md`.  
**Приёмка:** загрузка/выбор/отзыв синтетических версий, неизменность approved hash, отказ при неверных правах/статусе (в production-like режиме), восстановление после рестарта без потери метаданных. CI без установленной DB — mock/unit, интеграция через сервис CI или opt-in marker.

### Этап C2. Qdrant, hybrid retrieval и проверка по эталонам

**Задачи**

- Индексировать только разрешённые, утверждённые версии; индекс — **производный** от PostgreSQL. В payload — ID версии, проект, status, scope, source hash, chunk/anchor, parser/embedding version.
- Реализовать baseline lexical search (BM25 либо эквивалент) и dense embeddings; проверить hybrid fusion (RRF) и, только при выиграше, reranker. Одна изменяемая компонента на эксперимент.
- Retrieval обязан фильтровать статус, ACL, проект, применимость, редакцию и период действия **до выдачи**; переиндексация/отзыв без «протекания» отменённых требований.
- Проверка чисел и единиц: сначала структурированные поля и правила в Python/SQL, LLM объясняет, а не определяет «истину». В отчёте — цитата из текущего документа, цитата/ID/версия эталона и статус `match/mismatch/unknown/not_applicable`, запрет утверждать ошибку без применимого утверждённого источника.
- Отдельная evaluation выборка с query relevance labels; Recall@k, MRR, precision источников и latency retrieval; отдельно factual grounding, ошибки ложного несоответствия, пропуски и стоимость вызовов.
- Проверить отсутствие leakage при разных ACL и отсутствие ложной ссылки при неполном или конфликтующем корпусе.

**Результаты:** indexer, retrieval API, comparison logic, test corpus, `docs/v2/C2_REFERENCE_RAG_EVALUATION.md`.  
**Приёмка:** синтетический сценарий «новый документ vs утверждённая версия ТЗ» с воспроизводимыми источниками и правильными `match/mismatch/unknown`; отзыв версии удаляет/исключает доступ к её chunks, тестируется изоляция проектов; есть отдельные retrieval и end-to-end метрики.

### Этап D. Hardening и интеграции (отложенный, не блокирует A–C)

- AuthN/AuthZ на **всех** GET/POST артефактов и результатов; аудит чтения; data retention/удаление, ограничение egress/ресурсов, защита secrets/env workers, безопасный LibreOffice sandbox; лимиты нагрузки и восстановление jobs.
- Monitoring Prometheus/Grafana, alerts и эксплуатационный runbook: startup, shutdown, OOM, restarting, rollback, backup/recovery. Метрики с bounded labels и без содержимого документов.
- Go backend и Яндекс Трекер — только по подтверждённому интеграционному сценарию. Agent/Tool Calling/LangGraph — только по задаче с чётким эффектом, контролем полномочий и безопасными tool schemas. Huawei Ascend — отдельный профиль со своим CANN/runtime/GPU-NPU acceptance, не выводить из CUDA benchmarks.
- Не называть систему production-ready до внедрения необходимой безопасности, управляемого lifecycle и реального нагрузочного теста.

## 7. Методика экспериментов

### 7.1. Inference Serving

Фиксировать в каждом run: дата, git SHA, OS/WSL/Docker, GPU, VRAM/RAM, driver/CUDA compatibility, версии vLLM/Ollama, название и ревизия модели, tokenizer, dtype/quantization, chat template, context, input/output token distribution, seed, sampling params, batch/scheduler/cache flags, concurrency, request rate, warm-up, измеренные метрики, raw/summary JSON, ошибки и сбор логов.

**Метрики:** TTFT, TPOT/ITL, p50/p95/p99 E2E latency, requests/s, output tokens/s, peak GPU memory, GPU utilization, queue time, rate of timeouts/errors/OOM, warm-up/cold starts; doc pipeline latency отдельно. Данные разных моделей/серверов сопоставлять только при одинаковом workload; отличия tokenizer могут мешать прямому сравнению tokens/s.

Проверить влияние prefix cache на результаты: одинаковые префиксы могут повышать throughput и занижать оценку относительно уникальных корпоративных документов; повторяемость запросов — самостоятельный фактор дизайна workload.

### 7.2. Качество Document Intelligence

- Раздельные размеченные наборы для contradiction detection, field extraction, table understanding и reference matching.
- Ground truth не генерировать тем же оцениваемым LLM без независимой проверки.
- Показатели: exact/normalized field accuracy, citation validity, field coverage, false-positive rate, precision/recall/F1, retrieval Recall@k/MRR, end-to-end reference mismatch detection.
- Сохранять правила отказа: отсутствие цитаты, неоднозначное значение, неподтверждённый эталон, истёкшая версия, отказ GigaChat/API, OOM.
- Новая модель или quantization принимается только при проверенном качестве, а не по одной скорости.

## 8. Безопасность, облако и GigaChat

- Корпоративный on-prem профиль: **no cloud egress**, только локальные модели/embeddings и утверждённые сервисы; журналы без содержимого документа; уникальные версии, аудит и контроль доступа.
- GigaChat — **только отдельный облачный тестовый путь**, выключен по умолчанию, explicit `allow_cloud` + подтверждение синтетичности/разрешения. Пользовательский существующий API-ключ **не копировать из Medical_AI_New в Git**, не просить вставлять в чат, не показывать Codex секретную строку в выводе. Настройку организовать через .env вне git/secrets; при необходимости ключ добавить вручную пользователем.
- Тест mock OAuth и ошибок 401/403/429/5xx, retries только на безопасных idempotent сценариях, ограничение расходов/квоты и запрет логирования request body. Реальный smoke на синтетических данных выполняется вручную пользователем с explicit opt-in.
- Официальная API-документация для актуальной auth и endpoint: https://developers.sber.ru/docs/ru/gigachat/api/reference/rest/gigachat-api и https://developers.sber.ru/docs/ru/gigachat/guides/working-with-files . Провайдер должен подтверждать контракт по реальной версии API, а не предполагать полной совместимости с OpenAI JSON mode.

## 9. Нефункциональные ограничения и минимальные артефакты сдачи

- Без публично доступных портов без auth; локальный demo не является промышленной системой.
- Секреты не помещать в env дампы, git history, CSV/MLflow, логи и сообщения Codex.
- На ноутбуке benchmark запускать с ограничением памяти/параллелизма и контролем OOM; не требовать постоянной работы Docker/моделей в фоне.
- **Нельзя подменять отсутствие оборудования/доступа успешными результатами**. Для blocked этапов оставлять точную причину, требуемые ресурсы, готовые конфигурации и тесты CPU/mock.
- По каждому этапу: код, тесты, конкретные команды, сохранённый результат измерений (если были), ограничения, rollback и короткая запись `docs/v2/STAGE_LOG.md`.
- При сдаче Codex сообщает только выполненные тесты, а не просто список написанных.

## 10. Управление работой с Codex

**Процесс на каждом этапе:**

1. Пользователь даёт команду `Реализовать только этап <A0/A1/...> из TECHNICAL_SPEC_V2.md`.
2. Codex читает аудит и текущее состояние, делает план изменяемых файлов/контрактов и тестов.
3. Изменяет только относящиеся к этапу модули. Новые дорогие зависимости/образы/модели требуют отдельного согласования до скачивания.
4. Выполняет доступные тесты, проверку `docker compose config`, регрессию и реальные измерения, если среда позволяет.
5. Возвращает diff summary, пути артефактов, точный вывод тестов и один вопрос/блокер только если выполнение объективно невозможно.
6. Пользователь проверяет результаты; следующий этап не начинается без приёмки предыдущего.

**Не делать в одном запросе:** массовую смену архитектуры, перенос хранилища и API, обновление всех зависимостей, создание RAG и GPU-serving вместе, автоматическое исправление исходных документов LLM, скачивание больших моделей, использование платного облачного API без согласия.

## 11. Критерии готовности v2 и определения статуса

- `MVP-compatible`: прежняя функциональность DOCX, исправлений, PDF, отчётов и локального semantic analysis работает без регрессий.
- `Inference pilot`: запущен реальный inference runtime и воспроизводимые serving измерения; отсутствие GPU или vLLM означает `blocked`, а не `done`.
- `Document extraction pilot`: документные поля извлекаются по утверждённой схеме с цитатами и независимой оценкой качества; облачная проверка отдельно.
- `Reference validation pilot`: новые документы сравниваются с авторитетными версиями эталонов, проверяются отсутствие/отзыв/конфликты источников и ACL.
- `Production-ready`: не входит в автоматическое обещание этого ТЗ; потребует отдельной архитектуры, threat model, SLO/SLA, эксплуатационной приёмки, нагрузочных стендов и политики организации.

## 12. Порядок запуска

**Сначала выполнить только A0.** Следующее задание Codex должно касаться baseline и выбора совместимого serving runtime, без изменения бизнес-логики документа и без скачивания моделей. После отчёта A0 совместно выбрать конкретную версию vLLM, модель и конфигурацию, затем A1 и реальные измерения A2. B1, C1 и C2 — самостоятельные очереди, а не обязательные зависимости для начала serving.

---

### Ссылки на документацию (проверять версию перед реализацией)

- Исходный аудит: `docs/NWIRE_ARCHITECTURE_AUDIT.md`.
- vLLM GPU / WSL: https://docs.vllm.ai/en/latest/getting_started/installation/gpu/
- vLLM metrics: https://docs.vllm.ai/en/latest/design/metrics/
- vLLM benchmark CLI: https://docs.vllm.ai/en/latest/benchmarking/cli/
- Docker GPU on WSL: https://docs.docker.com/desktop/features/gpu/
- GigaChat API: https://developers.sber.ru/docs/ru/gigachat/api/reference/rest/gigachat-api
- GigaChat file API: https://developers.sber.ru/docs/ru/gigachat/guides/working-with-files
