"""HTTP contracts for the registry. Numeric values use B1's exact strings."""

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, StringConstraints

from backend.extraction.schemas import Limit, Value


Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=250, pattern=r"^[^\x00]+$")]
DocumentType = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100,
                                                pattern=r"^[^\x00]+$")]
ExternalId = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=150,
                                              pattern=r"^[^\x00]+$")]
VersionNumber = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80,
                                                 pattern=r"^[^\x00]+$")]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)


class DocumentCreate(Contract):
    title: Title
    document_type: DocumentType
    external_id: ExternalId | None = None


class DocumentRead(DocumentCreate):
    id: UUID
    created_at: datetime
    updated_at: datetime


class VersionRead(Contract):
    id: UUID
    document_id: UUID
    version_number: str
    sha256: str
    original_filename: str
    size_bytes: int
    status: Literal["draft", "approved", "archived"]
    uploaded_at: datetime
    approved_at: datetime | None
    approved_by: str | None
    archived_at: datetime | None
    archived_by: str | None


class Approval(Contract):
    expected_active_version_id: UUID | None


class ExtractionRequest(Contract):
    request_id: UUID
    provider: Literal["ollama", "vllm"] = "ollama"
    structured_output: bool | None = None


class EvidenceRead(Contract):
    id: UUID
    source_id: str
    source_ref: str | None
    label_source_id: str | None
    quote: str
    quote_start: int
    quote_end: int
    grounding_status: Literal["verified"]
    quote_origin: Literal["model", "source_ref_verified"]


class ParameterRead(Contract):
    id: UUID
    version_id: UUID
    name: str
    raw_value: str
    normalized_value: Value
    unit: str | None
    limit_kind: Limit
    verification_status: Literal["verified"]
    ambiguous: bool
    evidence: EvidenceRead


class ExtractionRead(Contract):
    id: UUID
    version_id: UUID
    request_id: UUID
    status: Literal["completed", "partial", "failed"]
    usable: bool
    provider: str
    model: str | None
    prompt_version: str
    extractor_version: str
    schema_version: str
    configuration: dict
    issues: list[dict]
    created_at: datetime
    parameters: list[ParameterRead]
