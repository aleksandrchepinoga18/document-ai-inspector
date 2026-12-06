import pytest
from pydantic import ValidationError

from backend.comparison.profiles import Rule
from backend.comparison.rules import evaluate


@pytest.mark.parametrize(("spec", "raw", "status"), [
    (dict(data_type="decimal", operation="range", minimum="22", maximum="24", unit="V"), "23 кВ", "mismatch"),
    (dict(data_type="decimal", operation="range", minimum="22", maximum="24", unit="V"), "24000 мВ", "match"),
    (dict(data_type="decimal", operation="maximum", maximum="2", unit="A"), "2,5 A", "mismatch"),
    (dict(data_type="decimal", operation="exact", expected="24", unit="V"), "24 W", "unknown"),
    (dict(data_type="identifier", operation="exact", expected="A-010/2"), "A-010/20", "mismatch"),
    (dict(data_type="text", operation="exact", expected="Поставка по заявке"), "Поставка по заявке", "match"),
    (dict(data_type="boolean", operation="exact", expected=False), "нет", "match"),
    (dict(data_type="date", operation="exact", expected="2026-12-05"), "2026-12-06", "mismatch"),
])
def test_typed_rules(spec, raw, status):
    rule = Rule(**spec)
    assert evaluate(rule.parse(raw), rule.declared())[0] == status


@pytest.mark.parametrize("spec", [
    dict(data_type="decimal", operation="range", minimum="4", maximum="3"),
    dict(data_type="decimal", operation="exact", expected=True),
    dict(data_type="decimal", operation="exact", expected="1e3"),
    dict(data_type="decimal", operation="exact", expected="2", unit="mA"),
    dict(data_type="boolean", operation="exact", expected="true"),
    dict(data_type="date", operation="exact", expected="2026-02-29"),
    dict(data_type="text", operation="exact", expected="text", script="return True"),
    dict(data_type="text", operation="python", expected="text"),
])
def test_invalid_rules(spec):
    with pytest.raises(ValidationError):
        Rule(**spec)


def test_missing_values_and_code_as_text():
    rule = Rule(data_type="text", operation="exact", expected="SELECT 1")
    assert rule.parse("не указано") is None
    assert rule.parse("—") is None
    assert rule.parse("SELECT 1") == rule.declared()
