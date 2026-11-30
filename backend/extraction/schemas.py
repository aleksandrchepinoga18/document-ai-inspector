"""Separate contracts for untrusted candidates and verified evidence."""

from typing import Annotated, Any, Generic, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


Limit = Literal["minimum", "maximum", "exact", "range", "unspecified"]
Parser = Literal["docling", "ooxml"]
PromptVersion = Literal["b1-technical-v1", "b1-technical-v2", "b1-technical-v3"]
NormalizationPart = Literal["kind", "value", "minimum", "maximum", "unit", "limit"]
DecimalString = Annotated[str, Field(pattern=r"^-?(0|[1-9][0-9]*)(\.[0-9]+)?$", max_length=64)]
ValueText = Annotated[str, Field(min_length=1, max_length=1000)]


class NumberValue(StrictModel):
    kind: Literal["number"]
    value: DecimalString


class RangeValue(StrictModel):
    kind: Literal["range"]
    minimum: DecimalString
    maximum: DecimalString


class TextValue(StrictModel):
    kind: Literal["text"]
    value: ValueText


Value = Annotated[NumberValue | RangeValue | TextValue, Field(discriminator="kind")]


class CandidateValue(StrictModel):
    name: str = Field(min_length=1, max_length=250)
    raw_value: ValueText
    normalized_value: Value
    unit: Annotated[str, Field(min_length=1, max_length=20)] | None
    limit: Limit


class Candidate(CandidateValue):
    source_id: str = Field(min_length=1, max_length=2000)
    quote: str = Field(min_length=1, max_length=1500)


class SourceRefCandidate(CandidateValue):
    source_ref: str = Field(pattern=r"^s[1-9][0-9]*$", max_length=12)


CandidateItem = TypeVar("CandidateItem")


class CandidateList(StrictModel, Generic[CandidateItem]):
    fields: list[CandidateItem] = Field(max_length=100)


class CandidateResponse(CandidateList[Candidate]):
    """Full response schema used for the strict response-level metric."""


class SourceRefResponse(CandidateList[SourceRefCandidate]):
    """Model response for the mode with server-resolved evidence."""


class CandidateEnvelope(CandidateList[Any]):
    """Validate the shared outer contract before checking individual candidates."""


class Source(StrictModel):
    id: str
    order: int
    kind: Literal["heading", "paragraph", "table", "cell"]
    text: str | None = None
    section_id: str | None = None
    table_id: str | None = None
    row: int | None = None
    column: int | None = None
    label_id: str | None = None
    docling_ref: str | None = None
    citable: bool = False


class ExtractedField(Candidate):
    status: Literal["verified", "rejected"]
    quote_confirmed: bool
    quote_origin: Literal["model", "source_ref_verified"] | None = "model"
    quote_start: int | None = None
    quote_end: int | None = None
    label_source_id: str | None = None
    ambiguous: bool = False
    rejection: str | None = None
    normalization_mismatches: list[NormalizationPart] = Field(default_factory=list)


class SchemaViolation(StrictModel):
    path: list[str | int]
    code: str
    input_type: Literal["null", "boolean", "integer", "number", "string", "array", "object"] | None = None
    observed_limit_tag: Literal["minimum", "maximum", "exact", "unspecified"] | None = None


class SchemaDiagnostic(StrictModel):
    kind: Literal["schema"] = "schema"
    error_count: int
    violations: list[SchemaViolation]


class JSONDiagnostic(StrictModel):
    kind: Literal["json"] = "json"
    offset: int | None = None


class NormalizationDiagnostic(StrictModel):
    kind: Literal["normalization"] = "normalization"
    field_index: int
    source_order: int
    mismatches: list[NormalizationPart]


Diagnostic = Annotated[SchemaDiagnostic | JSONDiagnostic | NormalizationDiagnostic, Field(discriminator="kind")]


class ExtractionIssue(StrictModel):
    stage: Literal["parsing", "llm", "schema", "grounding"]
    code: str
    chunk: int | None = None
    candidate_index: int | None = None
    diagnostic: Diagnostic | None = None


class ExtractionResult(StrictModel):
    document_sha256: str
    parser: Parser
    provider: str
    model: str | None = None
    extractor_version: str
    prompt_version: str
    response_format: Literal["text", "json_object", "json_schema"] = "json_object"
    source_ref_mode: bool = False
    source_refs: dict[str, str] = Field(default_factory=dict)
    sources: list[Source] = Field(default_factory=list)
    fields: list[ExtractedField] = Field(default_factory=list)
    issues: list[ExtractionIssue] = Field(default_factory=list)
    parser_notes: list[str] = Field(default_factory=list)
    status: Literal["completed", "partial", "failed"] = "failed"
    chunks: int = 0
    replies: int = 0
    valid_json: int = 0
    valid_schema: int = 0
    schema_candidates: int = 0
    valid_candidates: int = 0
    invalid_candidates: int = 0
    duration_seconds: float = 0
