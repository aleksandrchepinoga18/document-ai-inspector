import json

import pytest

from backend.rule_engine import Decision, Validator, ValidatorRegistry, compile_program, evaluate_program
from backend.rule_engine.contracts import Contract, MAX_EXPRESSION_DEPTH, MAX_FACTS, MAX_PROGRAM_BYTES, MAX_RULES


def rule(key="voltage", **updates):
    return {
        "id": key, "validator": "core.compare", "validator_version": 1, "inputs": ["value"],
        "parameters": {"data_type": "decimal", "operation": "maximum", "maximum": "24", "unit": "V"},
        **updates,
    }


def wire(*rules, **updates):
    return json.dumps({"schema_version": 1, "profile_id": "engineering-demo", "profile_revision": 5,
                       "rules": list(rules), **updates}).encode()


def fact(value, data_type="decimal", unit=None):
    return {"data_type": data_type, "value": value, "unit": unit}


@pytest.mark.parametrize(("actual", "status", "reason"), [
    (fact("24000", unit="мВ"), "match", "within_allowed_values"),
    (fact("24,001", unit="В"), "mismatch", "outside_allowed_values"),
    (fact("24", unit="A"), "unknown", "incompatible_units_or_values"),
    (fact("24", unit="banana"), "unknown", "invalid_unit"),
    (fact("<= 24", unit="V"), "unknown", "invalid_value"),
    (fact("24", "text"), "unknown", "incompatible_fact_type"),
    (fact(True), "unknown", "invalid_fact"),
    (fact(24), "unknown", "invalid_fact"),
    (fact(24.0), "unknown", "invalid_fact"),
    ({"value": "24"}, "unknown", "invalid_fact"),
    (None, "unknown", "missing_fact"),
])
def test_base_comparison_and_provenance(actual, status, reason):
    engine = compile_program(wire(rule()))
    inputs = {} if actual is None else {"value": actual}
    report = evaluate_program(engine, inputs)
    assert report == evaluate_program(engine, inputs)
    assert (report.schema_version, report.profile_id, report.profile_revision) == (1, "engineering-demo", 5)
    result, = report.results
    assert (result.rule_id, result.validator, result.validator_version) == ("voltage", "core.compare", 1)
    assert result.decision == Decision(status=status, reason=reason)


@pytest.mark.parametrize(("typ", "expected", "actual", "status"), [
    ("date", "2024-02-29", "2024-02-29", "match"),
    ("date", "2024-02-29", "20240229", "unknown"),
    ("date", "2024-02-29", "2024-02-30", "unknown"),
    ("date", "2024-02-29", " 2024-02-29", "unknown"),
    ("boolean", False, False, "match"),
    ("boolean", False, "false", "unknown"),
    ("identifier", "A-10/2", "A-10/20", "mismatch"),
    ("text", "é", "e\u0301", "match"),
    ("text", "SELECT 1", "SELECT 1", "match"),
    ("text", "выполнено", "не указано", "unknown"),
])
def test_typed_values(typ, expected, actual, status):
    program = compile_program(wire(rule(parameters={"data_type": typ, "operation": "exact", "expected": expected})))
    assert evaluate_program(program, {"value": fact(actual, typ)}).results[0].decision.status == status


@pytest.mark.parametrize(("data", "expected"), [
    ({"value": fact("25", unit="V")}, ("not_applicable", "mismatch")),
    ({}, ("unknown", "unknown")),
    ({"value": fact("24", unit="V"), "second": fact("22", unit="V")}, ("match", "match")),
])
def test_ordered_dependencies_and_conditions(data, expected):
    status_check = {"op": "status", "rule": "gate", "is_status": "match"}
    gate = {"op": "all", "args": [status_check, {"op": "any", "args": [status_check, {
        "op": "not", "arg": {"op": "status", "rule": "gate", "is_status": "match"},
    }]}]}
    program = compile_program(wire(rule("conditional", depends_on=["gate"], when=gate, inputs=["second"]), rule("gate")))
    report = evaluate_program(program, data)
    assert [item.rule_id for item in report.results] == ["conditional", "gate"]
    assert tuple(item.decision.status for item in report.results) == expected


@pytest.mark.parametrize(("rules", "message"), [
    ([rule("a"), rule("a")], "Duplicate rule ID"),
    ([rule("a", depends_on=["absent"])], "unknown rule dependency"),
    ([rule("a", depends_on=["a"])], "Cyclic"),
    ([rule("a", depends_on=["b"]), rule("b", depends_on=["a"])], "Cyclic"),
    ([rule("a", when={"op": "status", "rule": "b", "is_status": "match"}), rule("b")], "declared dependency"),
    ([rule(validator="os.system")], "Unregistered validator"),
    ([rule(validator_version=9)], "Unregistered validator"),
    ([rule(inputs=[])], "Invalid validator inputs"),
    ([rule(script="some command")], "Extra inputs"),
    ([rule(parameters={"data_type": "decimal", "operation": "exact", "expected": "12", "sql": "SELECT 1"})],
     "Extra inputs"),
])
def test_rejects_bad_dsl(rules, message):
    with pytest.raises(ValueError, match=message):
        compile_program(wire(*rules))


def test_limits_and_duplicate_wire_keys():
    condition = {"op": "status", "rule": "gate", "is_status": "match"}
    for _ in range(MAX_EXPRESSION_DEPTH):
        condition = {"op": "not", "arg": condition}
    with pytest.raises(ValueError, match="depth"):
        compile_program(wire(rule("conditional", depends_on=["gate"], when=condition), rule("gate")))
    with pytest.raises(ValueError):
        compile_program(wire(*(rule(str(index)) for index in range(MAX_RULES + 1))))
    with pytest.raises(ValueError):
        compile_program(wire(rule(depends_on=[str(index) for index in range(9)])))
    with pytest.raises(ValueError, match="Duplicate JSON key"):
        compile_program(wire(rule()).replace(b'"schema_version": 1', b'"schema_version": 0, "schema_version": 1'))
    with pytest.raises(ValueError, match="bounded UTF-8"):
        compile_program(b" " * (MAX_PROGRAM_BYTES + 1))
    with pytest.raises(ValueError, match="structural limit"):
        compile_program(b"[" * 10000 + b"]" * 10000)
    with pytest.raises(ValueError, match="decimal strings"):
        compile_program(wire(rule()).replace(b'"24"', b"24.0"))
    program = compile_program(wire(rule()))
    with pytest.raises(ValueError, match="bounded fact object"):
        evaluate_program(program, {str(index): {} for index in range(MAX_FACTS + 1)})
    with pytest.raises(ValueError, match="string limit"):
        evaluate_program(program, {"value": fact("x" * 251)})
    with pytest.raises(ValueError, match="structural limit"):
        evaluate_program(program, {"value": [None] * 4096})


@pytest.mark.parametrize("source", [
    wire(rule(), schema_version=True), wire(rule(), profile_revision=True),
    wire(rule(validator_version=True)), wire(rule(), schema_version=2),
])
def test_version_numbers_are_exact_integers(source):
    with pytest.raises(ValueError):
        compile_program(source)


class Parameters(Contract):
    choice: bool


def test_registry_has_explicit_extension_and_failure_is_unknown():
    def trusted(parameters, facts):
        assert len(facts) == 1
        if parameters.choice:
            return Decision(status="not_applicable", reason="fixture")
        raise RuntimeError("internal implementation message")

    entry = Validator("fixture.check", 2, Parameters, 1, trusted)
    registry = ValidatorRegistry((entry,))
    with pytest.raises(ValueError, match="duplicate"):
        ValidatorRegistry((entry, entry))
    with pytest.raises(ValueError, match="Unregistered"):
        compile_program(wire(rule(validator="fixture.check", validator_version=1)), registry)
    for choice, status in [(True, "not_applicable"), (False, "unknown")]:
        definition = rule(validator="fixture.check", validator_version=2, parameters={"choice": choice})
        program = compile_program(wire(definition), registry)
        decision = evaluate_program(program, {"value": fact(False, "boolean")}).results[0].decision
        assert decision == Decision(status=status, reason="fixture" if choice else "validator_error")
        for invalid in (fact("false", "boolean"), fact(False, "boolean", "V")):
            assert evaluate_program(program, {"value": invalid}).results[0].decision.reason == "invalid_fact"
