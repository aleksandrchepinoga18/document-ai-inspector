import asyncio
import json
from dataclasses import replace

import httpx
import pytest
from pydantic import SecretStr

pytest.importorskip("langgraph.graph")

from backend.core.config import Settings
from evaluation import e1_langgraph as benchmark
from evaluation.e1_corpus import CASES
from evaluation.e1_metrics import paired, score, summarize
from evaluation.e1_reporting import write_results


CASES_BY_ID = {case.key: case for case in CASES}
SETTINGS = Settings(_env_file=None, ollama_base_url="http://127.0.0.1:11434/v1",
                    ollama_model="synthetic:test", ollama_api_key=SecretStr(""))


def run(case, mode):
    return asyncio.run(benchmark.run_one(CASES_BY_ID[case], mode, SETTINGS, "warm", 0))


def test_scoring_separates_unsupported_match_missing_rule_and_bad_evidence():
    quote = ("a", "subject", "doc", "version", "hash", "source", 0, 4, "text")
    moved = (*quote[:6], 1, 5, "text")
    gold = {"a": {"status": "mismatch", "citations": [quote]}, "b": {"status": "unknown", "citations": []}}
    verdicts = {"a": {"status": "match", "citations": [moved, moved]},
                "other": {"status": "mismatch", "citations": []}}
    result = score(gold, verdicts)
    assert result["false_matches"] == ["a"]
    assert result["missing_rules"] == ["b"] and result["unexpected_rules"] == ["other"]
    assert result["mismatch"]["fp"] == result["mismatch"]["fn"] == result["unknown"]["fn"] == 1
    assert result["evidence"]["fp"] == result["evidence"]["fn"] == 1
    assert score(gold, None, error="timeout")["mismatch"]["fn"] == 1
    assert score({}, None, expected_error="denied", error="denied")["expected_input_outcome"]
    assert score({}, verdicts, expected_error="denied")["unexpected_report"]


@pytest.mark.parametrize("case", tuple(CASES_BY_ID))
def test_production_direct_path_matches_hand_labels_or_known_transient_drop(case):
    row = run(case, "A")
    assert row["score"]["expected_input_outcome"], row
    assert not row["llm_http"] and not row["tools"]
    assert not row["score"]["false_matches"]
    assert row["score"]["evidence"]["fp"] == 0
    transient = CASES_BY_ID[case].fault == "transient_extraction"
    assert row["score"]["evidence"]["fn"] == int(transient)
    assert row["score"]["expected_rules"] - row["score"]["correct_rules"] == int(transient)


@pytest.mark.parametrize(("case", "reason"), [
    ("llm_timeout", "model_unavailable"), ("empty_llm", "invalid_model_tool_call"),
    ("invalid_tool", "unknown_tool"), ("retrieval_unavailable", "reference_search_unavailable"),
    ("forged_quote", "ambiguous_evidence"),
])
def test_injected_fault_passes_through_actual_graph_and_provider(case, reason):
    row = run(case, "C")
    assert row["agent_status"] == "entered"
    assert row["llm_attempts"] == 1
    assert [event["source"] for event in row["llm_http"]] == ["injected"]
    assert row["llm_http"][0]["prompt_tokens"] is None
    assert reason in (row["agent_reason"], *row["warnings"])
    assert row["score"]["correct_rules"] == 2 and row["report_status"] == "unknown"
    assert row["score"]["evidence"]["fp"] == row["score"]["evidence"]["fn"] == row["fragment_count"] == 0
    assert row["timed_out"] == (case == "llm_timeout")


def test_pairs_ignore_order_but_reject_missing_duplicate_or_changed_input():
    inputs = [run("correct", mode) for mode in ("B", "A", "D", "C")]
    assert all(row["score"]["correct_rules"] == 2 for row in inputs)
    assert [row["agent_status"] for row in inputs] == [
        "skipped_no_unknown", "disabled", "skipped_no_unknown", "skipped_no_unknown",
    ]
    assert not any(row["llm_attempts"] for row in inputs)
    assert {row["contrast"] for row in paired(inputs)} == {"B-A", "C-B", "C-A", "D-A", "B-D"}
    for bad in (inputs[:-1], [*inputs, inputs[0]], [*inputs[:-1], {**inputs[-1], "input_sha256": "wrong"}]):
        with pytest.raises(ValueError):
            paired(bad)


@pytest.mark.parametrize("case", ("transient_match", "transient_violation"))
def test_deterministic_replay_resolves_against_gold(case):
    a, b, d = [run(case, mode) for mode in ("A", "B", "D")]
    assert a["results"] != b["results"]
    assert b["agent_reason"] == "resolved"
    assert b["score"]["correct_rules"] == 2
    assert b["score"]["evidence"]["fn"] == 0
    assert "graph.agent_revalidate" in b["stages_ms"]
    c = {**b, "mode": "C"}  # Pair-scoring fixture with identical quality and another tool call.
    c["tools"] = [*b["tools"], b["tools"][0]]
    pairs = {row["contrast"]: row for row in paired([a, b, c, d])}
    ab, bc = pairs["B-A"], pairs["C-B"]
    assert len(ab["correct_resolutions"]) == 1 and ab["evidence_tp_delta"] == 1
    assert not bc["correct_resolutions"] and bc["tool_calls_delta"] == 1
    assert bc["correct_rules_delta"] == bc["evidence_tp_delta"] == 0
    assert pairs["D-A"]["correct_resolutions"] == ab["correct_resolutions"]
    assert not pairs["B-D"]["correct_resolutions"]


@pytest.mark.parametrize("case", tuple(CASES_BY_ID))
def test_python_control_matches_graph_without_building_graph_or_calling_model(case, monkeypatch):
    replay = benchmark.graph._ValidationPipeline._agent_revalidate
    replay_counts = []

    def count_replay(*args):
        replay_counts.append(1)
        return replay(*args)

    monkeypatch.setattr(benchmark.graph._ValidationPipeline, "_agent_revalidate", count_replay)
    b = run(case, "B")
    graph_replays = len(replay_counts)
    replay_counts.clear()

    def forbidden(*args, **kwargs):
        pytest.fail("The Python control must not build a graph or select a model action")

    monkeypatch.setattr(benchmark.graph, "StateGraph", forbidden)
    monkeypatch.setattr(benchmark.agent.EvidenceAgent, "_select_model", forbidden)
    d = run(case, "D")
    for key in ("input_sha256", "gold", "baseline_decisions", "results", "score", "error", "warnings",
                "agent_status", "agent_reason", "agent_fragments", "remaining_review_rules"):
        assert d[key] == b[key], key
    assert list(d["stages_ms"]) == [key.replace("graph.", "python.") for key in b["stages_ms"]]
    assert len(d["tools"]) == len(b["tools"]) <= benchmark.BUDGET
    assert [{k: v for k, v in event.items() if k != "ms"} for event in d["tools"]] == [
        {k: v for k, v in event.items() if k != "ms"} for event in b["tools"]
    ]
    assert not d["llm_attempts"] and not d["llm_http"]
    assert len(replay_counts) == graph_replays <= 1
    if CASES_BY_ID[case].fault == "transient_extraction":
        assert len(replay_counts) == 1


def test_transport_records_available_usage_without_estimating_missing_tokens():
    responses = iter([
        {"usage": {"prompt_tokens": 25, "completion_tokens": 4}, "choices": [{"finish_reason": "stop"}]},
        {"choices": []},
    ])
    events = []
    transport = benchmark.ObservedTransport(httpx.MockTransport(
        lambda _: httpx.Response(200, json=next(responses))), "live", events)
    with httpx.Client(transport=transport) as client:
        for _ in range(2):
            assert client.post("http://unused.invalid", json={"max_tokens": 256}).is_success
    assert [event["prompt_tokens"] for event in events] == [25, None]
    assert [event["completion_tokens"] for event in events] == [4, None]
    assert all(event["generation"] == {"max_tokens": 256} for event in events)


def test_transport_metrics_split_live_and_injected_latency_timeouts_and_usage():
    injected = run("llm_timeout", "C")
    live = {**injected, "llm_attempts": 3, "llm_http": [
        {"source": "live", "error": None, "ms": 10, "prompt_tokens": 25, "completion_tokens": 0},
        {"source": "live", "error": "ReadTimeout", "ms": 30, "prompt_tokens": None, "completion_tokens": None},
        {"source": "live", "error": "ConnectTimeout", "ms": 30, "prompt_tokens": None, "completion_tokens": None},
    ]}
    summary = summarize([live, injected])
    assert summary["timeouts"] == 2 and summary["llm_attempts"] == 4
    assert summary["llm_transport"]["live"] == {
        "runs": 1, "requests": 3, "timeout_runs": 1, "timeout_requests": 2,
        "http_ms": {"n": 3, "p50": 30, "p95": 30},
    }
    injection = summary["llm_transport"]["injected"]
    assert injection["runs"] == injection["requests"] == injection["timeout_runs"] == injection["timeout_requests"] == 1
    assert injection["http_ms"]["p95"] == injected["llm_http"][0]["ms"]
    assert summary["prompt_tokens"] == {"observed_total": 25, "requests_with_usage": 1, "live_requests": 3}
    assert summary["completion_tokens"]["observed_total"] == 0
    assert summarize([injected])["prompt_tokens"]["observed_total"] is None
    base = [run("llm_timeout", mode) for mode in ("A", "B", "D")]
    for row, expected in ((live, (3, 0)), (injected, (0, 1))):
        pair = next(pair for pair in paired([*base, row]) if pair["contrast"] == "C-B")
        assert (pair["live_llm_requests_delta"], pair["injected_llm_requests_delta"]) == expected


def test_ambiguous_evidence_is_serialized_but_cannot_improve_final_score():
    result = run("ambiguous", "B")
    assert result["agent_reason"] == "ambiguous_evidence"
    assert len(result["agent_fragments"]) == 2
    assert json.loads(json.dumps(result["agent_fragments"]))[0]["citations"][0]["anchor"]["start"] == 0
    assert result["score"]["evidence"]["fp"] == result["score"]["evidence"]["fn"] == 0
    assert result["report_status"] == "unknown"


def test_counterbalanced_cold_warm_schedule(monkeypatch):
    class Runtime:
        async def prepare(self, phase):
            return {"state": phase}

    async def probe(case, mode, settings, phase, repeat, model_before):
        return case.key, mode, phase, repeat, model_before

    monkeypatch.setattr(benchmark, "CASES", (CASES_BY_ID["missing"],))
    monkeypatch.setattr(benchmark, "run_one", probe)
    rows = []
    asyncio.run(benchmark.measure(SETTINGS, Runtime(), 2, rows.append))
    assert len(rows) == 16
    assert rows[0][1:4] == ("A", "cold", 0) and rows[8][1:4] == ("C", "warm", 1)
    for offset in range(0, len(rows), 4):
        assert {row[1] for row in rows[offset:offset + 4]} == {"A", "B", "C", "D"}
    assert all(row[1] == "C" for row in rows if row[-1])
    assert [row[-1]["state"] for row in rows if row[-1]] == ["cold", "warm", "warm", "cold"]


def test_ollama_preparation_confirms_digest_without_inference():
    resident = False
    tag = {"name": "synthetic:test", "digest": "1" * 64, "size": 1}

    def handle(request):
        nonlocal resident
        path = request.url.path
        if path == "/api/generate":
            payload = json.loads(request.content)
            assert payload["prompt"] == ""
            resident = payload["keep_alive"] == "10m"
        data = {
            "/api/tags": {"models": [tag]}, "/api/show": {"parameters": "temperature 0"},
            "/api/version": {"version": "test"}, "/api/generate": {"done": True},
            "/api/ps": {"models": [tag] if resident else []},
        }[path]
        return httpx.Response(200, json=data)

    with httpx.Client(base_url="http://unused.invalid", transport=httpx.MockTransport(handle)) as client:
        runtime = benchmark.OllamaRuntime(client, "synthetic:test")
        warm = asyncio.run(runtime.prepare("warm"))
        cold = asyncio.run(runtime.prepare("cold"))
    assert warm["resident"]["digest"] == runtime.metadata["digest"]
    assert cold["resident"] is None


def test_export_with_in_memory_rows(tmp_path):
    rows = [run("correct", mode) for mode in ("A", "B", "C", "D")]
    write_results(tmp_path, rows, paired(rows))
    summary = json.loads((tmp_path / "summary.json").read_text(encoding="utf-8"))
    assert summary["runs"][0]["latency_ms"]["n"] == 1
    assert all(row["prompt_tokens"]["observed_total"] is None for row in summary["runs"])
    assert any(row["mode"] == "D" for row in summary["runs"])
    assert "B−D" in (tmp_path / "report.md").read_text(encoding="utf-8")
    assert ">D</text>" in (tmp_path / "comparison.svg").read_text(encoding="utf-8")
    assert {path.name for path in tmp_path.iterdir()} == {
        "runs.csv", "pairs.csv", "summary.csv", "summary.json", "comparison.svg", "report.md",
    }
