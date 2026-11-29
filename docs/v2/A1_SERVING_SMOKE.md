# A1 — Локальный vLLM serving

29 ноября 2026 года. Ветка `feature/v2-a1` основана на `origin/main` (`4da2c48`) с принятым A0. Эта конфигурация предназначена для синтетических данных на локальном стенде. [ТЗ v2](../../TECHNICAL_SPEC_V2.md#этап-a1-настоящее-on-prem-inference-serving) · [Baseline A0](A0_SERVING_BASELINE.md)

## Конфигурация

| Параметр | Значение |
|---|---|
| Runtime | vLLM 0.8.5, Linux amd64, V1. Образ `vllm/vllm-openai@sha256:6cf9808ca8810fc6c3fd0451c2e7784fb224590d81f7db338e7eaf3c02a33d33`. |
| Модель | `Qwen/Qwen2.5-0.5B-Instruct`, Apache-2.0, ревизия `eaa56b503cc0a8a4d15de1dd8bd2a7e95a716be2`. Имя API `qwen2.5-0.5b-a1`. FP16, без квантования, tokenizer и chat template из той же ревизии. |
| GPU и процесс | Одна NVIDIA GPU, 70% VRAM как бюджет vLLM, один активный sequence, до 2048 обрабатываемых за шаг токенов, нулевой CPU swap vLLM, eager mode, prefix caching выключен, seed 42. Лимит контейнера 2 CPU, 4 GiB RAM, 256 MiB shared memory. |
| Контекст и генерация | 2048 токенов суммарно. Первоначальный ориентир A0 — 512 токенов. Бюджет увеличен для системного промпта с JSON Schema и фрагментов DOCX. Smoke отправляет temperature 0, top-p 1, seed 42 и до 64 выходных токенов. Compose override задаёт прикладному API до 128 выходных токенов. Документный API сохраняет свой символьный лимит и обрабатывает отказ сервера при переполнении его токенного контекста. |
| Изоляция | Compose-профиль `serving`, модель смонтирована только на чтение, автоматический pull и скачивание из runtime отключены. vLLM в отдельной `internal` сети без публикации хостового порта. API присоединяется к ней через override и использует `http://vllm:8000/v1`. UI, MLflow и основной Dockerfile используют прежнюю конфигурацию. |

Конфигурация закрепляет версию для smoke. Для общей доступности сервиса требуется версия runtime, прошедшая проверку обновлений и advisories. [Compose override](../../docker-compose.serving.yml) · [Manifest образа](https://hub.docker.com/layers/vllm/vllm-openai/v0.8.5/images/sha256-6cf9808ca8810fc6c3fd0451c2e7784fb224590d81f7db338e7eaf3c02a33d33) · [CLI vLLM 0.8.5](https://docs.vllm.ai/en/v0.8.5/serving/openai_compatible_server.html) · [Ревизия Qwen](https://huggingface.co/Qwen/Qwen2.5-0.5B-Instruct/tree/eaa56b503cc0a8a4d15de1dd8bd2a7e95a716be2) · [Advisories vLLM](https://github.com/vllm-project/vllm/security/advisories)

## Измеренный результат на ноутбуке

**GPU smoke пройден.** Docker Desktop Linux Engine 29.8.0, RTX 3050 Laptop с 4096 MiB VRAM, драйвер 566.07. Внутри образа `torch.version.cuda` — 12.4. Docker inspect подтвердил закреплённый sha256 образа и размер 26 543 438 891 байт (≈24,72 GiB) по полю `Size`. SHA-256 локального файла весов совпал с ожидаемым.

| Проверка | Результат |
|---|---|
| `/health` до и после запроса, `/version`, `/v1/models` | HTTP 200, vLLM 0.8.5, ID `qwen2.5-0.5b-a1`. |
| `POST /v1/chat/completions`, `GET /metrics` | Оба HTTP 200. Ответ `{"status":"ready"}` прошёл строгую проверку, 36 входных и 6 выходных токенов. |
| Время | 106,453 с до readiness с локальными артефактами, включает запуск Compose и опрос health. 8,6473 с wall time первого запроса. |
| GPU память | runtime сообщил 0,9267 GiB на загрузку модели и ёмкость GPU KV-cache 81 472 токена. Снимок `nvidia-smi` после запроса — 2084/4096 MiB, пик не измерялся. |
| Изоляция | Статус контейнера healthy, опубликованных портов нет. |

Результаты относятся к одной последовательности. Ёмкость KV-cache получена из логов runtime. Фактический предел конкуренции и задержки под нагрузкой будут измеряться отдельно.

## Подготовка и запуск

Команды выполнять из корня репозитория в PowerShell с установленными зависимостями приложения и работающим Docker Desktop в режиме Linux. Перед подготовкой проверить место под образ, его распаковку и ~1 GB артефактов модели. Загружать их только после согласования. Повторный smoke использует уже локальные файлы.

```powershell
$a1Image = 'vllm/vllm-openai@sha256:6cf9808ca8810fc6c3fd0451c2e7784fb224590d81f7db338e7eaf3c02a33d33'
docker --context desktop-linux pull --platform linux/amd64 $a1Image
if ($LASTEXITCODE -ne 0) { throw 'Image pull failed' }
$a1ModelDir = 'models/a1-qwen2.5-0.5b-instruct'
$a1Source = 'https://huggingface.co/Qwen/Qwen2.5-0.5B-Instruct/resolve/eaa56b503cc0a8a4d15de1dd8bd2a7e95a716be2'
New-Item -ItemType Directory -Force -Path $a1ModelDir | Out-Null
foreach ($a1File in 'config.json','generation_config.json','tokenizer_config.json','tokenizer.json','vocab.json','merges.txt','model.safetensors') {
    $a1Target = Join-Path $a1ModelDir $a1File
    if (Test-Path -LiteralPath $a1Target) { continue }
    curl.exe --fail --silent --show-error --location --retry 2 --max-time 900 --output "$a1Target.part" "$a1Source/$a1File"
    if ($LASTEXITCODE -ne 0) { throw "Download failed: $a1File" }
    Move-Item -LiteralPath "$a1Target.part" -Destination $a1Target
}
python -m evaluation.serving_smoke --docker-context desktop-linux
```

Скрипт перед запуском проверяет SHA-256 весов (`fdf756fa7fcbe7404d5c60e26bff1a0c8b8aa1f72ced49e7dd0210fe288fb7fe`), ждёт health до 180 секунд и делает запрос из контейнера через его loopback. Проверяются `/health` до и после, `/version`, наличие ожидаемой модели в `/v1/models`, `/v1/chat/completions` и HTTP-статус `/metrics`. Допустимый ответ содержит ровно `{"status":"ready"}` и завершение `stop`. В stdout одна запись JSON с результатом, числом токенов, временем readiness и клиентским wall time. Код 1 возвращает стадию и машиночитаемую причину. Диагностика различает отсутствие артефактов, истечение времени, недоступность runtime, OOM контейнера и исчерпание памяти runtime. Тело запроса и логи сервера не печатаются скриптом. [Smoke](../../evaluation/serving_smoke.py)

На Linux использовать тот же CLI без `--docker-context` при настроенном контексте NVIDIA Docker. При проблеме запуска смотреть состояние и локальные диагностические логи только стенда с синтетическими данными.

```powershell
$a1Compose = @('--context','desktop-linux','compose','-f','docker-compose.yml','-f','docker-compose.serving.yml','--profile','serving')
docker @a1Compose ps -a vllm
docker @a1Compose logs --tail 80 vllm
```

## Проверка через приложение и откат

В фактическом прогоне синтетический `format_errors` прошёл через FastAPI в Windows, реальный LLM subprocess и `VLLMProvider`. Временный мост на loopback передал вызов внутреннему Docker-адресу `vllm:8000`. vLLM ответил HTTP 200, но завершил генерацию по лимиту (`finish_reason=length`, 1156 входных и 128 выходных токенов в контрольном повторе). API вернул HTTP 201, `llm.status=failed` с `incomplete_llm_response`, четыре формальных замечания, исправленную копию и сохранил отчёт. SHA-256 и скачивание оригинала проверены. Проверка установки полного стека Compose в этот прогон не входила.

На `semantic_consistent` (863 входных токена) лимит 128 также дал `length`. Контрольный повтор с лимитом 512 завершился `stop` после 172 токенов. Ответ отклонён схемой `SemanticResponse` с `invalid_llm_json`. Конфигурация сохраняет лимит 128 и строгую проверку. Увеличение бюджета вывода в этом опыте не обеспечило корректный документный ответ.

Для реального вызова из приложения запустить API/UI/MLflow с теми же файлами Compose после готовности vLLM. В UI выбрать синтетический пример и провайдер vLLM. Для документа с несколькими секциями API вызовет существующий `VLLMProvider`, проверит JSON, ID и цитаты и сохранит отчёт. Повтор с остановленным vLLM должен вернуть формальные замечания и доступные DOCX/отчёт. При недоступности порта, OOM или HTTP 5xx слой документа сохраняет `llm.status=failed` с безопасным кодом ошибки. Исходный SHA-256 и правки проверяются независимо. [Адаптер](../../backend/llm/providers.py) · [Документный pipeline](../../backend/pipeline/checker.py) · [Регрессия остановки vLLM](../../tests/integration/test_llm_api.py)

```powershell
docker @a1Compose up -d --no-build --pull never api ui mlflow
docker @a1Compose stop vllm
# Повторить синтетическую проверку в UI.
docker @a1Compose rm -f vllm
docker --context desktop-linux compose up -d --no-build --pull never api ui mlflow
```

Эти команды предполагают готовый образ приложения из обычного сценария развёртывания. Профиль не меняет named volumes. Штатный запуск использует только базовый Compose и штатные настройки провайдеров.

## Сравнение с Ollama и удалённый вариант

После остановки vLLM направить те же синтетические сообщения в уже установленную локальную модель. Ollama использует `/api/chat` с `num_ctx=2048`, `num_predict=64`, JSON format и тем же seed/temperature/top-p. vLLM использует OpenAI compatible API и JSON object mode. Сравнивать успешность контракта на одинаковом тексте. Системные шаблоны, tokenizer, размеры моделей, квантование и GPU offload могут различаться.

```powershell
python -m evaluation.serving_smoke --engine ollama --ollama-model qwen2.5:7b-instruct
```

Локальный Ollama 0.40.18 с уже установленной Qwen 2.5 7B Instruct (GGUF Q4_K_M) вернул `{"status":"ready"}`. Проверки списка моделей, completion и версии до/после вернули HTTP 200. Сервер сообщил 36 входных и 6 выходных токенов, клиент измерил 17,844 с для одного запроса. Это контроль совместимости на синтетическом тексте, без вывода о скорости движков при одинаковой модели.

Если ноутбук не проходит startup, следующий проверяемый шаг — Linux x86-64 с NVIDIA GPU с запасом VRAM (ориентир от 16 GiB), доступным драйвером и Docker GPU passthrough. Сначала повторить тот же образ, слепок модели, лимиты и команду smoke. На этом шаге меняется только стенд. Зафиксировать идентификатор образа, драйвер, runtime и результат. Увеличение модели и конкурентной нагрузки относится к A2.

## Регрессия и проверка конфигурации

- Windows Python 3.12.12, `pytest -m 'not external'` с порогом покрытия backend 80% — 205 passed, 3 deselected, 88,34%. Тест остановленного vLLM использует реальный LLM subprocess и недоступный loopback endpoint. Он проверяет HTTP 201, четыре формальных замечания, сохранение исходника, исправленной копии и отчёта, сверку обоих SHA-256.
- `docker compose config --quiet` принят для обычного запуска и опционального профиля. В итоговой конфигурации проверены private network, отсутствие опубликованного порта vLLM, read-only модель и внутренний URL провайдера. Docker CLI из sandbox предупредил о недоступном пользовательском `config.json`.
- Dockerfile, зависимости, маршруты документа и код `VLLMProvider` соответствуют базовой ревизии.
