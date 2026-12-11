"""Versioned read-only tools for investigating inconclusive published rules."""

import json
from collections.abc import Callable
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import Annotated, Literal
from uuid import UUID, uuid4

from pydantic import Field, ValidationError

from backend.comparison import validation
from backend.comparison.catalog import Requirement
from backend.comparison.matching import label_key, matching_claims
from backend.comparison.profiles import Rule
from backend.documents.errors import DocumentError
from backend.documents.parser import parse_document
from backend.documents.security import validate_docx
from backend.extraction.service import reject_constant, unique_object
from backend.extraction.schemas import Source
from backend.extraction.sources import original_sources
from backend.llm.errors import LLMError
from backend.llm.providers import create_provider
from backend.references.service import Identity
from backend.retrieval.chunks import SourceText
from backend.retrieval.indexer import Embeddings
from backend.retrieval.policy import RetrievalCriteria
from backend.retrieval.qdrant import Qdrant
from backend.retrieval.search import search_references
from backend.rule_engine.contracts import Contract
from backend.rule_engine.document_set import DocumentPin


AgentMode = Literal["disabled", "deterministic", "ollama"]
ToolName = Literal["evidence_lookup", "reference_retrieval", "requirement_inspection", "human_review_request"]
MAX_AGENT_CALLS = 4
_MAX_FRAGMENTS = 3
_MAX_REFERENCE_HITS = 4
_MODEL_SECONDS = 5
_MODEL_TOKENS = 256
_MODEL_RESPONSE_CHARS = 1024
_MAX_MODEL_CALLS = 2
_EVIDENCE_REASONS = {"missing_subject_field", "ambiguous_subject_field", "unconfirmed_document_facts"}


class EmptyArgs(Contract):
    pass


class EvidenceLookupArgs(Contract):
    slot: Annotated[str, Field(pattern=r"^d[0-9]{1,2}$", max_length=3)]


class _ToolRequest(Contract):
    tool: Annotated[str, Field(max_length=32)]
    version: int
    arguments: dict[str, object]


@dataclass(frozen=True)
class ToolEvent:
    call_id: UUID
    tool: ToolName
    version: int
    slot: str | None
    outcome: str


@dataclass(frozen=True)
class VerifiedFragment:
    rule_id: UUID
    pin: DocumentPin
    citations: tuple[SourceText, ...]


@dataclass(frozen=True)
class InspectedRequirement:
    rule_id: UUID
    profile_revision: int
    input_name: str
    reference_name: str
    specification: Rule
    source_slots: tuple[str, ...]


@dataclass(frozen=True)
class ReviewItem:
    rule_id: UUID
    reason: str


@dataclass(frozen=True)
class HumanReviewRequest:
    run_id: UUID
    profile_id: UUID
    profile_revision: int
    reason: str
    items: tuple[ReviewItem, ...]


@dataclass(frozen=True)
class AgentResolution:
    target: ReviewItem
    allowed_tools: tuple[ToolName, ...]
    budget: int
    attempts: int = 0
    history: tuple[ToolEvent, ...] = ()
    fragments: tuple[VerifiedFragment, ...] = ()
    reference_candidates: tuple[UUID, ...] = ()
    inspection: InspectedRequirement | None = None
    planner_issue: str | None = None
    reason: str | None = None
    review: HumanReviewRequest | None = None


@dataclass(frozen=True)
class _Call:
    tool: ToolName
    version: int
    args: Contract

    @property
    def slot(self) -> str | None:
        return self.args.slot if isinstance(self.args, EvidenceLookupArgs) else None


@dataclass(frozen=True)
class AgentState:
    resolution: AgentResolution
    model_calls: int = 0
    pending: _Call | None = None
    recheck_fragment: VerifiedFragment | None = None
    replayed: bool = False


@dataclass(frozen=True)
class AgentPacket:
    run_id: UUID
    request: validation.ValidationRequest
    identity: Identity
    snapshot: validation._Snapshot
    evidence: validation._Evidence
    results: tuple[validation.RequirementResult, ...]


@dataclass(frozen=True)
class _ToolContext:
    service: validation.ValidationService
    retrieval: tuple[Qdrant, Embeddings] | None
    packet: AgentPacket
    requirement: Requirement
    slots: tuple[str, ...]


@dataclass(frozen=True)
class _ToolResult:
    outcome: str
    fragments: tuple[VerifiedFragment, ...] = ()
    reference_candidates: tuple[UUID, ...] = ()
    inspection: InspectedRequirement | None = None


def _confirmed(citation: SourceText, sources: dict[str, Source]) -> bool:
    anchor = citation.anchor
    source = sources.get(anchor.source_id)
    return bool(
        source is not None and source.text
        and len(anchor.source_id) <= 512 and 0 < len(citation.text) <= 512
        and anchor.start is not None and anchor.end is not None
        and 0 <= anchor.start < anchor.end <= len(source.text)
        and source.text[anchor.start:anchor.end] == citation.text
    )


def _lookup(context: _ToolContext, args: Contract) -> _ToolResult:
    assert isinstance(args, EvidenceLookupArgs)
    packet, requirement = context.packet, context.requirement
    document = packet.evidence.documents[args.slot]
    version = packet.snapshot.versions[document.pin.version_id]
    if document.pin != version.pin(packet.request.organization_id):
        raise validation._denied()
    original = validation._read_original(context.service.storage, version)
    try:
        validate_docx(original, context.service.settings)
        sources, _ = original_sources(parse_document(original))
    except DocumentError:
        return _ToolResult("invalid_original")
    source_map = {source.id: source for source in sources}
    label = requirement.reference_name if document.purpose == "reference" else requirement.input_name
    claims, blocked = matching_claims(source_map, label)
    fragments = []
    for claim in claims[:_MAX_FRAGMENTS]:
        citations = (claim.citation, claim.label) if claim.label else (claim.citation,)
        if all(_confirmed(citation, source_map) for citation in citations):
            fragments.append(VerifiedFragment(requirement.id, document.pin, citations))
    if blocked or len(claims) > 1:
        return _ToolResult("ambiguous_evidence", fragments=tuple(fragments))
    return _ToolResult("verified_fragment" if fragments else "no_verified_fragment", fragments=tuple(fragments))


def _retrieve(context: _ToolContext, _args: Contract) -> _ToolResult:
    assert context.retrieval is not None
    service, packet, requirement = context.service, context.packet, context.requirement
    qdrant, embedder = context.retrieval
    data = packet.request
    try:
        result = search_references(
            service.primary, service.storage, service.settings, qdrant, embedder, packet.identity,
            RetrievalCriteria(data.project_id, data.authority, data.scope), label_key(requirement.reference_name),
            top_k=_MAX_REFERENCE_HITS, version_ids=requirement.version_ids,
        )
    except DocumentError as exc:
        if exc.code in {"reference_search_unavailable", "reference_embedding_input_too_long"}:
            return _ToolResult(exc.code)
        raise
    if len(result.hits) > _MAX_REFERENCE_HITS:
        return _ToolResult("invalid_reference_results")
    candidates = {}
    for hit in result.hits:
        chunk = hit.chunk
        if chunk.version_id not in requirement.version_ids:
            raise validation._denied()
        admitted = packet.snapshot.versions[chunk.version_id].admission
        if (chunk.document_id, chunk.source_hash, hit.revision, hit.policy_revision) != (
            admitted.document_id, admitted.source_hash, admitted.revision, admitted.policy_revision,
        ):
            raise validation._snapshot_changed()
        candidates[chunk.version_id] = None
    outcome = "no_reference_candidate"
    if candidates:
        outcome = "ambiguous_reference_candidates" if len(candidates) > 1 else "reference_candidate"
    return _ToolResult(outcome, reference_candidates=tuple(candidates))


def _inspect(context: _ToolContext, _args: Contract) -> _ToolResult:
    item = context.requirement
    assert item.specification is not None
    return _ToolResult("requirement_inspected", inspection=InspectedRequirement(
        item.id, context.packet.snapshot.manifest.revision, item.input_name, item.reference_name,
        item.specification, context.slots,
    ))


def _review(_context: _ToolContext, _args: Contract) -> _ToolResult:
    return _ToolResult("human_review_requested")


@dataclass(frozen=True)
class _Tool:
    schema: type[Contract]
    execute: Callable[[_ToolContext, Contract], _ToolResult]
    version: int = 1


_TOOLS = MappingProxyType({
    "evidence_lookup": _Tool(EvidenceLookupArgs, _lookup),
    "reference_retrieval": _Tool(EmptyArgs, _retrieve),
    "requirement_inspection": _Tool(EmptyArgs, _inspect),
    "human_review_request": _Tool(EmptyArgs, _review),
})


def _unknown(packet: AgentPacket) -> tuple[ReviewItem, ...]:
    return tuple(ReviewItem(UUID(item.rule_id), item.decision.reason)
                 for item in packet.results if item.decision.status == "unknown")


class EvidenceAgent:
    def __init__(
        self, service: validation.ValidationService, retrieval: tuple[Qdrant, Embeddings] | None,
        mode: AgentMode, budget: int,
    ):
        self.service = service
        self.retrieval = retrieval
        self.mode = mode
        self.budget = budget

    def start(self, packet: AgentPacket) -> AgentState:
        target = next(item for item in sorted(packet.results, key=lambda item: not item.specification.required)
                      if item.decision.status == "unknown")
        allowed: tuple[ToolName, ...] = ("human_review_request",)
        if target.decision.reason in _EVIDENCE_REASONS:
            allowed = ("evidence_lookup", "requirement_inspection", *allowed)
            if self.retrieval is not None:
                allowed = (*allowed, "reference_retrieval")
        return AgentState(AgentResolution(ReviewItem(UUID(target.rule_id), target.decision.reason), allowed, self.budget))

    def _context(self, packet: AgentPacket, state: AgentState) -> _ToolContext:
        item = next(item for item in packet.snapshot.manifest.requirements
                    if item.id == state.resolution.target.rule_id)
        slots = tuple(alias for alias, document in packet.evidence.documents.items()
                      if document.purpose == "subject" or document.pin.version_id in item.version_ids)
        return _ToolContext(self.service, self.retrieval, packet, item, slots)

    def _select_local(self, context: _ToolContext, state: AgentState) -> _Call:
        resolution = state.resolution
        allowed = resolution.allowed_tools
        tried = {(item.tool, item.slot) for item in resolution.history}
        target = next(item for item in context.packet.results if item.rule_id == str(resolution.target.rule_id))
        documents = context.packet.evidence.documents
        reference_issue = any(documents[alias].purpose == "reference" for alias in target.unavailable)
        if reference_issue and "reference_retrieval" in allowed and ("reference_retrieval", None) not in tried:
            name, args = "reference_retrieval", EmptyArgs()
        else:
            relevant = [slot for slot in context.slots if slot in target.unavailable]
            others = [slot for slot in context.slots if slot not in target.unavailable and documents[slot].purpose == "subject"]
            slots = relevant + others
            slot = next((slot for slot in slots if ("evidence_lookup", slot) not in tried), None)
            if "evidence_lookup" in allowed and slot is not None and not state.replayed:
                name, args = "evidence_lookup", EvidenceLookupArgs(slot=slot)
            elif "requirement_inspection" in allowed and ("requirement_inspection", None) not in tried:
                name, args = "requirement_inspection", EmptyArgs()
            else:
                name, args = "human_review_request", EmptyArgs()
        return _Call(name, _TOOLS[name].version, args)

    def _select_model(self, context: _ToolContext, state: AgentState) -> _ToolRequest:
        allowed = state.resolution.allowed_tools
        schema = _ToolRequest.model_json_schema()
        schema["properties"]["tool"]["enum"] = list(allowed)
        schema["properties"]["version"]["const"] = 1
        schema["properties"]["arguments"] = {"anyOf": [
            EvidenceLookupArgs.model_json_schema(), EmptyArgs.model_json_schema(),
        ]}
        settings = self.service.settings.model_copy(update={
            "llm_max_tokens": _MODEL_TOKENS, "llm_max_retries": 0, "llm_temperature": 0,
            "llm_max_response_chars": _MODEL_RESPONSE_CHARS,
        })
        provider = create_provider("ollama", settings)
        reply = provider.complete([
            {"role": "system", "content": (
                "Choose one allowed evidence action, version 1. evidence_lookup requires arguments "
                "{\"slot\": an allowed slot}; all other tools require {}. Return only the tool request."
            )},
            {"role": "user", "content": json.dumps({
                "reason": state.resolution.target.reason, "tools": allowed, "slots": context.slots,
                "history": [(event.tool, event.slot, event.outcome) for event in state.resolution.history],
            })},
        ], budget=_MODEL_SECONDS, response_schema=schema)
        if not isinstance(reply.content, str) or len(reply.content) > _MODEL_RESPONSE_CHARS:
            raise ValueError("Invalid tool request size.")
        return _ToolRequest.model_validate(json.loads(reply.content, object_pairs_hook=unique_object,
                                                       parse_constant=reject_constant))

    def choose(self, packet: AgentPacket, state: AgentState) -> AgentState:
        resolution = state.resolution
        if resolution.attempts >= resolution.budget:
            return replace(state, resolution=replace(resolution, reason="step_budget_exhausted"))
        resolution = replace(resolution, attempts=resolution.attempts + 1)
        state = replace(state, resolution=resolution)
        context = self._context(packet, state)
        if (self.mode != "ollama" or state.model_calls >= _MAX_MODEL_CALLS or resolution.planner_issue
                or resolution.allowed_tools == ("human_review_request",)):
            return replace(state, pending=self._select_local(context, state))
        state = replace(state, model_calls=state.model_calls + 1)
        try:
            request = self._select_model(context, state)
        except LLMError as exc:
            if exc.code in {"empty_llm_response", "incomplete_llm_response", "llm_response_too_large"}:
                return replace(state, resolution=replace(resolution, reason="invalid_model_tool_call"))
            return replace(state, pending=self._select_local(context, state),
                           resolution=replace(resolution, planner_issue="model_unavailable"))
        except (ValueError, RecursionError):
            return replace(state, resolution=replace(resolution, reason="invalid_model_tool_call"))
        if request.tool not in _TOOLS:
            return replace(state, resolution=replace(resolution, reason="unknown_tool"))
        if request.tool not in resolution.allowed_tools:
            return replace(state, resolution=replace(resolution, reason="tool_not_allowed"))
        spec = _TOOLS[request.tool]
        if request.version != spec.version:
            return replace(state, resolution=replace(resolution, reason="unsupported_tool_version"))
        try:
            args = spec.schema.model_validate(request.arguments)
        except ValidationError:
            return replace(state, resolution=replace(resolution, reason="invalid_tool_arguments"))
        return replace(state, pending=_Call(request.tool, request.version, args))

    def execute(self, packet: AgentPacket, state: AgentState) -> AgentState:
        call = state.pending
        assert call is not None
        resolution = state.resolution
        context = self._context(packet, state)
        spec = _TOOLS[call.tool]
        if call.tool not in resolution.allowed_tools or call.version != spec.version:
            raise validation._denied()
        if call.slot is not None and call.slot not in context.slots:
            raise validation._denied()
        if any((item.tool, item.slot) == (call.tool, call.slot) for item in resolution.history):
            return replace(state, pending=None, resolution=replace(resolution, reason="repeated_action"))
        self.service._recheck(packet.identity, packet.request, packet.snapshot)
        result = spec.execute(context, call.args)
        self.service._recheck(packet.identity, packet.request, packet.snapshot)
        event = ToolEvent(uuid4(), call.tool, call.version, call.slot, result.outcome)
        stop = result.outcome in {
            "human_review_requested", "ambiguous_evidence", "ambiguous_reference_candidates",
            "reference_search_unavailable", "reference_embedding_input_too_long", "invalid_reference_results",
            "invalid_original",
        }
        fragment = result.fragments[0] if result.outcome == "verified_fragment" and not state.replayed else None
        return replace(state, pending=None, recheck_fragment=fragment, resolution=replace(
            resolution, history=(*resolution.history, event), reason=result.outcome if stop else None,
            fragments=(*resolution.fragments, *result.fragments),
            reference_candidates=result.reference_candidates or resolution.reference_candidates,
            inspection=result.inspection or resolution.inspection,
        ))

    def finish(self, packet: AgentPacket, state: AgentState) -> AgentResolution:
        resolution = state.resolution
        remaining = _unknown(packet)
        reason = resolution.reason or ("human_review_requested" if remaining else "resolved")
        if reason == "resolved" and remaining:
            reason = "remaining_unknown_requires_review"
        review = HumanReviewRequest(
            packet.run_id, packet.request.profile_id, packet.snapshot.manifest.revision, reason, remaining,
        ) if remaining else None
        return replace(resolution, reason=reason, review=review)
