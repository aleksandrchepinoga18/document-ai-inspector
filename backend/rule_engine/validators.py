"""Code-owned validator registrations and the C2/C3.1 scalar adapter."""

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from types import MappingProxyType

from pydantic import BaseModel

from backend.comparison.profiles import Rule
from backend.comparison.rules import evaluate
from backend.extraction.grounding import NUMBER, UNITS
from backend.rule_engine.contracts import MAX_INPUTS, MAX_REVISION, Decision, Fact


_KEY = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}")
_NUMERIC_FACT = re.compile(NUMBER)


@dataclass(frozen=True)
class Validator:
    id: str
    version: int
    parameters: type[BaseModel]
    input_count: int
    run: Callable[[BaseModel, tuple[Fact, ...]], Decision]


class ValidatorRegistry:
    """Resolve exact, immutable registrations supplied by application code."""

    def __init__(self, validators: Iterable[Validator]):
        entries = {}
        for validator in validators:
            config = validator.parameters.model_config
            key = validator.id, validator.version
            if (not _KEY.fullmatch(validator.id) or type(validator.version) is not int
                    or not 1 <= validator.version <= MAX_REVISION or key in entries
                    or type(validator.input_count) is not int or not 0 <= validator.input_count <= MAX_INPUTS
                    or config.get("extra") != "forbid" or config.get("strict") is not True
                    or config.get("frozen") is not True or not callable(validator.run)):
                raise ValueError("Invalid or duplicate validator registration.")
            entries[key] = validator
        self._entries = MappingProxyType(entries)

    def resolve(self, key: str, version: int) -> Validator:
        try:
            return self._entries[key, version]
        except KeyError:
            raise ValueError("Unregistered validator or version.") from None


def _compare(rule: Rule, facts: tuple[Fact, ...]) -> Decision:
    fact, = facts
    if fact.data_type != rule.data_type:
        return Decision(status="unknown", reason="incompatible_fact_type")
    if fact.data_type == "decimal":
        if not _NUMERIC_FACT.fullmatch(fact.value):
            return Decision(status="unknown", reason="invalid_value")
        if fact.unit is not None and fact.unit not in UNITS:
            return Decision(status="unknown", reason="invalid_unit")
        raw = f"{fact.value} {fact.unit}" if fact.unit is not None else fact.value
    elif fact.data_type == "boolean":
        raw = "true" if fact.value else "false"
    else:
        if fact.data_type == "date" and fact.value != fact.value.strip():
            return Decision(status="unknown", reason="invalid_value")
        raw = fact.value
    value = rule.parse(raw)
    if value is None:
        return Decision(status="unknown", reason="invalid_value")
    status, reason = evaluate(value, rule.declared())
    return Decision(status=status, reason=reason)


SCALAR_COMPARISON = Validator("core.compare", 1, Rule, 1, _compare)
DEFAULT_REGISTRY = ValidatorRegistry((SCALAR_COMPARISON,))
