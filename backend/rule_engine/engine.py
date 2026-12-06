"""Compile bounded JSON and evaluate it without repository or network access."""

import json
from dataclasses import dataclass
from graphlib import CycleError, TopologicalSorter

from pydantic import BaseModel, ValidationError

from backend.rule_engine.contracts import (
    MAX_EXPRESSION_DEPTH, MAX_FACTS, MAX_JSON_DEPTH, MAX_JSON_NODES, MAX_PROGRAM_BYTES, MAX_REVISION,
    MAX_STRING, Condition, Decision, Evaluation, Fact, GroupCondition, NotCondition, ProgramDefinition,
    RuleDefinition, RuleResult, StatusCondition,
)
from backend.rule_engine.validators import DEFAULT_REGISTRY, Validator, ValidatorRegistry


@dataclass(frozen=True)
class _CompiledRule:
    definition: RuleDefinition
    validator: Validator
    parameters: BaseModel


@dataclass(frozen=True)
class CompiledProgram:
    profile_id: str
    profile_revision: int
    _rules: tuple[_CompiledRule, ...]
    _execution_order: tuple[int, ...]


def _object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON key.")
    return result


def _reject_number(_text):
    raise ValueError("Use JSON integers or decimal strings.")


def _bound_json(root: object) -> None:
    pending = [(root, 1)]
    count = 0
    while pending:
        value, depth = pending.pop()
        count += 1
        if count > MAX_JSON_NODES or depth > MAX_JSON_DEPTH:
            raise ValueError("JSON structural limit exceeded.")
        if type(value) is str:
            if len(value) > MAX_STRING:
                raise ValueError("JSON string limit exceeded.")
            continue
        if type(value) is int:
            if not -MAX_REVISION - 1 <= value <= MAX_REVISION:
                raise ValueError("JSON integer out of range.")
            continue
        # Float facts are rejected by the fact schema. The DSL decoder rejects floats outright.
        if value is None or type(value) in (bool, float):
            continue
        if type(value) not in (dict, list):
            raise ValueError("Use only JSON data.")
        if count + len(pending) + len(value) > MAX_JSON_NODES:
            raise ValueError("JSON structural limit exceeded.")
        if type(value) is dict:
            if any(type(key) is not str or len(key) > MAX_STRING for key in value):
                raise ValueError("Invalid JSON object key.")
            value = value.values()
        pending.extend((child, depth + 1) for child in value)


def _check_condition(condition: Condition | None, dependencies: set[str], depth: int = 1) -> None:
    if condition is None:
        return
    if depth > MAX_EXPRESSION_DEPTH:
        raise ValueError("Condition depth limit exceeded.")
    if isinstance(condition, StatusCondition):
        if condition.rule not in dependencies:
            raise ValueError("A condition must reference a declared dependency.")
    elif isinstance(condition, NotCondition):
        _check_condition(condition.arg, dependencies, depth + 1)
    else:
        for item in condition.args:
            _check_condition(item, dependencies, depth + 1)


def compile_program(source: bytes, registry: ValidatorRegistry = DEFAULT_REGISTRY) -> CompiledProgram:
    """Validate untrusted UTF-8 bytes before preparing the execution graph."""
    if type(source) is not bytes or len(source) > MAX_PROGRAM_BYTES:
        raise ValueError("Expected bounded UTF-8 JSON bytes.")
    try:
        data = json.loads(source.decode("utf-8"), object_pairs_hook=_object,
                          parse_float=_reject_number, parse_constant=_reject_number)
    except RecursionError:
        raise ValueError("JSON structural limit exceeded.") from None
    _bound_json(data)
    program = ProgramDefinition.model_validate_json(source)
    positions = {spec.id: index for index, spec in enumerate(program.rules)}
    if len(positions) != len(program.rules):
        raise ValueError("Duplicate rule ID.")
    graph = {}
    compiled = []
    for spec in program.rules:
        dependencies = set(spec.depends_on)
        if len(dependencies) != len(spec.depends_on) or not dependencies <= positions.keys():
            raise ValueError("Duplicate or unknown rule dependency.")
        _check_condition(spec.when, dependencies)
        validator = registry.resolve(spec.validator, spec.validator_version)
        if len(spec.inputs) != validator.input_count or len(set(spec.inputs)) != len(spec.inputs):
            raise ValueError("Invalid validator inputs.")
        graph[positions[spec.id]] = tuple(positions[key] for key in spec.depends_on)
        # JSON arrays are allowed by strict tuple contracts, as in the main DSL.
        parameters = validator.parameters.model_validate_json(json.dumps(spec.parameters, ensure_ascii=True))
        compiled.append(_CompiledRule(spec, validator, parameters))
    try:
        order = tuple(TopologicalSorter(graph).static_order())
    except CycleError:
        raise ValueError("Cyclic rule dependency.") from None
    return CompiledProgram(program.profile_id, program.profile_revision, tuple(compiled), order)


def _condition_applies(condition: Condition, decisions: dict[str, Decision]) -> bool:
    if isinstance(condition, StatusCondition):
        return decisions[condition.rule].status == condition.is_status
    if isinstance(condition, NotCondition):
        return not _condition_applies(condition.arg, decisions)
    assert isinstance(condition, GroupCondition)
    values = (_condition_applies(child, decisions) for child in condition.args)
    return all(values) if condition.op == "all" else any(values)


def _run(rule: _CompiledRule, facts: dict[str, BaseModel | None], decisions: dict[str, Decision]) -> Decision:
    spec = rule.definition
    if any(decisions[key].status == "unknown" for key in spec.depends_on):
        return Decision(status="unknown", reason="unknown_dependency")
    if spec.when is not None and not _condition_applies(spec.when, decisions):
        return Decision(status="not_applicable", reason="condition_false")
    selected = []
    types = rule.validator.input_types or (Fact,) * rule.validator.input_count
    for key, expected_type in zip(spec.inputs, types, strict=True):
        if key not in facts:
            return Decision(status="unknown", reason="missing_fact")
        fact = facts[key]
        if fact is None:
            return Decision(status="unknown", reason="invalid_fact")
        if not isinstance(fact, expected_type):
            return Decision(status="unknown", reason="incompatible_input_type")
        selected.append(fact)
    try:
        decision = rule.validator.run(rule.parameters.model_copy(deep=True), tuple(selected))
        if isinstance(decision, Decision):
            return decision
    except Exception:
        # A failed trusted extension must not produce a verdict or expose its exception payload.
        pass
    return Decision(status="unknown", reason="validator_error")


def evaluate_program(program: CompiledProgram, data: dict[str, object]) -> Evaluation:
    """Evaluate prepared rules and return results in the declared order."""
    if type(data) is not dict or len(data) > MAX_FACTS:
        raise ValueError("Expected a bounded fact object.")
    _bound_json(data)
    facts = {}
    for key, raw in data.items():
        try:
            facts[key] = Fact.model_validate(raw)
        except ValidationError:
            facts[key] = None
    return _evaluate(program, facts)


def _evaluate(program: CompiledProgram, facts: dict[str, BaseModel | None],
              blocked_match_reason: str | None = None) -> Evaluation:
    """Execute facts from the scalar parser or a trusted structured adapter."""
    decisions = {}
    for index in program._execution_order:
        rule = program._rules[index]
        decision = _run(rule, facts, decisions)
        if blocked_match_reason is not None and decision.status == "match":
            decision = Decision(status="unknown", reason=blocked_match_reason)
        decisions[rule.definition.id] = decision
    results = tuple(RuleResult(rule_id=item.definition.id, validator=item.validator.id,
                               validator_version=item.validator.version, decision=decisions[item.definition.id])
                    for item in program._rules)
    return Evaluation(schema_version=1, profile_id=program.profile_id,
                      profile_revision=program.profile_revision, results=results)
