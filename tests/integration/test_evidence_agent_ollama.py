"""Opt-in real inference with synthetic originals and simulated SQL admission."""

import asyncio
import json
import os
from ipaddress import ip_address
from urllib.parse import urlsplit

import httpx
import pytest
from jsonschema import Draft202012Validator
from pydantic import SecretStr


pytest.importorskip("langgraph.graph")
from backend.comparison.validation_graph import PublishedValidationGraph


MODEL = "qwen2.5:7b-instruct"


def _configured_endpoint() -> str:
    if os.environ.get("RUN_EVIDENCE_AGENT_OLLAMA_TESTS") != "1":
        pytest.skip("Set RUN_EVIDENCE_AGENT_OLLAMA_TESTS=1 to enable real inference.")
    endpoint = os.environ.get("OLLAMA_BASE_URL", "").strip().rstrip("/")
    if not endpoint:
        pytest.fail("Set OLLAMA_BASE_URL to the local Ollama OpenAI-compatible base URL ending in /v1.")
    try:
        url = urlsplit(endpoint)
        host = url.hostname
        loopback = host == "localhost" or ip_address(host or "").is_loopback
        if (not loopback or url.scheme not in {"http", "https"} or url.path != "/v1"
                or url.username is not None or url.password is not None or url.query or url.fragment):
            raise ValueError
        _ = url.port
    except ValueError:
        pytest.fail("OLLAMA_BASE_URL must use a loopback host and the /v1 path, with no credentials or query.")
    return endpoint


@pytest.mark.external
def test_real_ollama_selects_and_executes_one_valid_tool(packet, monkeypatch):
    endpoint = _configured_endpoint()
    packet.service.settings = packet.settings.model_copy(update={
        "ollama_base_url": endpoint, "ollama_model": MODEL, "ollama_api_key": SecretStr(""),
    })
    claims = ("Measured voltage: 24 V", "Measured voltage: 48 V")
    del packet.admission[packet.subject.version_id]
    subject = packet.add(*claims, kind="inspection")
    request = packet.request.model_copy(update={"documents": (subject, packet.annex)})

    requests, completions = [], []
    send = httpx.Client.send

    def observe(client, outbound, **kwargs):
        assert not requests, "The integration test allows only one HTTP request."
        assert outbound.method == "POST"
        assert outbound.url == httpx.URL(f"{endpoint}/chat/completions")
        requests.append(json.loads(outbound.content))
        response = send(client, outbound, **kwargs)
        if response.is_success:
            completions.append(response.json())
        return response

    monkeypatch.setattr(httpx.Client, "send", observe)
    baseline = asyncio.run(PublishedValidationGraph(packet.service).run(packet.actor, request))
    assert baseline.status == "completed" and baseline.report.status == "unknown"
    assert not requests
    result = asyncio.run(PublishedValidationGraph(
        packet.service, agent_mode="ollama", agent_budget=1, operation_timeout=8,
    ).run(packet.actor, request))

    assert result.status == "completed", result.error
    resolution = result.agent
    assert resolution is not None and resolution.planner_issue is None, resolution
    assert len(requests) == len(completions) == 1, "Expected one real, successful Ollama completion."
    payload, = requests
    assert payload["model"] == MODEL and 0 < payload["max_tokens"] <= 256
    assert payload["response_format"]["type"] == "json_schema"
    schema = payload["response_format"]["json_schema"]["schema"]
    response = completions[0]["choices"][0]["message"]["content"]
    assert 0 < len(response) <= 1024
    selection = json.loads(response)
    Draft202012Validator(schema).validate(selection)

    event, = resolution.history
    assert resolution.attempts == 1
    assert event.tool == selection["tool"] in resolution.allowed_tools
    assert event.version == selection["version"] == 1
    assert event.slot == selection["arguments"].get("slot")
    assert result.report.status == "unknown" and resolution.review is not None
    assert result.report.model_dump(exclude={"run_id"}) == baseline.report.model_dump(exclude={"run_id"})

    if event.tool == "requirement_inspection":
        assert event.outcome == "requirement_inspected"
        assert resolution.inspection.profile_revision == 3
        assert resolution.inspection.specification.maximum == "24"
    elif event.tool == "human_review_request":
        assert event.outcome == "human_review_requested"
        assert resolution.review.items == (resolution.target,)
    elif event.tool == "evidence_lookup":
        pin = result.report.documents[event.slot].pin
        expected = {
            subject.version_id: claims,
            packet.reference.version_id: ("Voltage limit: at most 24 V",),
            packet.annex.version_id: (),
        }[pin.version_id]
        assert event.outcome == {
            0: "no_verified_fragment", 1: "verified_fragment", 2: "ambiguous_evidence",
        }[len(expected)]
        assert tuple(fragment.citations[0].text for fragment in resolution.fragments) == expected
        for fragment in resolution.fragments:
            assert fragment.pin == pin
            citation, = fragment.citations
            assert citation.anchor.source_id.startswith("word/document.xml:")
            assert (citation.anchor.start, citation.anchor.end) == (0, len(citation.text))
    else:
        pytest.fail("The synthetic packet has no other configured tools.")
