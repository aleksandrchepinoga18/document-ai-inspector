# A2 — Нагрузочный benchmark и наблюдаемость

29 ноября 2026 года. Ветка `feature/v2-a2` от принятого A1 (`39ef897`). Экспериментальная конфигурация и код сбора первичных замеров зафиксированы в `ed2f58e`. Входы синтетические, нагрузка направлялась в отдельный приватный vLLM. [ТЗ v2](../../TECHNICAL_SPEC_V2.md#этап-a2-нагрузочный-benchmark-и-наблюдаемость) · [A1](A1_SERVING_SMOKE.md)

## Измеренный baseline

Windows, WSL2, Docker Desktop Linux Engine 29.8.0, RTX 3050 Laptop, 4096 MiB VRAM, драйвер 566.07. Runtime vLLM 0.8.5 V1, CUDA 12.4 в образе A1, Qwen2.5-0.5B-Instruct FP16 без квантования. Ревизия модели `eaa56b503cc0a8a4d15de1dd8bd2a7e95a716be2`. Контекст 2048 токенов, `max_num_seqs=4` во всех строках, `max_num_batched_tokens=2048`, `gpu_memory_utilization=0.70`, prefix cache выключен. Клиент и сервер работали в отдельных контейнерах в одной приватной сети. Лимиты сервера 2 CPU / 4 GiB, клиента 1 CPU / 512 MiB. [Serving config](../../docker-compose.serving.yml) · [Benchmark config](../../docker-compose.benchmark.yml)

| Профиль | Одновременно, факт | Успех | Вход / выход, токены на запрос | Запросов/с | Выходных токенов/с | p95 E2E, с | p95 TTFT, с | Пик VRAM, MiB |
|---|---:|---:|---|---:|---:|---:|---:|---:|
| Короткий C1 | 1 | 8/8 | 172 / 24 | 0,99 | 23,74 | 4,044 | 3,556 | 2207 |
| Короткий C2 | 2 | 12/12 | 172–173 / 24 | 2,66 | 63,88 | 0,900 | 0,110 | 2207 |
| Короткий C4 | 4 | 16/16 | 172–173 / 24 | 6,17 | 148,00 | 0,677 | 0,125 | 2229 |
| Средний C2 | 2 | 8/8 | 600–604 / 22–64 | 1,13 | 66,48 | 2,008 | 0,122 | 2229 |
| Длинный C1 | 1 | 4/4 | 1500–1502 / 68–72 | 0,57 | 40,24 | 1,962 | 0,142 | 2257 |

В пяти измерительных сериях прошли **48 из 48** запросов. В C4 gauge vLLM показал четыре одновременно выполнявшихся запроса. В наблюдениях sampling не было ожидающих запросов, серверная гистограмма очереди C4 зарегистрировала 16 наблюдений со средним около 0,017 мс. Средняя серверная E2E C4 — 0,614 с, средняя серверная TTFT — 0,062 с. Клиентские p50/p95/p99 E2E C4 — 0,646 / 0,677 / 0,677 с, p95 клиентской оценки TPOT — 26,24 мс на токен. Зафиксированные пики утилизации GPU — 36%, 46% и 49% для коротких C1/C2/C4, 59% в длинном профиле. Значения VRAM и утилизации — максимумы дискретных снимков, с интервалом около 1 с плюс время опроса.

Первый C1 содержит один измеренный хвостовой выброс около 4,04 с. Клиентские и серверные интервалы описывают разные границы операции, поэтому причина выброса по этим данным не установлена. Серии короткие и различаются числом запросов. p95/p99 часто совпадают с максимумом по правилу nearest rank. Устойчивый выигрыш, предел ёмкости, SLA и масштабирование на удалённой GPU остаются предметом следующих испытаний.

Первый запрос после запуска vLLM занял 1,680 с при TTFT 0,668 с. В измерительной фазе C1 p50 E2E составил 0,577 с, p50 TTFT — 0,044 с. Cold и warm разделены в исходном CSV.

![График пропускной способности и задержек A2](a2-evidence/serving-comparison.svg)

[Сводные данные прогонов в JSON](a2-evidence/summary.json) · [Измерения по запросам в CSV](a2-evidence/requests.csv)

## Методика и артефакты

- **Нагрузка.** Генератор создаёт те же сообщения для vLLM и Ollama при одинаковом профиле. Локальные серии различают короткий, средний и длинный ввод, лимиты вывода 24/64/128, общий и различающийся префикс. Закрытый цикл с фиксированной concurrency. Работник начинает следующий запрос после ответа или дедлайна предыдущего. Повторов запроса нет. Temperature 0, top-p 1 и seed 42. Профили remote поддерживают 1/2/4/8/16, до 1000 запросов на точку. Локальные профили ограничены C4. [Профили](../../evaluation/profiles/serving-a2.json) · [Генератор и runner](../../evaluation/serving_load.py)
- **Фазы.** `--cold` отправляет один запрос до warm-up после свежего запуска сервера. В этот интервал входит первый вызов генерации после инициализации, без старта Docker и загрузки модели. Cold и warm-up сохраняются в CSV отдельно. Процентили и throughput используют только фазу `measured`. Лимит output — потолок, фактическое число токенов берётся из streaming usage. `finish_reason=length` допустим при данном синтетическом задании.
- **Клиент.** E2E — время от начала HTTP операции до завершения обработки stream. `headers_seconds` — время до заголовков с сетевой и серверной составляющими. TTFT — время до первого SSE delta с непустым текстом. TPOT оценивается от первого до последнего видимого delta при совпадении числа таких событий с числом выходных токенов и минимум двух токенах. ITL отдельного токена, чистый transport latency и TPOT при пакетировании токенов в SSE остаются `not_measured`. p50/p95/p99 считаются nearest rank по успешным запросам. [Вычисления](../../evaluation/serving_load.py)
- **Сервер.** `/metrics` собирается напрямую по HTTP с приватного vLLM. Распределения `_sum` и `_count` снимаются до и после серии, их разность даёт число наблюдений и среднее. Отдельно сохраняются снимки KV-cache и gauge running/waiting. Running — число запросов engine, фактический размер CUDA batch не измерялся. Заполненность KV-cache C4 достигала около 0,96% по gauge. Счётчики попаданий в prefix cache и серверный TPOT были недоступны в измеренных сериях. [Сбор метрик](../../evaluation/serving_telemetry.py) · [Метрики vLLM 0.8.5](https://docs.vllm.ai/en/v0.8.5/serving/metrics.html)
- **Throughput и ошибки.** Req/s — завершённые успешные запросы за wall time серии. Tok/s — сумма input или output usage успешных запросов за тот же wall time. Если у успешного запроса нет usage, соответствующий токенный показатель не вычисляется. Ошибки и таймауты остаются в знаменателе error fraction. По явному OOM прекращается запуск новых запросов. Запланированные, начатые и пропущенные запросы считаются раздельно.
- **Файлы.** `results/serving/` содержит `manifest.json`, `summary.json`, `requests.csv`, `telemetry.json` и `gpu.csv` каждого прогона. Промпты, ответы и секреты не пишутся. JSON `null` и пустой CSV означают отсутствие измерения. Отчёт строится офлайн в SVG и может записать параметры, метрики и артефакты в локальный MLflow. Отдельные Prometheus и Grafana для baseline не требовались. [Отчёт и MLflow](../../evaluation/serving_report.py)

## Отказы и сквозной DOCX

- **Дедлайн под конкурентной нагрузкой.** Два запроса C2 с бюджетом 100 мс завершились `timeout`, успешных запросов 0/2. Ожидаемый код завершения benchmark — 1. Успешные latency отсутствуют.
- **Остановка и восстановление.** После `stop vllm` preflight вернул `runtime_unreachable` и записал отдельный артефакт со статусом `blocked`. Повторный `up --wait` подготовил службу за 49,01 с. Следующий C1 завершился 8/8, p95 E2E 2,839 с, p95 TTFT 0,104 с.
- **Ollama.** Между остановкой и перезапуском vLLM тот же короткий C1 на Ollama 0.40.18 с Qwen2.5:7b-instruct прошёл 8/8. Зафиксированы 172 входных и 24 выходных токена на запрос, 0,26 req/s, 6,28 выходных токенов/с, p95 TTFT 0,806 с. В этом сравнении отличаются модель, тип весов и расположение клиента. Числа относятся к конфигурациям целиком.
- **OOM.** На ноутбуке в измеренных профилях OOM не наблюдался. Принудительно исчерпывать VRAM не требовалось. Воспроизводимый тест подаёт синтетический ответ OOM при двух активных запросах и подтверждает остановку выдачи новых работ, учёт двух незапущенных запросов и сохранение метрик попыток. [Тесты нагрузки](../../tests/unit/test_serving_load.py)
- **DOCX.** Отдельный ASGI-прогон на Windows обработал три синтетических DOCX. Во всех HTTP 201 и правка `applied`. Клиентский интервал 0,808–0,869 с, метрика `check_document` 0,812–0,859 с, LLM worker выключен. Это измерение in-process transport с реальным subprocess проверки. Для сетевого DOCX-сценария предназначен параметр `--endpoint`, `--provider vllm` включает настроенного провайдера. Результаты сохраняются отдельно и не смешиваются с inference. При недоступности vLLM тест регрессии подтверждает доступность неизменного оригинала, исправленной копии и формального отчёта. [Измерения DOCX](a2-evidence/docx.json) · [DOCX CLI](../../evaluation/document_latency.py) · [Тест отказа](../../tests/integration/test_llm_api.py)
- **MLflow.** Шесть первичных прогонов записаны в локальную SQLite в эксперимент `serving-a2`, включая ожидаемый `FAILED` для timeout. Идентификаторы находятся в `results/serving/a2-report/tracking.json`.
- **Регрессия.** Python 3.12.12, `pytest -m 'not external'` — 212 passed, 3 deselected, покрытие backend 88,34%. Конфигурации базового и опционального Compose проверены. [CI](../../.github/workflows/ci.yml)

## Воспроизведение и остановка

Из корня проекта в PowerShell с заранее подготовленными артефактами A1. Запуск использует локальный неизменяемый образ и не скачивает веса. Имя контекста `desktop-linux` относится к проверенному Windows-стенду.

```powershell
$env:A2_MAX_NUM_SEQS = '4'
$a2Compose = @('--context','desktop-linux','compose','-f','docker-compose.yml','-f',
    'docker-compose.serving.yml','-f','docker-compose.benchmark.yml','--profile','serving','--profile','benchmark')
docker @a2Compose up -d --wait --wait-timeout 180 --no-deps --no-build vllm
if ($LASTEXITCODE -ne 0) { throw 'vLLM startup failed' }
$a2Metadata = @('--output','/evidence/a2-local','--git-sha',(git rev-parse HEAD),'--server-max-seqs','4',
    '--model-revision','eaa56b503cc0a8a4d15de1dd8bd2a7e95a716be2',
    '--image-digest','sha256:6cf9808ca8810fc6c3fd0451c2e7784fb224590d81f7db338e7eaf3c02a33d33')
docker @a2Compose run --rm -T --no-deps benchmark --profile local-c1 @a2Metadata --cold
if ($LASTEXITCODE -ne 0) { throw 'C1 failed; inspect summary before increasing concurrency' }
foreach ($a2Profile in 'local-c2','local-c4','local-medium','local-long') {
    docker @a2Compose run --rm -T --no-deps benchmark --profile $a2Profile @a2Metadata
    if ($LASTEXITCODE -ne 0) { throw "Profile failed: $a2Profile" }
}
docker @a2Compose run --rm -T --no-deps benchmark --profile failure-timeout @a2Metadata
docker @a2Compose stop vllm
Remove-Item Env:A2_MAX_NUM_SEQS
```

Для проверки восстановления повторить `local-c1` при остановленном vLLM, затем запустить его с `--wait` и повторить профиль. Отдельный Linux GPU-стенд может использовать тот же клиент в приватной сети и профили remote. Перед C8/C16 зафиксировать cap scheduler, GPU, модель и контекст стенда. Переходить к следующему уровню только после успешного предыдущего. Доступ к удалённому GPU для A2 не использовался.

```powershell
$a2Runs = Get-ChildItem results/serving/a2-local -Directory | Select-Object -ExpandProperty FullName
$env:MLFLOW_DISABLE_TELEMETRY = 'true'
$a2Db = (Join-Path (Get-Location) 'results/serving/a2-mlflow.db').Replace('\','/')
python -m evaluation.serving_report @a2Runs --output results/serving/a2-report --mlflow-uri "sqlite:///$a2Db"
python -m evaluation.document_latency --requests 3 --output results/serving/a2-docx-recheck.json
```

Без `--mlflow-uri` график и JSON создаются локально. Для Ollama выбрать уже установленную локальную модель и использовать тот же `--profile` с `--engine ollama --endpoint http://127.0.0.1:11434 --model <name>`. Содержимое сообщений совпадает. Tokenizer, chat template, формат весов и runtime могут отличаться. [Ollama OpenAI API](https://docs.ollama.com/api/openai-compatibility)

Остановка `vllm` освобождает GPU и сохраняет результаты. Docker Desktop остаётся запущенным. Базовый Compose и интерфейсы приложения сохраняют прежнее поведение. Для запуска A1 использовать обычный serving override, где лимит последовательностей по умолчанию равен 1.
