"""Synthetic comparison cases with predeclared facts and expected decisions."""

from dataclasses import dataclass
from statistics import median

from evaluation.b1_corpus import Case, expected
from evaluation.c2_rag_evaluation import make_docx


VOLTAGE = "Напряжение"
CURRENT = "Максимальный ток"
PROTECTION = "Степень защиты"
FREQUENCY = "Частота вращения"
ARTICLE = "Артикул разъёма A-010/2"
VOLTAGE_24 = (VOLTAGE, "24 V", "24", "V")
CURRENT_2 = (CURRENT, "2 A", "2", "A")


def fixture(key, *fields, omit=()):
    data = make_docx("\n".join(f"{line[0]}: {line[1]}" for line in fields))
    gold = tuple(expected("/w:p", *line) for line in fields
                 if len(line) > 2 and line[0] not in omit)
    return Case(key, data, gold)


REFERENCES = {
    "spec_r1": fixture("spec_r1", (VOLTAGE, "18–20 V", ("18", "20"), "V", "range")),
    "spec_r2": fixture("spec_r2", (VOLTAGE, "22–24 V", ("22", "24"), "V", "range"),
                       (PROTECTION, "IP67", "IP67", None, "unspecified")),
    "annex": fixture("annex", (VOLTAGE, "от 0,022 кВ до 24 V", ("22", "24"), "V", "range")),
    "conflict": fixture("conflict", (VOLTAGE, "23–25 V", ("23", "25"), "V", "range")),
    "current": fixture("current", (CURRENT, "не более 2 A", "2", "A", "maximum")),
    "exclude": fixture("exclude", (FREQUENCY, "не применяется")),
    "lookalike": fixture("lookalike", ("Артикул разъёма A-010/20", "IP54", "IP54", None, "unspecified")),
    "foreign": fixture("foreign", (VOLTAGE, "12 V", "12", "V")),
}


@dataclass(frozen=True)
class Scenario:
    key: str
    title: str
    name: str
    source: Case
    mandatory: tuple[str, ...]
    expected: str
    kind: str = "numeric"
    situation: str = ""


def scenario(key, title, field, mandatory, decision, *, omit=False, name=None, **options):
    parameter = name or field[0]
    source = fixture(key, field, omit=(parameter,) if omit else ())
    return Scenario(key, title, parameter, source, mandatory, decision, **options)


SCENARIOS = (
    scenario("M01", "Верхняя граница напряжения и действующая редакция", VOLTAGE_24, ("spec_r2", "annex"), "match"),
    scenario("M02", "Нижняя граница и пересчёт мВ", (VOLTAGE, "22000 мВ", "22", "V"), ("spec_r2", "annex"), "match"),
    scenario("M03", "Ток ровно на пределе", (CURRENT, "2000 мА", "2", "A"), ("current",), "match"),
    scenario("M04", "Точный код IP67", (PROTECTION, "IP67", "IP67", None, "unspecified"),
             ("spec_r2",), "match", kind="identifier"),
    scenario("V01", "Превышение диапазона напряжения", (VOLTAGE, "24,01 В", "24.01", "V"),
             ("spec_r2", "annex"), "mismatch"),
    scenario("V02", "Ниже диапазона напряжения", (VOLTAGE, "21,99 В", "21.99", "V"),
             ("spec_r2", "annex"), "mismatch"),
    scenario("V03", "Ток выше предела", (CURRENT, "2500 мА", "2.5", "A"), ("current",), "mismatch"),
    scenario("V04", "IP66 вместо IP67", (PROTECTION, "IP66", "IP66", None, "unspecified"),
             ("spec_r2",), "mismatch", kind="identifier"),
    scenario("V05", "Известное превышение тока при пропуске кандидата B1",
             (CURRENT, "2,5 A", "2.5", "A"), ("current",), "mismatch", omit=True),
    scenario("U01", "Напряжение отсутствует в DOCX", CURRENT_2, ("spec_r2", "annex"), "unknown", name=VOLTAGE),
    scenario("U02", "Противоречащие требования, даже если значение попадает в оба диапазона", VOLTAGE_24,
             ("spec_r2", "conflict"), "unknown"),
    scenario("U03", "Нет ни одного назначенного эталона", VOLTAGE_24, ("missing",), "unknown"),
    scenario("U04", "Обязательное приложение указано, но отсутствует", VOLTAGE_24, ("spec_r2", "missing"), "unknown"),
    scenario("U05", "В привязке пропущено обязательное приложение", VOLTAGE_24,
             ("spec_r2", "annex"), "unknown", situation="incomplete_binding"),
    scenario("U06", "Похожая маркировка относится к другому компоненту", (ARTICLE, "IP67", "IP67", None, "unspecified"),
             ("lookalike",), "unknown", kind="identifier"),
    scenario("U07", "Единицы напряжения и тока несовместимы", (VOLTAGE, "2 A", "2", "A"),
             ("spec_r2", "annex"), "unknown"),
    scenario("U08", "UUID чужого проекта в привязке", VOLTAGE_24, ("spec_r2", "foreign"), "unknown"),
    scenario("N01", "В утверждённом эталоне частота явно исключена",
             (FREQUENCY, "50 Hz", "50", "Hz"), ("exclude",), "not_applicable"),
    scenario("A01", "Запрос к чужому проекту с проверенной identity", VOLTAGE_24, ("foreign",),
             "error:403", situation="foreign_project"),
    scenario("A02", "ACL отозван сразу после штатного Hybrid Retrieval", CURRENT_2, ("current",),
             "error:409", situation="acl_change"),
    scenario("A03", "Эталон архивирован сразу после штатного Hybrid Retrieval", VOLTAGE_24, ("annex",),
             "error:409", situation="archive"),
)


def summarize(rows):
    eligible = [row for row in rows if not row["expected"].startswith("error:")]
    tp = sum(row["expected"] == row["actual"] == "mismatch" for row in eligible)
    fp = sum(row["expected"] != "mismatch" and row["actual"] == "mismatch" for row in eligible)
    fn = sum(row["expected"] == "mismatch" and row["actual"] != "mismatch" for row in eligible)
    timings = {}
    for key in ("total", "upload", "b1", "comparison", "retrieval", "embedding_http", "qdrant_query", "postgres_sql"):
        values = [row["ms"][key] for row in rows if key in row["ms"]]
        if values:
            timings[key] = {"samples": len(values), "median_ms": median(values), "max_ms": max(values)}
    return {
        "quality_cases": len(eligible), "tp": tp, "fp": fp, "fn": fn,
        "precision": tp / (tp + fp) if tp + fp else None,
        "recall": tp / (tp + fn) if tp + fn else None,
        "unknown": sum(row["actual"] == "unknown" for row in eligible),
        "no_result": sum(row["actual"] == "no_result" for row in eligible),
        "false_matches": [row["key"] for row in eligible if row["actual"] == "match" and row["expected"] != "match"],
        "timings": timings,
    }
