# A3 — Оптимизация inference и честное сравнение

Статус — **готово к ручным измерениям**. Основа — принятая A2 на `cbf25c7`, ветка `feature/v2-a3`. В этом этапе разработчик готовит код и методику. Реальные прогоны запускает оператор. Строки измерений и вывод о предпочтительной конфигурации заполняются по фактическим артефактам. [ТЗ v2](../../TECHNICAL_SPEC_V2.md#этап-a3-оптимизация-inference-и-честное-сравнение) · [Измерения A2](A2_PERFORMANCE_REPORT.md)

Локально выполнены 19 адресных unit-тестов A3 и A2, проверка синтаксиса Bash и ссылок. Полный pytest с покрытием, проверка Compose и приёмочные GPU-прогоны ожидают запуска оператором.

## Матрица

Общая точка — тот же локальный образ vLLM 0.8.5 и те же веса Qwen2.5-0.5B-Instruct, что в A1–A2. Движок V1 используется в обычном serving и остальных экспериментах. Для `kv-fp8` в обеих частях используется V0. Контекст 2048, concurrency клиента 4, 32 измеряемых запроса, четыре запроса прогрева и один измеренный cold запрос в каждом слоте. В baseline FP16, `max_num_seqs=4`, `max_num_batched_tokens=2048`, GPU budget 0,70, KV dtype `auto`, prefix cache выключен, output cap 64. Каждая строка — отдельный эксперимент. [План JSON](../../evaluation/profiles/serving-a3.json)

| Эксперимент | Единственное изменение в паре | Что проверять |
|---|---|---|
| `prefix-shared` | Prefix cache off → on, общий префикс в обеих конфигурациях | Доля попаданий по блокам, p95 TTFT, req/s, VRAM |
| `prefix-unique` | Prefix cache off → on, различающийся префикс в обеих конфигурациях | Уникальная часть после chat template, остаточные попадания, накладные расходы |
| `scheduler-seqs` | `max_num_seqs` 4 → 2 при неизменном клиентском C4 | Серверная очередь, E2E p95, req/s |
| `scheduler-tokens` | Бюджет токенов scheduler на шаг 2048 → 1024 | Токены на шаг engine, очередь, TTFT |
| `kv-budget` | Доля VRAM 0,70 → 0,62 | Ёмкость KV в токенах, пиковая VRAM, запуск и throughput |
| `output-budget` | Output cap 64 → 32 | Одинаковые сообщения, разный лимит генерации. Сопоставлять req/s и фактические токены вместе |
| `dtype-bf16` | Вычислительный dtype FP16 → BF16 с тем же checkpoint | Совместимость при старте, эквивалентность качества, VRAM и latency |
| `kv-fp8` | V0/XFormers в обеих частях, хранение KV cache FP16 (`auto`) → `fp8_e4m3` | Совместимость ядра, ёмкость KV при доступной метрике, точность extraction/contradictions |

Ручной прогон на V1 выявил ошибку `VLLM_USE_V1=1 is not supported with --kv-cache-dtype`. Скрипт подключает отдельный override для `kv-fp8` целиком. В vLLM 0.8.5 V0 принимает `fp8_e4m3` и передаёт dtype в реализацию paged decode XFormers. XFormers закреплён для обеих конфигураций, потому что автоматический выбор backend зависит от KV dtype. Совместимость установленного драйвера и ядер на конкретной RTX подтверждает ручной запуск. AWQ относится к квантованию весов и требует отдельного checkpoint. Прогон 7B на удалённом GPU требует доступного стенда и отдельной матрицы. [Override V0](../../docker-compose.kv-fp8.yml) · [Выбор CUDA backend в vLLM 0.8.5](https://github.com/vllm-project/vllm/blob/v0.8.5/vllm/platforms/cuda.py) · [Реализация XFormers](https://github.com/vllm-project/vllm/blob/v0.8.5/vllm/attention/backends/xformers.py)

## Команды Git Bash

Из корня репозитория. Ниже `PYTHON` указывает на существующее окружение с зависимостями. Docker Desktop должен отвечать. Для первого прогона использовать уже подготовленный образ и модель A1. Скрипт проверит SHA-256 весов, откажется работать поверх запущенного vLLM и использует `--pull never`. Новых зависимостей для A3 нет.

```bash
git branch --show-current
export PYTHON=.venv312/Scripts/python.exe
export DOCKER_CONTEXT_A3=desktop-linux
bash -n scripts/run-a3.sh
"$PYTHON" -m pytest -q -m 'not external' --cov=backend --cov-report=term --cov-fail-under=80
docker --context "$DOCKER_CONTEXT_A3" version
nvidia-smi --query-gpu=name,driver_version,memory.total,memory.free --format=csv
docker compose --env-file docs/v2/.env.example -f docker-compose.yml -f docker-compose.serving.yml \
  -f docker-compose.benchmark.yml --profile serving --profile benchmark config --quiet
bash scripts/run-a3.sh prefix-shared prefix-shared-01 3
```

Ожидается шесть слотов, по три повтора на каждую конфигурацию. В нечётных повторах порядок baseline → tuned, в чётных — tuned → baseline. Каждый слот пересоздаёт vLLM, проверяет health, записывает конфигурацию процесса, выполняет холодный и прогретый замеры, сохраняет непересекающиеся артефакты. В конце появится `results/serving/a3/prefix-shared-01/comparison.json` со статусом `measured` либо `experiment_blocked` и причиной, если серия не завершилась. При повторном запуске выбрать новый тег.

Остальные строки запускать по одной, заменяя название эксперимента и тег. Для вывода о качестве и перед интерпретацией квантования включить отдельную проверку. Она требует уже собранный общий образ приложения. Если его нет, сборку выполняет оператор. GPU включается только у vLLM и обычного benchmark-контейнера. Приложение запускается как разовый Compose run без публикации портов.

```bash
docker --context "$DOCKER_CONTEXT_A3" compose build api  # только если образ приложения отсутствует
A3_QUALITY=1 bash scripts/run-a3.sh kv-fp8 kv-fp8-v0-01 3
# Повторный анализ уже собранных файлов без Docker и inference
"$PYTHON" -m evaluation.serving_tuning compare --run-dir results/serving/a3/kv-fp8-v0-01
```

Перед нагрузкой сохраняются фактические аргументы контейнера, две отобранные переменные Docker и startup log. Скрипт подтверждает V0, XFormers, FP16 model dtype и KV dtype конкретного слота. Сравнение перепроверяет эти файлы. При явной ошибке совместимости FP8 `comparison.json` фиксирует `experiment_blocked` с исходной диагностикой, например `fp8_unsupported_by_engine` или `fp8_gpu_kernel_unavailable`. Подготовить новый тег для V0. Слоты предыдущего V1-прогона нельзя переносить в эту пару.

Качество измеряется один раз на конфигурацию после первого нагрузочного слота. Contradictions использует 24 существующих DOCX, тот же промпт, matcher v2 и метрики. Бюджет вывода для проверки качества фиксирован на 512 в обоих вариантах, включая сравнение runtime-квантования. Extraction — отдельный узкий probe из шести синтетических примеров, с точным значением, единицей и буквальной цитатой. Это проверка деградации при переключении параметров. Полноценная document extraction относится к B1. `quality.status=not_measured` означает, что сравнение пригодно для анализа производительности и оставляет качество открытым. Для изменения `output-budget` качество при одинаковом лимите не оценивает влияние обрезания на прикладной ответ. [Существующий benchmark](../../evaluation/benchmark.py) · [Extraction probe](../../evaluation/tuning_quality.py)

## Как интерпретировать результат

- Сравнивать только парные повторения с одинаковым Git SHA, runtime, GPU, драйвером, моделью, запросами и прочими аргументами. Отпечаток входа включает cold, warm-up и measured. Сравнение входов не маскирует изменение output cap, которое также явно записано в профиле.
- `paired_metrics` содержит показатели каждого варианта и разницу tuned − baseline с 95% bootstrap-интервалом по парным результатам. Интервалы трёх повторов разведочные. Если направление эффекта нестабильно или интервал включает ноль, оставить вывод открытым и добавить повторы при необходимости.
- Оценивать вместе p95 E2E/TTFT, запросы и токены в секунду, sampled peak VRAM, метрики очереди и качество. Cold и startup идут отдельно. Cache hit вычисляется по изменению счётчиков запрошенных и найденных блоков vLLM 0.8.5, tokens/step — из гистограммы engine. Отсутствие метрики или нулевой знаменатель дают `null`. [Сбор метрик](../../evaluation/serving_telemetry.py) · [Исходник метрик 0.8.5](https://raw.githubusercontent.com/vllm-project/vllm/v0.8.5/vllm/v1/metrics/loggers.py)
- Для общей рекомендации сопоставить общий и различающийся префикс, не переносить выгоду на другие документы или модели. Для BF16/FP8 проверить долю валидных ссылок, число отказов, F1 и exact-and-grounded extraction вместе с затратами. Шесть примеров extraction и 24 contradictions характеризуют только этот контрольный набор.

## Остановка, откат и диагностика

Ctrl+C останавливает сценарий. Cleanup останавливает только контейнер `vllm`. Полные логи и частичные результаты остаются в каталоге прогона. Docker Desktop остаётся запущенным. При необходимости остановить вручную или запустить обычную конфигурацию A1.

```bash
docker --context desktop-linux compose -f docker-compose.yml -f docker-compose.serving.yml --profile serving stop vllm
unset A3_DTYPE A3_KV_DTYPE A3_PREFIX_FLAG A3_GPU_UTILIZATION A3_MAX_NUM_SEQS A3_BATCH_TOKENS A2_MAX_NUM_SEQS
# Возврат к конфигурации A1 по явной команде оператора
docker --context desktop-linux compose -f docker-compose.yml -f docker-compose.serving.yml \
  --profile serving up -d --no-deps --no-build --pull never --wait vllm
```

Для отката кода в `feature/v2-a3` получить SHA коммита A3 через `git log --oneline main..HEAD` и выполнить `git revert <SHA>`. Результаты в `results/serving/a3/` сохраняются отдельно.

Логи для разбора ошибки — `comparison.json`, `plan.json` и `weights-check.log`, а для упавшего слота `startup.log`, `runtime.log`, `runtime.json`, `runtime-engine.env`, `runtime-check.log`, `runtime-state.json`, `gpu-before.csv`, `benchmark.log`, `failure.kind` и `performance/*/summary.json` при наличии. Для ошибок качества добавить `quality-extraction.log`, `quality-contradictions.log` и сводки. Для падения тестов прислать traceback и итог pytest. Не передавать рабочий `.env`, токены или корпоративные документы.
