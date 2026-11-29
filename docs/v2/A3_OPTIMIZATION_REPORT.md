# A3 — Оптимизация inference и честное сравнение

**A3 завершён по сохранённым артефактам.** Основная конфигурация — vLLM V1 с FP16 и KV cache `auto`. FP8 KV-cache в изолированном V0 показал предварительное ускорение. Качество на DOCX не подтверждено, поэтому FP8 остаётся экспериментальным и для основной конфигурации не рекомендуется. [Основной Compose](../../docker-compose.serving.yml) · [ТЗ v2](../../TECHNICAL_SPEC_V2.md#этап-a3-оптимизация-inference-и-честное-сравнение) · [Измерения A2](A2_PERFORMANCE_REPORT.md)

Итоговая сверка выполнена офлайн в `feature/v2-a3` от принятой A2 на `cbf25c7`. Ранее в A3 выполнены 19 адресных тестов. При закрытии этапа пересчитаны сохранённые сравнения и метрики качества. Docker, полный pytest и новые GPU-прогоны при этой сверке не запускались.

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

## Итоговое сравнение прогонов

На RTX 3050 Laptop 4 GiB, vLLM 0.8.5 и Qwen2.5-0.5B-Instruct сохранены девять измеренных серий и один заблокированный прогон. В каждой измеренной серии три парных повтора по 32 успешных прогретых запроса на вариант в каждом повторе. Cold и warm-up исключены. В таблице указаны средние по трём повторам. p95 E2E усреднён по отдельным повторам. В скобках 95% bootstrap-интервал парной разницы tuned − baseline. При трёх парах интервалы разведочные. Серии следует интерпретировать в пределах этой нагрузки и GPU.

| Прогон | Движок | req/s, baseline → tuned [Δ] | p95 E2E, с, baseline → tuned [Δ] | Вывод |
|---|---|---|---|---|
| [`prefix-shared-01`](../../results/serving/a3/prefix-shared-01/comparison.json) | V1 | 1.824 → 1.999 [−0.472, 0.891] | 3.582 → 2.675 [−3.413, 1.952] | Оба интервала включают ноль |
| [`prefix-unique-01`](../../results/serving/a3/prefix-unique-01/comparison.json) | V1 | 1.913 → 2.062 [−0.139, 0.401] | 3.626 → 2.617 [−1.813, −0.018] | p95 ниже в этой серии, выигрыш по req/s не подтверждён |
| [`scheduler-seqs-01`](../../results/serving/a3/scheduler-seqs-01/comparison.json) | V1 | 1.665 → 0.990 [−0.771, −0.548] | 2.929 → 4.952 [1.069, 2.993] | При C4 лимит в две последовательности увеличил очередь и задержку |
| [`scheduler-tokens-01`](../../results/serving/a3/scheduler-tokens-01/comparison.json) | V1 | 1.990 → 2.017 [−0.125, 0.298] | 2.934 → 2.313 [−2.166, 0.607] | Оба интервала включают ноль |
| [`kv-budget-01`](../../results/serving/a3/kv-budget-01/comparison.json) | V1 | 1.866 → 1.842 [−0.211, 0.138] | 2.473 → 2.663 [−0.421, 0.544] | Средний наблюдавшийся пик VRAM 2278 → 1989 MiB, ёмкость KV 81 472 → 53 504 токенов |
| [`output-budget-01`](../../results/serving/a3/output-budget-01/comparison.json) | V1 | 1.950 → 3.938 [1.827, 2.258] | 2.359 → 1.107 [−1.392, −1.168] | На повтор выдано 2048 → 1024 токена. Качество при лимите 32 не измерялось |
| [`dtype-bf16-01`](../../results/serving/a3/dtype-bf16-01/comparison.json) | V1 | 1.842 → 1.612 [−0.624, −0.009] | 2.779 → 3.228 [−0.991, 2.141] | Пропускная способность снизилась, качество не измерялось |
| [`kv-fp8-01`](../../results/serving/a3/kv-fp8-01/comparison.json) | V1 | — | — | `experiment_blocked`: ошибка поддержки `--kv-cache-dtype` при `VLLM_USE_V1=1` |
| [`kv-fp8-v0-01`](../../results/serving/a3/kv-fp8-v0-01/comparison.json) | V0 | 1.753 → 2.033 [0.019, 0.536] | 4.845 → 2.511 [−3.752, −1.327] | Первая V0-серия, без проверки качества |
| [`kv-fp8-v0-quality-02`](../../results/serving/a3/kv-fp8-v0-quality-02/comparison.json) | V0 | 1.882 → 2.060 [−0.047, 0.559] | 2.853 → 2.259 [−2.111, 0.329] | Предварительно +9.4% req/s и −20.8% p95. Оба интервала включают ноль. Качество не подтверждено |

При снижении output cap пропускная способность по выходным токенам составила 124.83 → 126.03 токена/с, интервал разницы [−6.74, 14.46]. Рост req/s сопровождается сокращением объёма ответа вдвое. Сравнения FP8 изолируют формат KV cache внутри V0/XFormers. В серии с проверкой качества V0 выделил 9655 → 19 310 CUDA-блоков KV на каждом повторе при одинаковом наблюдаемом пике VRAM 3123 MiB. Сравнение производительности FP8 V0 с основным FP16 V1 в этой матрице отсутствует. [Лог V0 FP16](../../results/serving/a3/kv-fp8-v0-quality-02/01-baseline/runtime.log) · [Лог V0 FP8](../../results/serving/a3/kv-fp8-v0-quality-02/01-tuned/runtime.log) · [Лог заблокированного FP8 V1](../../results/serving/a3/kv-fp8-01/01-tuned/runtime.log)

## Разбор 24 DOCX-кейсов FP8

В обоих вариантах использованы одинаковые 24 DOCX, промпт, matcher v2 и лимит в 512 выходных токенов, с одной попыткой на кейс. Все 48 ответов были отклонены до проверки цитат и классификации. Сохранённые кейсы и сводки доступны для [FP16](../../results/serving/a3/kv-fp8-v0-quality-02/01-baseline/quality/contradictions/real-660cf8cb198844afb1aa26861eb62f41/cases.json) и [FP8](../../results/serving/a3/kv-fp8-v0-quality-02/01-tuned/quality/contradictions/real-2ccb1a902be044a59555dc2714bd62ce/cases.json).

- **JSON** — `invalid_llm_json`. Парсинг или проверка схемы отклонили ответ. В сохранённых результатах обе причины имеют один код.
- **Неполный** — `incomplete_llm_response`. Провайдер отклонил ответ по признаку незавершённой генерации, отказа модели или вызова инструмента. Исходный ответ и `finish_reason` для отдельных кейсов не сохранены, поэтому точная подпричина неизвестна. [Обработка ответа LLM](../../backend/llm/providers.py)

| Кейс | FP16 KV | FP8 KV |
|---|---|---|
| `positive-payment` | JSON | Неполный |
| `positive-budget` | Неполный | JSON |
| `positive-deadline` | JSON | JSON |
| `positive-owner` | JSON | Неполный |
| `positive-retention` | Неполный | Неполный |
| `positive-access` | JSON | Неполный |
| `positive-frequency` | JSON | Неполный |
| `positive-warranty` | JSON | Неполный |
| `positive-staff` | JSON | Неполный |
| `positive-currency` | JSON | Неполный |
| `positive-approval` | JSON | JSON |
| `positive-storage` | Неполный | Неполный |
| `negative-same` | Неполный | Неполный |
| `negative-objects` | Неполный | Неполный |
| `negative-phases` | JSON | JSON |
| `negative-conditions` | JSON | Неполный |
| `negative-history` | JSON | Неполный |
| `negative-units` | JSON | Неполный |
| `negative-subset` | Неполный | JSON |
| `negative-unrelated` | JSON | JSON |
| `ambiguous-days` | Неполный | JSON |
| `ambiguous-approximate` | JSON | Неполный |
| `ambiguous-scope` | JSON | Неполный |
| `ambiguous-draft` | JSON | JSON |
| **Всего** | **17 JSON, 7 неполных** | **8 JSON, 16 неполных** |

Таймаутов и ошибок API или транспорта по сохранённым кодам — 0 в каждом варианте. Все отказы относятся к технической пригодности ответа модели. Проверка grounding/citation не выполнялась ни для одного ответа, и принятых классификаций нет. Поэтому частоты ошибок цитирования и классификации среди пригодных ответов определить невозможно.

## Проверка метрик

Повторный расчёт по `cases.json` совпал со всеми полями сохранённых сводок. Независимый подсчёт подтвердил три ключевые метрики. [Агрегация метрик](../../evaluation/metrics.py)

| Метрика | FP16 | FP8 | Как получено |
|---|---:|---:|---|
| `failed_case_count` | 24 | 24 | Все 24 строки имеют статус, отличный от `completed`. Включены 12 positive, 8 negative и 4 ambiguous |
| `contradiction_f1` | 0.0 | 0.0 | Для event F1 исключены только ambiguous. TP/FP/FN = 0/0/12, поскольку отсутствуют принятые предсказания и пропущены 12 эталонных событий |
| `references_valid_rate` | 0.0 | 0.0 | 0 строк с `references_valid=true` из 24. У всех строк `references_valid=null`. Условная валидность среди проверенных ссылок не определена |
| `extraction_exact_and_grounded` | 3/6 | 4/6 | Число `passed` в отдельных синтетических extraction-пробах |

В DOCX-сводке поле называется `references_valid_rate`, в `comparison.json` — `valid_references_rate`. Нулевые F1 и доля валидных ссылок корректно отражают провал сквозной проверки. Для сравнения собственно качества классификации или цитат пригодных ответов нет. Разница в один кейс extraction на шести примерах не подтверждает качество на DOCX. Дефекта формул не обнаружено, адресные тесты не потребовались.

## Следующие действия

1. При следующей разрешённой проверке сохранять по каждому кейсу безопасные диагностические поля `finish_reason`, факт вызова инструмента или отказа, количество выходных токенов и категорию ошибки парсинга или схемы. Это позволит различить причины без хранения текста документов.
2. Получить DOCX-прогон с пригодными ответами при одинаковых настройках модели, промпта и лимита в обоих вариантах V0. Представить вместе частоту технических отказов, сквозные метрики и качество среди обработанных кейсов. Сохранить строгий контроль JSON, цитат и классификации.
3. После подтверждения качества согласовать новые повторы производительности, прежде чем пересматривать основной FP16/V1 baseline. Текущий вывод опирается на три пары на серию, одну проверку качества на вариант и один локальный GPU.

## Команды Git Bash для будущих прогонов

В текущую офлайн-приёмку эти команды не входят. Для неё используйте команды в конце отчёта.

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
bash scripts/run-a3.sh prefix-shared prefix-shared-next 3
```

Ожидается шесть слотов, по три повтора на каждую конфигурацию. В нечётных повторах порядок baseline → tuned, в чётных — tuned → baseline. Каждый слот пересоздаёт vLLM, проверяет health, записывает конфигурацию процесса, выполняет холодный и прогретый замеры, сохраняет непересекающиеся артефакты. В конце появится `results/serving/a3/prefix-shared-next/comparison.json` со статусом `measured` либо `experiment_blocked` и причиной, если серия не завершилась. При повторном запуске выбрать новый тег.

Остальные строки запускать по одной, заменяя название эксперимента и тег. Для вывода о качестве и перед интерпретацией квантования включить отдельную проверку. Она требует уже собранный общий образ приложения. Если его нет, сборку выполняет оператор. GPU включается только у vLLM и обычного benchmark-контейнера. Приложение запускается как разовый Compose run без публикации портов.

```bash
docker --context "$DOCKER_CONTEXT_A3" compose build api  # только если образ приложения отсутствует
A3_QUALITY=1 bash scripts/run-a3.sh kv-fp8 kv-fp8-v0-quality-next 3
# Повторный анализ уже собранных файлов без Docker и inference
"$PYTHON" -m evaluation.serving_tuning compare --run-dir results/serving/a3/kv-fp8-v0-quality-next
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

## Ручная офлайн-приёмка в Git Bash

Команды читают исходные JSON и пересчитывают результаты в памяти. Для проверки нужны локальные артефакты в `results/serving/a3/` и существующая `.venv312`. Ссылки на результаты указывают на локальные файлы, которые Git игнорирует.

```bash
cd '/c/workplace/AI_ Inspector_doc' &&
test "$(git branch --show-current)" = feature/v2-a3 &&
git diff --check origin/main &&
PYTHONDONTWRITEBYTECODE=1 .venv312/Scripts/python.exe - <<'PY'
from collections import Counter
import json
from pathlib import Path

from evaluation.metrics import aggregate
from evaluation.serving_tuning import compare

root = Path("results/serving/a3")

def read(path):
    return json.loads(path.read_text(encoding="utf-8"))

tags = (
    "prefix-shared-01", "prefix-unique-01", "scheduler-seqs-01",
    "scheduler-tokens-01", "kv-budget-01", "output-budget-01", "dtype-bf16-01",
    "kv-fp8-01", "kv-fp8-v0-01", "kv-fp8-v0-quality-02",
)
for tag in tags:
    directory = root / tag
    saved = read(directory / "comparison.json")
    replay = compare(directory)
    expected = "experiment_blocked" if tag == "kv-fp8-01" else "measured"
    assert replay["status"] == saved["status"] == expected, tag
    if expected == "measured":
        assert replay["paired_metrics"] == saved["paired_metrics"], tag
        assert replay["quality"] == saved["quality"], tag
    print(tag, expected)

legacy_log = (root / "kv-fp8-01/01-tuned/runtime.log").read_text(encoding="utf-8")
assert "VLLM_USE_V1=1 is not supported with --kv-cache-dtype" in legacy_log

quality = root / "kv-fp8-v0-quality-02"
for arm, bad_json, incomplete, exact in (("baseline", 17, 7, 3), ("tuned", 8, 16, 4)):
    folder = quality / f"01-{arm}" / "quality"
    summary_path, = folder.glob("contradictions/*/summary.json")
    rows = read(summary_path.with_name("cases.json"))
    metrics = aggregate(rows)
    assert metrics == read(summary_path)["metrics"], arm
    assert len({row["document_id"] for row in rows}) == len(rows) == 24, arm
    assert Counter(row["error_code"] for row in rows) == {
        "invalid_llm_json": bad_json, "incomplete_llm_response": incomplete,
    }, arm
    failed = sum(row["status"] != "completed" for row in rows)
    assessed = [row for row in rows if row["kind"] != "ambiguous"]
    tp, fp, fn = (sum(row[key] for row in assessed) for key in ("tp", "fp", "fn"))
    references = sum(row["references_valid"] is True for row in rows) / len(rows)
    assert failed == metrics["failed_case_count"] == 24, arm
    assert (tp, fp, fn) == (0, 0, 12), arm
    assert 2 * tp / (2 * tp + fp + fn) == metrics["f1"] == 0.0, arm
    assert references == metrics["references_valid_rate"] == 0.0, arm
    assert all(row["references_valid"] is None for row in rows), arm
    assert metrics["api_error_count"] == 0, arm
    extraction = read(folder / "extraction.json")
    assert len(extraction["cases"]) == 6, arm
    assert sum(row["passed"] for row in extraction["cases"]) == extraction["exact_and_grounded"] == exact, arm
    print(f"{arm}: 24 failures ({bad_json} JSON, {incomplete} incomplete), extraction {exact}/6")
PY
```

Ожидается девять строк с `measured`, одна с `experiment_blocked` и две строки качества с 24 отказами на вариант. Офлайн-проверку можно прервать через Ctrl+C. При расхождении приложить вывод команды, `plan.json` и `comparison.json` нужной серии. Для DOCX приложить соответствующие `cases.json` и `summary.json`, для заблокированного запуска — `01-tuned/runtime.log`.
