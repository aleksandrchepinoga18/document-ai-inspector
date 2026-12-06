"""Declarative profile rules. Only the built-in value interpreters are callable."""

import re
import unicodedata
from datetime import date
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from backend.comparison.normalization import Interval, Value, normalize_value
from backend.extraction.grounding import MISSING


Industry = Literal["engineering", "procurement", "hr"]
Scalar = Annotated[str, Field(min_length=1, max_length=250)] | bool
_NUMBER = re.compile(r"-?[0-9]{1,14}(?:\.[0-9]{1,12})?")


class ProfileModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class Rule(ProfileModel):
    data_type: Literal["decimal", "identifier", "text", "boolean", "date"]
    operation: Literal["exact", "minimum", "maximum", "range"]
    expected: Scalar | None = None
    minimum: Annotated[str, Field(max_length=28)] | None = None
    maximum: Annotated[str, Field(max_length=28)] | None = None
    unit: Literal["V", "A", "W", "Hz", "%", "°C"] | None = None
    required: bool = True

    @model_validator(mode="after")
    def check_shape(self):
        controls = (self.expected is not None, self.minimum is not None, self.maximum is not None)
        if controls != {"exact": (True, False, False), "minimum": (False, True, False),
                        "maximum": (False, False, True), "range": (False, True, True)}[self.operation]:
            raise ValueError("Provide exactly the operands for this operation.")
        if self.data_type == "decimal":
            for value in (self.expected, self.minimum, self.maximum):
                if value is not None and (not isinstance(value, str) or not _NUMBER.fullmatch(value)):
                    raise ValueError("Use bounded decimal strings.")
            if self.minimum is not None and self.maximum is not None and Decimal(self.minimum) > Decimal(self.maximum):
                raise ValueError("Inverted bounds.")
        elif self.operation != "exact" or self.unit is not None:
            raise ValueError("Non-numeric rules use exact values without a unit.")
        elif self.data_type == "boolean":
            if type(self.expected) is not bool:
                raise ValueError("Expected a JSON boolean.")
        elif not isinstance(self.expected, str) or not self.expected.strip() or self.expected in {"-", "–", "—"}:
            raise ValueError("Use a nonblank expected value.")
        elif self.data_type != "text":
            value = self.parse(self.expected)
            if value is None or value.identifier != self.expected:
                raise ValueError("Use the canonical identifier or ISO date.")
        return self

    def parse(self, raw: str) -> Value | None:
        if self.data_type in {"decimal", "identifier"}:
            return normalize_value(raw, "numeric" if self.data_type == "decimal" else "identifier")
        raw = unicodedata.normalize("NFC", raw.strip())
        if not raw or len(raw) > 250 or raw in {"-", "–", "—"} or MISSING.search(raw):
            return None
        if self.data_type == "boolean":
            booleans = {"true": "true", "false": "false", "да": "true", "нет": "false"}
            value = booleans.get(raw.casefold())
            return Value("exact_boolean", identifier=value) if value is not None else None
        if self.data_type == "date":
            try:
                parsed = date.fromisoformat(raw)
            except ValueError:
                return None
            return Value("exact_date", identifier=raw) if parsed.isoformat() == raw else None
        return Value("exact_text", identifier=raw)

    def declared(self) -> Value:
        if self.data_type == "text":
            return Value("exact_text", identifier=unicodedata.normalize("NFC", self.expected.strip()))
        if self.data_type != "decimal":
            return self.parse(str(self.expected).lower() if self.data_type == "boolean" else self.expected)
        exact = Decimal(self.expected) if self.expected is not None else None
        low = Decimal(self.minimum) if self.minimum is not None else exact
        high = Decimal(self.maximum) if self.maximum is not None else exact
        return Value(self.operation, Interval(low, high, self.unit))


class ProfileRequirement(ProfileModel):
    requirement_id: UUID
    input_name: Annotated[str, Field(min_length=1, max_length=250)]
    reference_name: Annotated[str, Field(min_length=1, max_length=250)]
    version_ids: Annotated[tuple[UUID, ...], Field(min_length=1, max_length=1000)]
    specification: Rule

    @model_validator(mode="after")
    def check_identity(self):
        if not self.input_name.strip() or not self.reference_name.strip() or len(set(self.version_ids)) != len(self.version_ids):
            raise ValueError("Use exact nonblank labels and distinct source versions.")
        return self


class ProfileInfo(ProfileModel):
    organization_id: UUID
    industry: Industry
    name: Annotated[str, Field(min_length=1, max_length=150, pattern=r"\S")]


class ProfileDraft(ProfileModel):
    profile: ProfileInfo
    requirements: Annotated[tuple[ProfileRequirement, ...], Field(min_length=1, max_length=1000)]

    @model_validator(mode="after")
    def check_size(self):
        if (len({item.requirement_id for item in self.requirements}) != len(self.requirements)
                or sum(len(item.version_ids) for item in self.requirements) > 1000):
            raise ValueError("Use distinct requirement IDs and at most 1000 version links.")
        return self
