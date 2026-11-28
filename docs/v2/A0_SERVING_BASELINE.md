# A0 — Baseline, ресурсы и проектирование serving

28 ноября 2026 года. В начале работы `feature/a0-serving-audit`, `main` и локальный `origin/main` указывали на `13e2fc6907fe3a085d004c0d42849a71bc132e1f`. Для A0 использована рабочая редакция ТЗ, существовавшая до начала работ. [ТЗ v2](../../TECHNICAL_SPEC_V2.md#этап-a0-baseline-контроль-ресурсов-и-проектирование-serving) · [Аудит NWIRE](../NWIRE_ARCHITECTURE_AUDIT.md)

## Результат приёмки A0

| Проверка | Результат |
|---|---|
| Регрессия Windows, Python 3.12.12 | 199 passed, 3 deselected, backend coverage **88,34%** при пороге 80%. Время 89,60 с, 64 предупреждения Starlette TestClient. |
| Согласованность зависимостей | `pip check` для тестового окружения — `No broken requirements found`. Все 109 применимых Windows pins совпали с установленными версиями. `gunicorn==23.0.0` исключён маркером `sys_platform != 'win32'`. |
| Docker Compose | Валидация стандартной конфигурации и CPU/mock-шаблона завершилась с кодом 0. Для шаблона проверены пустые значения моделей и ключей в итоговой конфигурации API. Docker CLI в sandbox предупредил о недоступном пользовательском `config.json`. Сервисы приложения и Linux PDF smoke в этой сессии не запускались. |
| CPU/mock | 24 завершённых кейса, TP/FP/FN 0/0/12, 24 пустых валидных ответа, 0 API-ошибок, 0 ошибок цитирования. |
| Офлайн-пересчёт сохранённого Ollama baseline | TP/FP/FN **9/3/3**, F1 **0,75**, JSON валиден у 24/24, ссылки и цитаты у 19/24, пять отклонений цитат. LLM worker wall time исторического прогона — mean 24,09 с, p95 34,03 с. |
| GPU в Docker | **Подтверждён** через Linux-контейнер CUDA, с отключённой сетью и без pull. |
| vLLM | Выбран проверяемый кандидат для A1. A0 подтверждает доступ контейнера к GPU. Загрузка модели, инициализация vLLM/KV-cache и метрики inference остаются непроверенными. |

В mock валидность ссылок 100% относится к 24 пустым ответам. Сохранённый реальный benchmark измерял время LLM subprocess, повторный разбор DOCX, транспорт, генерацию и валидацию. Он не измерял TTFT, TPOT или пропускную способность под конкурентной нагрузкой. [Benchmark](../../evaluation/benchmark.py) · [Агрегация](../../evaluation/metrics.py) · [Пересчёт](../../evaluation/analyze_run.py) · [CI](../../.github/workflows/ci.yml)

## Базовые зависимости и топология

SHA-256 проверенного `requirements.txt` — `b83ba288f93e033202228748a712fd9b85890f9b50d64776c4f57bde8eefda5f`. Опорные pins — FastAPI 0.119.1, Uvicorn 0.38.0, Streamlit 1.50.0, Pydantic 2.12.3, python-docx 1.2.0, lxml 6.1.3, PyMuPDF 1.26.7, OpenAI SDK 2.6.1, HTTPX 0.28.1, MLflow 3.5.1, SQLAlchemy 2.0.44. [Прямые зависимости](../../requirements.in) · [Hash-lock](../../requirements.txt)

Git 2.53.0.windows.1, Docker Client / Linux Engine 29.8.0, Compose v5.5.1, WSL 3.0.5.0 с ядром 6.18.58.1-1. Основной Compose — `api`, `ui` и `mlflow` с loopback-портами 18000, 8501 и 5000. Файлы задания лежат в `documents_data`, SQLite и артефакты MLflow — в `mlflow_data`. В Compose API настроен для обращения к внешнему LLM endpoint. vLLM runtime и GPU reservations в основном стеке отсутствуют. [Compose](../../docker-compose.yml) · [Dockerfile](../../Dockerfile)

## Ресурсы и доказательство GPU smoke

| Измерение | Наблюдение |
|---|---|
| Системная память Windows | 16 GB DDR4-3200 установлено по данным стенда. Windows видит 15,42 GiB физической памяти. Свободно 4,20 GiB перед запуском Docker Desktop. |
| Диск | 44,51 GiB свободно на диске рабочей папки до старта Docker. Свободное место под Docker VHDX и кеш модели проверяется отдельно перед A1. |
| Docker Linux Engine | 4 CPU, 10 431 803 392 байт RAM (≈9,72 GiB). Это видимая ёмкость Linux Engine. |
| Windows / WSL Ubuntu | NVIDIA GeForce RTX 3050 Laptop GPU, Compute Capability 8.6, 4096 MiB VRAM, драйвер 566.07. Свободно 3781 MiB в замерах Windows и Ubuntu, ранее у пользователя около 3429 MiB. |
| CUDA-контейнер | Утилита NVIDIA-SMI 565.65, драйвер 566.07, значение CUDA Driver API 12.7. В локальном образе `CUDA_VERSION=12.4.1`, `NV_CUDA_CUDART_VERSION=12.4.127-1`. GPU виден, VRAM 184/4096 MiB в снимке внутри контейнера. |

Команды выполнены из Windows. Ниже приведён сокращённый вывод без локальных путей.

```powershell
docker --context desktop-linux info --format 'Server={{.ServerVersion}} OSType={{.OSType}} CPUs={{.NCPU}} MemoryBytes={{.MemTotal}}'
docker --context desktop-linux image inspect nvidia/cuda:12.4.1-base-ubuntu22.04 --format '{{.Id}} {{json .RepoDigests}} {{.Architecture}}'
docker --context desktop-linux run --pull=never --rm --network none --gpus all nvidia/cuda:12.4.1-base-ubuntu22.04 nvidia-smi
wsl.exe -d Ubuntu -- nvidia-smi --query-gpu=name,driver_version,memory.total,memory.free --format=csv
```

```text
Server=29.8.0 OSType=linux CPUs=4 MemoryBytes=10431803392
nvidia/cuda@sha256:0f6bfcbf267e65123bcc2287e2153dedfc0f24772fb5ce84afe16ac4b2fada95 (amd64)
NVIDIA-SMI 565.65  Driver Version: 566.07  CUDA Version: 12.7
NVIDIA GeForce RTX 3050 ...  184MiB / 4096MiB
NVIDIA GeForce RTX 3050 Laptop GPU, 566.07, 4096 MiB, 3781 MiB (WSL query)
```

Image ID совпал с приведённым RepoDigest при локальном inspect. Контейнер удаляется по `--rm`. Воспроизводить по этому digest при доступном локальном образе. Docker Desktop был запущен для проверки и остановлен после неё. Успех `nvidia-smi` подтверждает доступность устройства в контейнере. CUDA kernels, реальное потребление vLLM и допустимая конкуренция требуют проверки на A1–A2.

## Кандидат для первого локального smoke

| Параметр | Зафиксированный кандидат и основание |
|---|---|
| Runtime | **vLLM 0.8.5**, upstream `vllm/vllm-openai:v0.8.5`, Linux x86-64, Apache-2.0. Upstream Dockerfile использует CUDA 12.4.1 по умолчанию, близкую к только что проверенной контейнерной среде. На A1 закрепить digest linux/amd64 и проверить сборку, runtime и драйвер по факту. |
| Совместимость | Для NVIDIA документация версии указывает Compute Capability ≥7.0, устройство имеет 8.6. Windows драйвер сообщает CUDA 12.7. Совместимость выбранных ядер и памяти остаётся проверкой запуска. |
| Модель | **Qwen/Qwen2.5-0.5B-Instruct**, Apache-2.0, Qwen2ForCausalLM, около 0,49B параметров. Ревизия `eaa56b503cc0a8a4d15de1dd8bd2a7e95a716be2`. `model.safetensors` — 988 097 824 байта (≈942 MiB), SHA-256 `fdf756fa7fcbe7404d5c60e26bff1a0c8b8aa1f72ced49e7dd0210fe288fb7fe`. |
| Tokenizer и dtype | Qwen2 BPE tokenizer и штатный chat template из `tokenizer_config.json` той же ревизии. В metadata модели BF16, для первого smoke выбран FP16 (`--dtype half`) без квантования и без `trust_remote_code`. |
| Стартовый бюджет | 1 GPU, 2 CPU и до 4 GiB RAM как начальные лимиты отдельного контейнера, `--gpu-memory-utilization 0.70` (≈2867 MiB от полной VRAM), `--max-model-len 512`, `--max-num-seqs 1`, `--enforce-eager`, `--no-enable-prefix-caching`. Output cap ≤64 токенов на запрос, temperature 0. Значение utilization задаёт бюджет экземпляра vLLM. Системный пик измеряется отдельно. |

Ориентир по KV для FP16 одного запроса на 512 токенов — около 6 MiB из геометрии `24 слоя × 2 (K,V) × 2 KV heads × 64 × 2 байта × 512`. В эту оценку не входят резервирование блоков, веса, активации, CUDA context и временные буферы. Дисковый замер рабочей папки сам по себе не разрешает скачивание. После приёмки A0 проверить место в Docker VHDX и каталоге кеша по объёму образа, весам и распаковке.

Версия 0.8.5 рассматривается для изолированного smoke на синтетических данных. Для доступного другим пользователям сервиса требуется отдельный выбор актуального runtime с проверкой опубликованных advisories. На A1 проверять `/health`, `/v1/models` и Chat Completions с loopback либо из приватной контейнерной сети. При OOM, ошибке драйвера или неподдерживаемом kernel записать этап отказа, пиковые RAM/VRAM и stderr без секретов. Ollama можно отдельно запустить как функциональный baseline. Для vLLM оценить тот же smoke на удалённой GPU. [vLLM 0.8.5](https://github.com/vllm-project/vllm/releases/tag/v0.8.5) · [Dockerfile runtime](https://github.com/vllm-project/vllm/blob/v0.8.5/docker/Dockerfile) · [Аргументы 0.8.5](https://docs.vllm.ai/en/v0.8.5/serving/engine_args.html) · [Qwen model card](https://huggingface.co/Qwen/Qwen2.5-0.5B-Instruct) · [Артефакты ревизии](https://huggingface.co/Qwen/Qwen2.5-0.5B-Instruct/tree/eaa56b503cc0a8a4d15de1dd8bd2a7e95a716be2) · [vLLM advisories](https://github.com/vllm-project/vllm/security/advisories)

## Граница будущего inference harness

1. `CompatibleProvider.analyze` и его подклассы `OllamaProvider`/`VLLMProvider` остаются прикладными клиентами одного синхронного Chat Completions запроса с лимитами, JSON mode и проверкой ответа. `run_llm_analysis` и `backend.llm.worker` добавляют subprocess deadline, чтение DOCX и доказательную валидацию. [Providers](../../backend/llm/providers.py) · [Runner](../../backend/llm/runner.py) · [LLM worker](../../backend/llm/worker.py)
2. На этапе A2 запланировать отдельный CLI под `evaluation/`, который обращается к serving endpoint через HTTP с независимым синтетическим workload. Ему нужны конкурентные запросы, потоковые timestamps и server-side metrics. Формат запросов фиксируется независимо от `Fragment`, доступ к документным маршрутам ему не нужен. [Матрица](EXPERIMENT_MATRIX.md)
3. `evaluation.benchmark.run_benchmark` сохранить для качества LLM-анализа DOCX и измерения worker wall time. Для полной задержки пользовательского сценария отдельно измерять HTTP `POST /documents/check` и помечать включённые фазы. Маршруты, отчёты, редактор и OOXML-инварианты не требуют изменений для inference harness. [Документный benchmark](../../evaluation/benchmark.py) · [API](../../backend/api/documents.py)

## Воспроизведение CPU/mock и откат

Команды из корня в Git Bash с существующим окружением Python 3.12 и установленными locked зависимостями.

```bash
export PYTHONDONTWRITEBYTECODE=1 MLFLOW_DISABLE_TELEMETRY=true STREAMLIT_BROWSER_GATHER_USAGE_STATS=false
export RUN_OLLAMA_TESTS=0 RUN_YANDEX_TESTS=0 ALLOW_PAID_TESTS=0
python -m pip check
python -m pytest -q -p no:cacheprovider -m 'not external' --cov=backend --cov-report=term --cov-fail-under=80
docker compose --env-file docs/v2/.env.example config --quiet
python -m evaluation.benchmark --dry-run --no-mlflow --output results/benchmarks/a0
python -m evaluation.analyze_run --run-dir tests/fixtures/ollama-stage5-baseline --output "results/benchmark-analysis/a0-$(date +%s).json"
```

Шаблон передаётся явно, отдельно от рабочего `.env`. Переменные shell имеют приоритет перед `--env-file`. Для UI выбрать «Без LLM», а для benchmark сохранить оба флага `--dry-run --no-mlflow`. Тестовое Windows-окружение A0 не содержит pip, поэтому `pip check` выполнен из другого локального окружения с `pip --python`, направленным на Python тестов.

Для дальнейшей офлайн-проверки в уже доступном образе можно использовать `docker run --pull=never --rm --network none --cpus 2 --memory 3g document-ai-inspector:stage6 python -m evaluation.benchmark --dry-run --no-mlflow`. Это отдельный CPU-процесс с ограничением контейнера. Если используется обычный Compose, `docker compose --env-file docs/v2/.env.example down` останавливает его с сохранением volumes. A0 не добавляет сервисы, схему данных или установочные операции. Откат через revert коммита A0 удаляет только документацию и шаблон.
