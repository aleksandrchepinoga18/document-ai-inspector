"""PostgreSQL metadata and append-only extraction snapshots."""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    Boolean, DateTime, ForeignKey, ForeignKeyConstraint, Integer, String, Text, Uuid, func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


class ReferenceDocument(Base):
    __tablename__ = "reference_documents"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    title: Mapped[str] = mapped_column(String(250))
    document_type: Mapped[str] = mapped_column(String(100))
    external_id: Mapped[str | None] = mapped_column(String(150))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class DocumentVersion(Base):
    __tablename__ = "reference_versions"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    document_id: Mapped[UUID] = mapped_column(ForeignKey("reference_documents.id"))
    version_number: Mapped[str] = mapped_column(String(80))
    sha256: Mapped[str] = mapped_column(String(64))
    storage_key: Mapped[str] = mapped_column(String(80))
    original_filename: Mapped[str] = mapped_column(String(255))
    size_bytes: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(8), default="draft", server_default="draft")
    uploaded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    approved_by: Mapped[str | None] = mapped_column(String(250))
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    archived_by: Mapped[str | None] = mapped_column(String(250))


class Extraction(Base):
    __tablename__ = "reference_extractions"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    version_id: Mapped[UUID] = mapped_column(ForeignKey("reference_versions.id"))
    request_id: Mapped[UUID] = mapped_column(Uuid)
    status: Mapped[str] = mapped_column(String(9))
    usable: Mapped[bool] = mapped_column(Boolean)
    provider: Mapped[str] = mapped_column(String(16))
    model: Mapped[str | None] = mapped_column(Text)
    prompt_version: Mapped[str] = mapped_column(String(80))
    extractor_version: Mapped[str] = mapped_column(String(80))
    schema_version: Mapped[str] = mapped_column(String(40))
    configuration: Mapped[dict] = mapped_column(JSONB)
    issues: Mapped[list[dict]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    parameters: Mapped[list["ExtractedParameter"]] = relationship(
        lazy="selectin", order_by="ExtractedParameter.position",
    )


class ExtractedParameter(Base):
    __tablename__ = "reference_parameters"
    __table_args__ = (
        ForeignKeyConstraint(["extraction_id", "version_id"],
                             ["reference_extractions.id", "reference_extractions.version_id"]),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    version_id: Mapped[UUID] = mapped_column(Uuid)
    extraction_id: Mapped[UUID] = mapped_column(Uuid)
    position: Mapped[int] = mapped_column(Integer)
    name: Mapped[str] = mapped_column(String(250))
    raw_value: Mapped[str] = mapped_column(Text)
    normalized_value: Mapped[dict] = mapped_column(JSONB)
    unit: Mapped[str | None] = mapped_column(String(20))
    limit_kind: Mapped[str] = mapped_column(String(11))
    verification_status: Mapped[str] = mapped_column(String(8), default="verified")
    ambiguous: Mapped[bool] = mapped_column(Boolean)
    evidence: Mapped["ParameterEvidence"] = relationship(lazy="selectin")


class ParameterEvidence(Base):
    __tablename__ = "reference_evidence"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    parameter_id: Mapped[UUID] = mapped_column(ForeignKey("reference_parameters.id"), unique=True)
    source_id: Mapped[str] = mapped_column(Text)
    source_ref: Mapped[str | None] = mapped_column(String(12))
    label_source_id: Mapped[str | None] = mapped_column(Text)
    quote: Mapped[str] = mapped_column(Text)
    quote_start: Mapped[int] = mapped_column(Integer)
    quote_end: Mapped[int] = mapped_column(Integer)
    grounding_status: Mapped[str] = mapped_column(String(8), default="verified")
    quote_origin: Mapped[str] = mapped_column(String(19))
