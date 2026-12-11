# E1.2.1 — интеграционная проверка Ollama

Тест запускает существующий `PublishedValidationGraph` с моделью `qwen2.5:7b-instruct` через OpenAI-совместимый API локальной Ollama. DOCX, опубликованный профиль, хранилище и ответы SQL формируются в памяти. Тест сравнивает отчёт с прогоном без агента и проверяет, что результат выполненного инструмента соответствует структурированному ответу модели.

## Запуск из Git Bash

Из корня репозитория в окружении с базовыми зависимостями установите опциональный пакет E1 и подготовьте локальную модель. Укажите адрес запущенной Ollama. Тест допускает только loopback-адрес с путём `/v1`.

```bash
./.venv312/Scripts/python.exe -m pip install -r requirements-e1.txt
ollama pull qwen2.5:7b-instruct
export OLLAMA_BASE_URL='http://127.0.0.1:11434/v1'

pytest_tmp="$(mktemp -d "$PWD/.pytest-e121-XXXXXX")" &&
pytest_tmp="$(cygpath -w "$pytest_tmp")" &&
RUN_EVIDENCE_AGENT_OLLAMA_TESTS=1 ./.venv312/Scripts/python.exe -m pytest \
  -q -p no:cacheprovider --basetemp "$pytest_tmp" -m external \
  tests/integration/test_evidence_agent_ollama.py::test_real_ollama_selects_and_executes_one_valid_tool
```

Для каждого запуска создавайте новый временный каталог. Явный `--basetemp` в рабочей папке позволяет обойти прежний каталог pytest, вызвавший `WinError 5`.

## Ожидаемый результат

При успешном прогоне pytest сообщает `1 passed`. Тест проверяет один структурированный HTTP-ответ, один выполненный вызов инструмента и сохранение `unknown` для конфликтующих значений. Модель может выбрать `evidence_lookup`, `requirement_inspection` или `human_review_request`. Для каждого выбора проверяется его результат. Отдельные unit-тесты подставляют неизвестные инструменты, лишние параметры, недоступные операции, подмену статусов и цитат, а также симулируют ошибку соединения для проверки fallback.

Внешний тест допускает один запрос без повторов, до 5 секунд на запрос к модели, до 256 токенов генерации и до 1024 символов в ответе. Холодная загрузка модели на локальном сервере может превысить бюджет. Внешний тест в этом случае завершится ошибкой, даже если граф корректно применит fallback. Тест использует JSON Schema через `response_format`. Нативный массив `tool_calls` проверяется отдельным контрактом провайдера и отклоняется. [Structured Outputs Ollama](https://docs.ollama.com/capabilities/structured-outputs)
