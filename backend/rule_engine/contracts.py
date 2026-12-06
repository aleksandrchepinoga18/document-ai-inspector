"""Strict, versioned contracts for the C3.2.1 rule interpreter."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from backend.comparison.rules import Status


MAX_RULES = 128
MAX_FACTS = 256
MAX_DEPENDENCIES = 8
MAX_INPUTS = 8
MAX_EXPRESSION_DEPTH = 8
MAX_STRING = 250
MAX_JSON_NODES = 4096
MAX_JSON_DEPTH = 20
MAX_PROGRAM_BYTES = 128 * 1024
MAX_REVISION = 2**63 - 1

Key = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$", max_length=64)]
Revision = Annotated[int, Field(ge=1, le=MAX_REVISION)]
KnownStatus = Literal["match", "mismatch", "not_applicable"]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class Fact(Contract):
    data_type: Literal["decimal", "identifier", "text", "boolean", "date"]
    value: Annotated[str, Field(min_length=1, max_length=MAX_STRING)] | bool
    unit: Annotated[str, Field(min_length=1, max_length=12)] | None = None

    @model_validator(mode="after")
    def check_shape(self):
        if (type(self.value) is bool) != (self.data_type == "boolean"):
            raise ValueError("Only boolean facts accept JSON booleans.")
        if self.unit is not None and self.data_type != "decimal":
            raise ValueError("Only decimal facts accept a unit.")
        return self


class StatusCondition(Contract):
    op: Literal["status"]
    rule: Key
    is_status: KnownStatus


class GroupCondition(Contract):
    op: Literal["all", "any"]
    args: Annotated[tuple[Condition, ...], Field(min_length=1, max_length=MAX_DEPENDENCIES)]


class NotCondition(Contract):
    op: Literal["not"]
    arg: Condition


Condition = Annotated[StatusCondition | GroupCondition | NotCondition, Field(discriminator="op")]


class RuleDefinition(Contract):
    id: Key
    validator: Key
    validator_version: Revision
    inputs: Annotated[tuple[Key, ...], Field(max_length=MAX_INPUTS)]
    parameters: dict[str, object]
    depends_on: Annotated[tuple[Key, ...], Field(max_length=MAX_DEPENDENCIES)] = ()
    when: Condition | None = None


class ProgramDefinition(Contract):
    schema_version: Annotated[int, Field(ge=1, le=1)]
    profile_id: Key
    profile_revision: Revision
    rules: Annotated[tuple[RuleDefinition, ...], Field(min_length=1, max_length=MAX_RULES)]


class Decision(Contract):
    status: Status
    reason: Key


class RuleResult(Contract):
    rule_id: Key
    validator: Key
    validator_version: Revision
    decision: Decision


class Evaluation(Contract):
    schema_version: Literal[1]
    profile_id: Key
    profile_revision: Revision
    results: tuple[RuleResult, ...]
