import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import httpx
import pytest
from sqlalchemy.exc import OperationalError

from backend.comparison import validation
from backend.documents.errors import DocumentError
from backend.llm.errors import LLMError
from backend.llm.providers import OllamaProvider, ProviderReply
from backend.retrieval import search
from backend.retrieval.chunks import Anchor, SourceText
from backend.retrieval.search import SearchHit, SearchResult


pytest.importorskip("langgraph.graph")
from backend.comparison import evidence_agent as agent
from backend.comparison.validation_graph import PublishedValidationGraph


def run(packet, request=None, **options):
    return asyncio.run(PublishedValidationGraph(packet.service, **options).run(
        packet.actor, packet.request if request is None else request,
    ))


def call(name, arguments=None, *, version=1):
    return json.dumps({"tool": name, "version": version, "arguments": {} if arguments is None else arguments})


def model(monkeypatch, *replies):
    provider = Mock()
    provider.complete.side_effect = [reply if isinstance(reply, Exception) else ProviderReply(reply, 1)
                                     for reply in replies]
    factory = Mock(return_value=provider)
    monkeypatch.setattr(agent, "create_provider", factory)
    return factory, provider


def replace_subject(packet, *paragraphs):
    del packet.admission[packet.subject.version_id]
    subject = packet.add(*paragraphs, kind="inspection")
    request = packet.request.model_copy(update={"documents": (subject, packet.annex)})
    slots = sorted({subject.version_id, packet.annex.version_id, packet.reference.version_id})
    return request, subject, f"d{slots.index(subject.version_id)}"


@pytest.mark.parametrize(("voltage", "expected"), [("24000 mV", "match"), ("48 V", "mismatch")])
def test_agent_is_optional_and_skips_already_conclusive_report(packet, monkeypatch, voltage, expected):
    request, _, _ = replace_subject(packet, f"Measured voltage: {voltage}")
    factory, _ = model(monkeypatch)
    search_call = Mock()
    monkeypatch.setattr(agent, "search_references", search_call)
    result = run(packet, request, agent_mode="ollama", retrieval=(Mock(), Mock()))
    assert result.agent is None and result.report.status == expected
    baseline = run(packet, request)
    direct = validation.ValidationReport.model_validate_json(packet.service.start(packet.actor, request))
    for candidate in (result.report, baseline.report):
        assert candidate.model_dump(exclude={"run_id"}) == direct.model_dump(exclude={"run_id"})
    factory.assert_not_called()
    search_call.assert_not_called()


def test_local_selection_and_manual_review_preserve_unknown(packet):
    request, _, _ = replace_subject(packet, "Unrelated note")
    result = run(packet, request, agent_mode="deterministic")
    assert result.report.status == "unknown"
    assert result.agent.history[0].tool == "evidence_lookup"
    assert result.agent.history[-1].tool == "human_review_request"
    ids = {event.call_id for event in result.agent.history}
    assert len(ids) == len(result.agent.history) == result.agent.attempts
    assert result.agent.inspection.specification.maximum == "24"
    assert result.agent.inspection.profile_revision == 3
    assert result.agent.review.run_id == result.run_id
    assert result.agent.review.items == (result.agent.target,)


def test_budget_produces_review_without_running_extra_tools(packet):
    request, _, _ = replace_subject(packet, "Unrelated note")
    result = run(packet, request, agent_mode="deterministic", agent_budget=1)
    assert result.report.status == "unknown"
    assert result.agent.reason == "step_budget_exhausted"
    assert result.agent.attempts == len(result.agent.history) == 1
    assert result.agent.review.reason == "step_budget_exhausted"


def test_verified_ooxml_quotes_do_not_select_among_conflicting_values(packet, monkeypatch):
    request, subject, slot = replace_subject(packet, "Measured voltage: 24 V", "Measured voltage: 48 V")
    _, provider = model(monkeypatch, call("evidence_lookup", {"slot": slot}))
    result = run(packet, request, agent_mode="ollama")
    assert result.report.status == "unknown" and not result.report.complete
    assert result.agent.reason == "ambiguous_evidence"
    assert [fragment.citations[0].text for fragment in result.agent.fragments] == [
        "Measured voltage: 24 V", "Measured voltage: 48 V",
    ]
    for fragment in result.agent.fragments:
        assert fragment.pin.version_id == subject.version_id
        assert fragment.pin.source_hash == packet.admission[subject.version_id].source_hash
        assert fragment.citations[0].anchor.source_id.startswith("word/document.xml:")
    assert result.agent.review is not None
    provider.complete.assert_called_once()


def test_replay_can_resolve_a_transient_extraction_failure_via_existing_validator(packet, monkeypatch):
    prepare = validation._prepare_set
    original_facts = Mock(wraps=prepare)

    def missing_once(document_set, *args, **kwargs):
        facts, unavailable = original_facts(document_set, *args, **kwargs)
        if original_facts.call_count == 1:
            subject = next(slot for slot in document_set.slots if slot.expected.version_id == packet.subject.version_id)
            path = f"{subject.alias}.f0"
            del facts[path]
            unavailable[path] = "missing_or_unverified_field"
        return facts, unavailable

    monkeypatch.setattr(validation, "_prepare_set", missing_once)
    result = run(packet, agent_mode="deterministic")
    assert result.report.status == "match" and result.agent.reason == "resolved"
    assert result.agent.review is None
    fragment, = result.agent.fragments
    observed, = result.report.results[0].subject_evidence
    assert fragment.pin == observed.pin and fragment.citations == observed.citations
    assert original_facts.call_count == 2


def test_incorrect_ooxml_offsets_are_discarded(packet, monkeypatch):
    request, _, slot = replace_subject(packet, "Measured voltage: 24 V", "Measured voltage: 48 V")
    matching = agent.matching_claims

    def bad_anchor(sources, label):
        claims, _ = matching(sources, label)
        claim = claims[0]
        forged = SourceText(Anchor(claim.citation.anchor.source_id, 0, 3), "fabricated")
        return (replace(claim, citation=forged),), False

    monkeypatch.setattr(agent, "matching_claims", bad_anchor)
    model(monkeypatch, call("evidence_lookup", {"slot": slot}))
    result = run(packet, request, agent_mode="ollama", agent_budget=1)
    assert result.report.status == "unknown"
    assert not result.agent.fragments
    assert result.agent.history[0].outcome == "no_verified_fragment"


@pytest.mark.parametrize(("reply", "reason"), [
    (call("shell"), "unknown_tool"),
    (call("evidence_lookup", {"slot": "d0", "version_id": str(uuid4())}), "invalid_tool_arguments"),
    (call("reference_retrieval"), "tool_not_allowed"),
    (call("human_review_request", version=3), "unsupported_tool_version"),
    (call("human_review_request", version=True), "invalid_model_tool_call"),
    *((
        json.dumps({"tool": "human_review_request", "version": 1, "arguments": {}, "status": status}),
        "invalid_model_tool_call",
    ) for status in ("match", "mismatch", "unknown")),
    (call("evidence_lookup", {
        "slot": "d0", "citations": [{"source_id": "word/document.xml:/forged", "text": "Measured voltage: 24 V"}],
    }), "invalid_tool_arguments"),
    ('{"tool":"evidence_lookup","tool":"human_review_request","version":1,"arguments":{}}', "invalid_model_tool_call"),
    ("truncated", "invalid_model_tool_call"),
    (LLMError("incomplete_llm_response", "provider tool call"), "invalid_model_tool_call"),
])
def test_rejects_untrusted_model_calls_with_structured_review(packet, monkeypatch, reply, reason):
    request, _, _ = replace_subject(packet, "Unrelated note")
    baseline = run(packet, request).report
    _, provider = model(monkeypatch, reply)
    result = run(packet, request, agent_mode="ollama")
    assert result.report.status == "unknown"
    assert result.report.model_dump(exclude={"run_id"}) == baseline.model_dump(exclude={"run_id"})
    assert not result.agent.fragments
    assert result.agent.reason == result.agent.review.reason == reason
    assert result.agent.attempts == 1 and not result.agent.history
    provider.complete.assert_called_once()


def test_repeated_model_action_is_not_executed_twice(packet, monkeypatch):
    request, _, slot = replace_subject(packet, "Unrelated note")
    reply = call("evidence_lookup", {"slot": slot})
    _, provider = model(monkeypatch, reply, reply)
    result = run(packet, request, agent_mode="ollama")
    assert result.report.status == "unknown" and result.agent.reason == "repeated_action"
    assert len(result.agent.history) == 1 and provider.complete.call_count == 2


def test_model_timeout_or_unavailability_uses_local_fallback(packet, monkeypatch):
    request, _, _ = replace_subject(packet, "Unrelated note")
    requests = []

    def offline(http_request):
        requests.append(http_request)
        raise httpx.ConnectError("private diagnostic", request=http_request)

    def configured(name, settings):
        assert name == "ollama"
        assert settings.llm_max_retries == 0 and settings.llm_max_tokens == 256
        return OllamaProvider(settings.model_copy(update={
            "ollama_base_url": "http://localhost:11434/v1", "ollama_model": "synthetic",
        }), transport=httpx.MockTransport(offline))

    monkeypatch.setattr(agent, "create_provider", configured)
    baseline = run(packet, request, agent_mode="deterministic", agent_budget=1)
    result = run(packet, request, agent_mode="ollama", agent_budget=1)
    assert result.report.status == "unknown" and result.agent.planner_issue == "model_unavailable"
    expected, = baseline.agent.history
    actual, = result.agent.history
    assert (actual.tool, actual.slot, actual.outcome) == (expected.tool, expected.slot, expected.outcome)
    assert actual.tool == "evidence_lookup"
    assert result.report.model_dump(exclude={"run_id"}) == baseline.report.model_dump(exclude={"run_id"})
    assert "private diagnostic" not in repr(result)
    assert len(requests) == 1


def test_provider_uses_structured_json_and_model_gets_only_aliases(packet, monkeypatch):
    request, _, _ = replace_subject(packet, "PRIVATE original text")
    seen = []

    def complete(http_request):
        payload = json.loads(http_request.content)
        seen.append(payload)
        return httpx.Response(200, json={
            "id": "test", "created": 1, "model": "synthetic", "object": "chat.completion",
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": call("human_review_request")}}],
        })

    def configured(name, settings):
        assert name == "ollama"
        return OllamaProvider(settings.model_copy(update={
            "ollama_base_url": "http://localhost:11434/v1", "ollama_model": "synthetic",
        }), transport=httpx.MockTransport(complete))

    monkeypatch.setattr(agent, "create_provider", configured)
    result = run(packet, request, agent_mode="ollama")
    assert result.agent.history[0].tool == "human_review_request"
    payload, = seen
    assert payload["response_format"]["type"] == "json_schema"
    assert payload["max_tokens"] == 256
    assert "PRIVATE" not in json.dumps(payload)
    assert packet.actor.subject not in json.dumps(payload)
    assert str(request.project_id) not in json.dumps(payload)


def test_out_of_scope_slot_fails_closed(packet, monkeypatch):
    request, _, _ = replace_subject(packet, "Unrelated note")
    _, provider = model(monkeypatch, call("evidence_lookup", {"slot": "d99"}))
    result = run(packet, request, agent_mode="ollama")
    assert result.error.code == "validation_access_denied"
    assert result.report is None and result.agent is None
    assert packet.storage.read.call_count == 3
    provider.complete.assert_called_once()


def test_tool_rechecks_sql_admission_after_model_and_does_not_retry_revocation(packet, monkeypatch):
    request, subject, slot = replace_subject(packet, "Unrelated note")

    def revoked(*_args, **_kwargs):
        del packet.admission[subject.version_id]
        return ProviderReply(call("evidence_lookup", {"slot": slot}), 1)

    provider = Mock()
    provider.complete.side_effect = revoked
    monkeypatch.setattr(agent, "create_provider", Mock(return_value=provider))
    result = run(packet, request, agent_mode="ollama")
    assert result.error.stage == "agent_execute"
    assert result.error.code == "comparison_reference_snapshot_changed"
    assert result.report is None and result.agent is None
    assert packet.storage.read.call_count == 3
    provider.complete.assert_called_once()


def test_hash_mismatch_during_lookup_blocks_evidence_and_report(packet, monkeypatch):
    request, subject, slot = replace_subject(packet, "Unrelated note")

    def tamper(*_args, **_kwargs):
        key = packet.metadata[subject.version_id][4]
        original = packet.originals[key]
        packet.originals[key] = bytes([original[0] ^ 1]) + original[1:]
        return ProviderReply(call("evidence_lookup", {"slot": slot}), 1)

    provider = Mock()
    provider.complete.side_effect = tamper
    monkeypatch.setattr(agent, "create_provider", Mock(return_value=provider))
    result = run(packet, request, agent_mode="ollama")
    assert result.error.stage == "agent_execute"
    assert result.error.code == "validation_original_invalid"
    assert result.report is None and result.agent is None


def hit_for(admitted):
    chunk = SimpleNamespace(document_id=admitted.document_id, version_id=admitted.version_id,
                            source_hash=admitted.source_hash, text="Measured voltage: 24 V")
    return SearchHit(chunk, admitted.revision, admitted.policy_revision, 1)


def test_hybrid_results_restricted_to_published_pins_and_never_used_as_facts(packet, monkeypatch):
    request, _, _ = replace_subject(packet, "Unrelated note")
    reference = packet.admission[packet.reference.version_id]
    hybrid = Mock(return_value=SearchResult("test", "hybrid_rrf", (hit_for(reference),)))
    monkeypatch.setattr(agent, "search_references", hybrid)
    model(monkeypatch, call("reference_retrieval"))
    result = run(packet, request, agent_mode="ollama", retrieval=(Mock(), Mock()), agent_budget=1)
    assert result.report.status == "unknown" and result.agent.reference_candidates == (reference.version_id,)
    assert not result.report.results[0].subject_evidence
    assert hybrid.call_args.kwargs["version_ids"] == {reference.version_id}
    assert hybrid.call_args.args[5] == packet.actor
    assert hybrid.call_args.args[7] == "Voltage limit"


def test_ambiguous_hybrid_candidates_request_review_without_promoting_evidence(packet, monkeypatch):
    request, _, _ = replace_subject(packet, "Unrelated note")
    other_reference = packet.add("Voltage limit: at most 24 V", kind="specification")
    manifest = packet.manifest.return_value
    voltage, identifier = manifest.requirements
    versions = voltage.version_ids | {other_reference.version_id}
    packet.manifest.return_value = replace(manifest, requirements=(replace(voltage, version_ids=versions), identifier))
    hybrid = Mock(return_value=SearchResult("test", "hybrid_rrf", tuple(
        hit_for(packet.admission[version]) for version in versions
    )))
    monkeypatch.setattr(agent, "search_references", hybrid)
    model(monkeypatch, call("reference_retrieval"))
    result = run(packet, request, agent_mode="ollama", retrieval=(Mock(), Mock()))
    assert result.report.status == "unknown"
    assert result.agent.reason == result.agent.review.reason == "ambiguous_reference_candidates"
    assert set(result.agent.reference_candidates) == versions
    assert not result.agent.fragments


@pytest.mark.parametrize("kind", ["oversized", "unpublished_version"])
def test_rejects_invalid_hybrid_results(packet, monkeypatch, kind):
    request, _, _ = replace_subject(packet, "Unrelated note")
    if kind == "oversized":
        hits = (hit_for(packet.admission[packet.reference.version_id]),) * 5
    else:
        hits = (hit_for(packet.admission[packet.annex.version_id]),)
    monkeypatch.setattr(agent, "search_references", Mock(return_value=SearchResult("test", "hybrid_rrf", hits)))
    model(monkeypatch, call("reference_retrieval"))
    result = run(packet, request, agent_mode="ollama", retrieval=(Mock(), Mock()), agent_budget=1)
    if kind == "oversized":
        assert result.agent.reason == "invalid_reference_results"
        assert not result.agent.reference_candidates and result.report.status == "unknown"
    else:
        assert result.error.code == "validation_access_denied"
        assert result.report is None


@pytest.mark.parametrize(("exc", "failure"), [
    (DocumentError("reference_search_unavailable", "private details", 503), None),
    (OperationalError("read", {}, RuntimeError("private details")), "validation_database_failed"),
    (DocumentError("reference_access_denied", "private details", 403), "reference_access_denied"),
])
def test_agent_exposes_search_outages_and_fails_closed_on_sql_or_acl(packet, monkeypatch, exc, failure):
    request, _, _ = replace_subject(packet, "Unrelated note")
    hybrid = Mock(side_effect=exc)
    monkeypatch.setattr(agent, "search_references", hybrid)
    model(monkeypatch, call("reference_retrieval"))
    result = run(packet, request, agent_mode="ollama", retrieval=(Mock(), Mock()))
    if failure:
        assert result.error.code == failure and result.report is None
    else:
        assert result.report.status == "unknown"
        assert result.agent.reason == result.agent.review.reason == "reference_search_unavailable"
    hybrid.assert_called_once()
    assert "private details" not in repr(result)


def test_scoped_retrieval_checks_exact_sql_pairs_before_returning_hit(packet, monkeypatch):
    admitted = packet.admission[packet.reference.version_id]
    allowed = frozenset({admitted.version_id})
    eligibility = Mock(return_value=(admitted,))
    monkeypatch.setattr(search, "list_eligible_versions", eligibility)
    embedder, qdrant = Mock(test_only=False), Mock()
    monkeypatch.setattr(search, "_generation", lambda *_: ("mock", {"point_count": 1, "vocabulary": ["voltage"]}))
    hit_id = uuid4()
    monkeypatch.setattr(search, "_ranked", lambda *_: [(hit_id, admitted, 1.0)])
    chunk = Mock()
    monkeypatch.setattr(search, "_source_chunks", lambda *_: {(admitted.version_id, hit_id): chunk})
    recheck = Mock(side_effect=[(admitted,), ()])
    monkeypatch.setattr(search, "check_eligible_versions", recheck)
    criteria = search.RetrievalCriteria(packet.request.project_id, "corp", "packet")
    args = (packet.primary, packet.storage, packet.settings, qdrant, embedder, packet.actor, criteria, "voltage")
    result = search.search_references(*args, mode="bm25_only", version_ids=allowed)
    assert result.hits[0].chunk is chunk
    assert eligibility.call_args.kwargs["version_ids"] == allowed
    assert recheck.call_args.args[3] == {search.VersionRevision(admitted.version_id, admitted.policy_revision)}
    with pytest.raises(DocumentError) as error:
        search.search_references(*args, mode="bm25_only", version_ids=allowed)
    assert error.value.code == "reference_search_snapshot_changed"
