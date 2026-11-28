# Журнал этапов v2

## 28.11.2026 — A0

- База `13e2fc6`, ветка `feature/a0-serving-audit`.
- Проверены Windows Python 3.12.12, 199 тестов и покрытие 88,34%, совместимость зависимостей, Compose, 24 CPU/mock кейса, offline rescore и реальный GPU passthrough в Docker.
- Зафиксированы версия и модель для рассмотрения на A1, пределы ресурсов и методика сравнений. Запуск vLLM, загрузка модели и нагрузочные эксперименты относятся к последующим этапам.
- Артефакты — [baseline](A0_SERVING_BASELINE.md), [матрица](EXPERIMENT_MATRIX.md), [env-шаблон](.env.example).
