# C2.4.4. Авторитетный манифест эталонов

Миграция `0005_comparison_manifest` добавляет манифест к существующему реестру C1. Один манифест соответствует ключу `project_id + authority + scope`. Он имеет постоянный UUID и указатель на действующую опубликованную ревизию.

| Объект | Назначение |
|---|---|
| `reference_comparison_manifests` | Ключ области, UUID манифеста и номер действующей ревизии |
| `reference_comparison_revisions` | Аудит публикации, включая номер и статус, время PostgreSQL, имя и OID оператора, количество требований и связей с версиями |
| `reference_comparison_items` | Стабильный UUID требования, точные имена входного и эталонного параметров, тип сравнения |
| `reference_comparison_versions` | Обязательные версии для каждого требования, закреплённые внешними ключами на версии C1 |
| `reference_comparison_requirements` | Представление действующего снимка для чтения из Comparison Logic |

Полный набор публикуется одной операцией. Каждая публикация добавляет историческую ревизию, а указатель переключается после записи всех строк. Предыдущие ревизии сохраняют исходные требования и ссылки. При первом выпуске ожидаемая ревизия отсутствует. При замене передаётся номер текущей, при конфликте функция возвращает 409. Публикация черновиков манифеста в этом интерфейсе не предусмотрена.

## Публикация и полномочия

Функция `reference_publish_manifest` проверяет `session_user` по существующей таблице `reference_policy_operators` и требует персональную ограниченную роль C2. Доверенный администратор выдаёт этому логину `EXECUTE` отдельно для новой функции, по тому же принципу, что и для политики. `PUBLIC` и `c1_runtime` не получают право вызова. Runtime имеет `SELECT` на представление, прямой доступ к базовым таблицам манифеста закрыт. После обновления выделенной БД штатный `grant-runtime` применяет эти права.

Публикация проверяет, что каждая указанная версия утверждена, принадлежит проекту, имеет действующую опубликованную политику в той же области и хотя бы одного читателя по ACL. Блокировки логических документов совпадают с C1/C2 и защищают проверку от параллельного архивирования и обновления политики. Права конкретного читателя проверяются при сравнении. Набор обязательных требований задаёт оператор.

## Сравнение и повторное использование

Начальный и финальный контроль читают манифест и допуск версий в двух отдельных коротких транзакциях `REPEATABLE READ`. Внутри каждой транзакции данные относятся к одному снимку. Смена манифеста, хеша, версии политики или допуска между снимками прерывает операцию. Ошибка PostgreSQL также прерывает операцию.

`compare_document()` возвращает `ComparisonReport` со строками по требованиям, итоговым статусом и признаком `complete`. Если часть требований не подтверждена, итоговый статус — `unknown`, предварительные `match` заменяются на `unknown`, а доказанные `mismatch` остаются в своих строках. Внутри одного требования недостаток обязательного источника блокирует вывод, так как этот источник мог содержать конкурирующее требование.

Для вердикта, сохранённого доверенным сервером, вызывайте `revalidate_comparison()` непосредственно перед повторным использованием. Проверка охватывает весь манифест и его набор допущенных версий, включая версии, по которым в результате нет цитаты. `revalidate_references()` проверяет отдельно только ссылки на доказательства.

Остаётся окно между финальным SQL-снимком и использованием результата. Исторический снимок сохраняет состав требований, но сам по себе не подтверждает, что политика и ACL всё ещё действуют. Полнота по смыслу зависит от уполномоченного оператора, который составляет перечень. База проверяет его структуру, точные версии и правила публикации. Поддерживаемые форматы извлечения совпадают с C2.4.3.

## Результат проверки

На временной PostgreSQL прошли публикация и конкурентная замена, сохранение истории, ограничения runtime, отказ для недопустимых версий и чтение только завершённого снимка. Повторены 21 сценарий C2.4.3. SHA‑256 входов, ожидаемые и фактические статусы совпали с предыдущим прогоном. На 18 сценариях качества получены TP 5, FP 0, FN 0, 8 `unknown`, без пропавших строк. Архивирование, изменение ACL и публикация новой ревизии после retrieval дали 409. Отдельно отклонён повторный показ сохранённого вердикта после смены манифеста. В сценариях с отсутствующим приложением оно публикуется в комплекте, затем архивируется. Публикация чужой версии проверяется отдельно и отклоняется. [Исходные результаты](c2-evidence/comparison-evaluation-c244-run.json)

## Проверка через Git Bash

Тестовой PostgreSQL нужна отдельная база с именем на `_test`. Если установлен PostgreSQL 18, временный экземпляр можно поднять из Git Bash. Команды запускаются из корня проекта.

```bash
pg_bin='/c/Program Files/PostgreSQL/18/bin'
pg_scratch="$(mktemp -d)"
pg_data="$(cygpath -w "$pg_scratch/data")"
pg_log="$(cygpath -w "$pg_scratch/postgres.log")"
pg_secret="$(./.venv312/Scripts/python.exe -c 'import secrets; print(secrets.token_hex(16))' | tr -d '\r')"
printf '%s\n' "$pg_secret" > "$pg_scratch/password"
pg_password_file="$(cygpath -w "$pg_scratch/password")"
"$pg_bin/initdb.exe" -D "$pg_data" -U scratchadmin --encoding=UTF8 --locale=C \
  --auth=scram-sha-256 --pwfile="$pg_password_file"
"$pg_bin/pg_ctl.exe" -D "$pg_data" -l "$pg_log" -o '-h 127.0.0.1 -p 16457' -w start
trap '"$pg_bin/pg_ctl.exe" -D "$pg_data" -m fast -w stop' EXIT
PGPASSWORD="$pg_secret" "$pg_bin/createdb.exe" -h 127.0.0.1 -p 16457 -U scratchadmin inspector_c244_test
export C1_TEST_DATABASE_URL="postgresql+psycopg://scratchadmin:${pg_secret}@127.0.0.1:16457/inspector_c244_test"
```

Для ранее подготовленной выделенной базы введите её DSN. Тестовой учётной записи нужны права создавать тестовые роли и схему. Фикстура применяет миграции в новой схеме и удаляет только её и созданные роли.

```bash
if [[ -z "${C1_TEST_DATABASE_URL:-}" ]]; then
  read -rsp 'DSN временной PostgreSQL (_test): ' C1_TEST_DATABASE_URL
  printf '\n'
fi
export C1_TEST_DATABASE_URL
export PYTHONDONTWRITEBYTECODE=1
scratch="$(mktemp -d)"
pytest_tmp="$(cygpath -w "$scratch/pytest")"

./.venv312/Scripts/python.exe -m pytest -q -p no:cacheprovider --basetemp "$pytest_tmp" \
  tests/unit/test_reference_comparison.py
./.venv312/Scripts/python.exe -m pytest -q -p no:cacheprovider --basetemp "$pytest_tmp" \
  -m external tests/integration/test_reference_postgres.py -k 'manifest and not evaluation'
```

Для повторения 21 сценария в отдельном терминале запустите имеющийся образ Qdrant. Ввод Ollama использует уже установленную модель.

```bash
MSYS2_ARG_CONV_EXCL='*' docker run --pull=never --rm --name inspector-c244-qdrant \
  --tmpfs /qdrant/storage -p 127.0.0.1:16337:6333 qdrant/qdrant:v1.18.3
```

В терминале с test DSN задайте настройки сервисов и выполните тест.

```bash
export REFERENCE_QDRANT_TEST_URL=http://127.0.0.1:16337
export REFERENCE_OLLAMA_TEST_URL=http://127.0.0.1:11434
export REFERENCE_OLLAMA_TEST_MODEL=nomic-embed-text:latest
export REFERENCE_OLLAMA_TEST_DIGEST=0a109f422b47e3a30ba2b10eca18548e944e8a23073ee3f3e947efcf3c45e59f
export REFERENCE_COMPARISON_EVALUATION_OUTPUT="docs/v2/c2-evidence/comparison-evaluation-local.json"
./.venv312/Scripts/python.exe -m pytest -q -p no:cacheprovider --basetemp "$pytest_tmp" \
  -m external tests/integration/test_reference_postgres.py::test_comparison_evaluation
```

Для ручной публикации в подготовленной отдельной базе используйте личный DSN оператора. Администратор выдаёт `GRANT EXECUTE ON FUNCTION public.reference_publish_manifest(uuid, text, text, bigint, jsonb) TO operator_role` в схеме реестра. Назначение оператора проекту и версий проекту выполняется существующим способом. [Модель полномочий C2](C2_RETRIEVAL_POLICY.md)

Файл `requirements.json` содержит массив записей вида:

```json
[
  {
    "requirement_id": "4ced3a0a-5e1e-45bd-a2ea-fedd016a587f",
    "input_name": "Напряжение",
    "reference_name": "Напряжение",
    "kind": "numeric",
    "version_ids": ["9d7110ee-99cf-47e1-a26f-7e0548567c63"]
  }
]
```

Подставьте UUID утверждённых версий тестового реестра и UUID проекта.

```bash
read -rsp 'DSN оператора C2 в тестовой БД: ' REFERENCE_POLICY_DATABASE_URL
printf '\n'
export REFERENCE_POLICY_DATABASE_URL
read -rp 'UUID тестового проекта: ' comparison_project
./.venv312/Scripts/python.exe -m backend.comparison.admin \
  --project-id "$comparison_project" --authority contract --scope controller \
  --requirements requirements.json
```

Для следующей публикации добавьте, например, `--expected-manifest-revision 1` и укажите полный набор требований новой ревизии.
