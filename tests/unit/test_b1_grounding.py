import pytest
from pydantic import ValidationError

from backend.extraction.grounding import SourceRefError, ground, normalize, resolve_source_ref
from backend.extraction.schemas import CandidateResponse, Source, SourceRefCandidate
from evaluation.b1_corpus import expected


@pytest.mark.parametrize(("raw", "value", "unit", "limit"), [
    ("−20…+50 °C", {"kind": "range", "minimum": "-20", "maximum": "50"}, "°C", "range"),
    ("от 50 Гц до 0,06 kHz", {"kind": "range", "minimum": "50", "maximum": "60"}, "Hz", "range"),
    ("≥0,22 кВ", {"kind": "number", "value": "220"}, "V", "minimum"),
    ("не более 250 мА", {"kind": "number", "value": "0.25"}, "A", "maximum"),
    ("2.000 W.", {"kind": "number", "value": "2"}, "W", "exact"),
    ("3", {"kind": "number", "value": "3"}, None, "exact"),
    ("IP54", {"kind": "text", "value": "IP54"}, None, "unspecified"),
])
def test_normalization(raw, value, unit, limit):
    assert normalize(raw) == (value, unit, limit)


@pytest.mark.parametrize("value", [
    "—", "не указана", "нет данных", "N/A", "TBD", "В", "220 неизвестных",
    "<220 V", "не 220 V", "220 или 230 В", "50–30 Гц", "10 A–20 V", "220 ± 5 V",
])
def test_unsupported_values_are_never_reinterpreted(value):
    assert normalize(value) is None


@pytest.mark.parametrize(("overrides", "reason", "confirmed"), [
    ({"source_id": "made-up"}, "unknown_or_uncitable_source", False),
    ({"quote": "Voltage: 221 V"}, "quote_not_found", False),
    ({"quote": "220 V"}, "incomplete_claim", True),
    ({"name": "Frequency"}, "name_or_raw_mismatch", True),
    ({"raw_value": "22 V"}, "name_or_raw_mismatch", True),
    ({"unit": "W"}, "normalization_mismatch", True),
    ({"limit": "minimum"}, "normalization_mismatch", True),
    ({"normalized_value": {"kind": "text", "value": "220 V"}}, "normalization_mismatch", True),
])
def test_independent_grounding(overrides, reason, confirmed):
    field = expected("/w:p", "Voltage", "220 V", "220", "V")
    candidate = type(field).model_validate({**field.model_dump(), **overrides})
    source = Source(id=field.source_id, order=0, kind="paragraph", text="Voltage: 220 V", citable=True)
    result = ground(candidate, {source.id: source})
    assert result.status == "rejected"
    assert result.quote_confirmed is confirmed
    assert result.rejection == reason
    assert result.normalized_value == candidate.normalized_value


def test_partial_range_and_repeated_quote_are_rejected():
    candidate = expected("/w:p", "Напряжение", "220 V", "220", "V")
    source = Source(id=candidate.source_id, order=0, kind="paragraph", citable=True,
                    text="Напряжение: 220 V–240 V")
    assert ground(candidate, {source.id: source}).rejection == "incomplete_claim"
    source.text = candidate.quote + "\n" + candidate.quote
    assert ground(candidate, {source.id: source}).rejection == "ambiguous_quote_offset"


def test_schema_requires_discriminator_keys_and_non_coerced_values():
    candidate = expected("/w:p", "Ток", "220 A", "220", "A").model_dump()
    for modified in [
        {**candidate, "normalized_value": {"kind": "number", "value": 220}},
        {**candidate, "status": "verified"},
        {key: value for key, value in candidate.items() if key != "unit"},
    ]:
        with pytest.raises(ValidationError):
            CandidateResponse.model_validate({"fields": [modified]})


def test_source_ref_copies_the_only_exact_line_and_preserves_its_offsets():
    original = "Note\n  Voltage\t= 220 V  \nVoltage = 230 V"
    source = Source(id="xpath", order=0, kind="paragraph", text=original, citable=True)
    field = expected("/w:p", "Voltage", "220 V", "220", "V")
    model = SourceRefCandidate.model_validate({
        **field.model_dump(exclude={"source_id", "quote"}), "source_ref": "s1",
    })
    sources = {source.id: source}
    candidate = resolve_source_ref(model, {"s1": source}, sources)
    result = ground(candidate, sources)
    assert result.status == "verified"
    assert result.source_id == source.id
    assert result.quote == original[result.quote_start:result.quote_end] == "Voltage\t= 220 V"
    source.text = original + "\n  Voltage = 220 V"
    with pytest.raises(SourceRefError, match="ambiguous_quote_offset"):
        resolve_source_ref(model, {"s1": source}, sources)
    source.text = original + "\nOther Voltage\t= 220 V"
    with pytest.raises(SourceRefError, match="ambiguous_quote_offset"):
        resolve_source_ref(model, {"s1": source}, sources)


def test_source_ref_rejects_a_label_cell_from_another_table_row():
    label = Source(id="label", order=1, kind="cell", text="Voltage", table_id="table", row=2, column=0)
    value = Source(id="value", order=2, kind="cell", text="220 V", table_id="table",
                   row=3, column=1, label_id=label.id, citable=True)
    field = expected("/w:tc", "Voltage", "220 V", "220", "V", cell=True)
    model = SourceRefCandidate.model_validate({
        **field.model_dump(exclude={"source_id", "quote"}), "source_ref": "s3",
    })
    with pytest.raises(SourceRefError, match="invalid_cell_link"):
        resolve_source_ref(model, {"s3": value}, {label.id: label, value.id: value})
