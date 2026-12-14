"""Compare the published validation entry points on fixed synthetic originals."""

import argparse
import asyncio
import json
import platform
import subprocess
from collections import defaultdict
from contextlib import ExitStack
from dataclasses import asdict, replace
from functools import wraps
from hashlib import sha256
from importlib.metadata import version
from ipaddress import ip_address
from pathlib import Path
from time import perf_counter, process_time
from unittest.mock import patch

import httpx
from pydantic import SecretStr

from backend.comparison import evidence_agent as agent, validation, validation_graph as graph
from backend.core.config import Settings
from backend.documents.errors import DocumentError
from backend.llm.errors import LLMError
from backend.llm.providers import OllamaProvider
from backend.retrieval import search
from backend.retrieval.indexer import OllamaEmbeddings
from backend.retrieval.qdrant import Qdrant
from evaluation.e1_corpus import CASES, citation_key, packet
from evaluation.e1_metrics import MODES, paired, score
from evaluation.e1_python import SequentialValidation
from evaluation.e1_reporting import write_results


ROOT = Path(__file__).resolve().parents[1]
BUDGET = agent.MAX_AGENT_CALLS
OPERATION_TIMEOUT = 30
SCRIPTED = {"empty_llm", "llm_timeout", "invalid_tool", "retrieval_unavailable", "forged_quote"}
INVALID_SELECTIONS = {"invalid_model_tool_call", "unknown_tool", "tool_not_allowed", "unsupported_tool_version",
                      "invalid_tool_arguments"}


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def scripted_reply(fault, slot):
    def handle(request):
        if fault == "llm_timeout":
            raise httpx.ReadTimeout("Injected timeout", request=request)
        name, args = {
            "empty_llm": (None, {}),
            "invalid_tool": ("unsupported_fixture_action", {}),
            "retrieval_unavailable": ("reference_retrieval", {}),
            "forged_quote": ("evidence_lookup", {"slot": slot}),
        }[fault]
        content = json.dumps(dict(tool=name, version=1, arguments=args)) if name else ""
        return httpx.Response(200, json={
            "id": "injected", "object": "chat.completion", "created": 0, "model": "injected",
            "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": content}}],
        })

    return httpx.MockTransport(handle)


class ObservedTransport(httpx.BaseTransport):
    def __init__(self, inner, source, events):
        self.inner, self.source, self.events = inner, source, events

    def handle_request(self, request):
        body = json.loads(request.content)
        event = {"source": self.source, "http_status": None, "error": None,
                 "prompt_tokens": None, "completion_tokens": None,
                 "generation": {key: body[key] for key in ("model", "temperature", "max_tokens", "stream", "seed")
                                if key in body},
                 "schema_sha256": digest(body.get("response_format")), "finish_reason": None}
        start = perf_counter()
        try:
            response = self.inner.handle_request(request)
            event["http_status"] = response.status_code
            response.read()
            if response.is_success:
                try:
                    payload = response.json()
                    usage = payload.get("usage") or {}
                    choices = payload.get("choices") or []
                    event["finish_reason"] = choices[0].get("finish_reason") if choices else None
                    for key in ("prompt_tokens", "completion_tokens"):
                        value = usage.get(key)
                        if self.source == "live" and type(value) is int and value >= 0:
                            event[key] = value
                except (ValueError, AttributeError, IndexError, KeyError, TypeError):
                    pass  # The production provider handles malformed responses.
            return response
        except httpx.HTTPError as error:
            event["error"] = type(error).__name__
            raise
        finally:
            event["ms"] = (perf_counter() - start) * 1000
            self.events.append(event)

    def close(self):
        self.inner.close()


def observe(stack, case, fixture, mode, stages, baseline, tools, attempts, llm_http):
    def timed(label, call):
        @wraps(call)
        def measure(*args, **kwargs):
            start = perf_counter()
            try:
                return call(*args, **kwargs)
            finally:
                stages[label] += (perf_counter() - start) * 1000
        return measure

    resolve = validation._resolve_uncertainty

    def capture(*args):
        results = resolve(*args)
        if not baseline:
            baseline.update((item.rule_id, item.decision.status) for item in results)
        return results

    stack.enter_context(patch.object(validation, "_resolve_uncertainty", capture))
    if mode == "A":
        for name in ("_validation_subject", "_load_snapshot", "_compile", "_extract_evidence", "evaluate_program",
                     "_resolve_uncertainty", "_build_report", "_serialize_report"):
            stack.enter_context(patch.object(validation, name, timed(f"direct.{name}", getattr(validation, name))))
        for name in ("_verify_originals", "_recheck"):
            service = fixture.service
            stack.enter_context(patch.object(service, name, timed(f"direct.{name}", getattr(service, name))))
        return

    bounded_operation = graph._bounded_operation
    stage_prefix = "python" if mode == "D" else "graph"

    def timed_operation(operation, name, timeout):
        run = bounded_operation(operation, name, timeout)

        @wraps(run)
        async def measure(*args, **kwargs):
            start = perf_counter()
            try:
                return await run(*args, **kwargs)
            finally:
                stages[f"{stage_prefix}.{name}"] += (perf_counter() - start) * 1000
        return measure

    stack.enter_context(patch.object(graph, "_bounded_operation", timed_operation))

    def tool_call(name, operation):
        def execute(context, args):
            event = {"tool": name, "slot": getattr(args, "slot", None), "outcome": None, "error": None}
            start = perf_counter()
            try:
                result = operation(context, args)
                event["outcome"] = result.outcome
                return result
            except DocumentError as error:
                event["error"] = error.code
                raise
            finally:
                event["ms"] = (perf_counter() - start) * 1000
                tools.append(event)
        return execute

    stack.enter_context(patch.object(agent, "_TOOLS", {
        name: replace(spec, execute=tool_call(name, spec.execute)) for name, spec in agent._TOOLS.items()
    }))
    select = agent.EvidenceAgent._select_model

    def select_model(self, context, state):
        event = {"error": None}
        attempts.append(event)
        start = perf_counter()
        try:
            return select(self, context, state)
        except LLMError as error:
            event["error"] = error.code
            raise
        except (ValueError, RecursionError):
            event["error"] = "invalid_model_tool_call"
            raise
        finally:
            event["ms"] = (perf_counter() - start) * 1000

    stack.enter_context(patch.object(agent.EvidenceAgent, "_select_model", select_model))
    scripted = case.fault in SCRIPTED

    def provider(name, settings):
        inner = scripted_reply(case.fault, fixture.subject_slot) if scripted else httpx.HTTPTransport()
        return OllamaProvider(settings, transport=ObservedTransport(inner, "injected" if scripted else "live", llm_http))

    stack.enter_context(patch.object(agent, "create_provider", provider))
    if case.fault == "forged_quote":
        matching = agent.matching_claims

        def forge(sources, label):
            claims, blocked = matching(sources, label)
            return tuple(replace(claim, citation=replace(claim.citation, text="fabricated")) for claim in claims), blocked

        stack.enter_context(patch.object(agent, "matching_claims", forge))


def retrieval_boundary(case, stack):
    def offline(request):
        raise httpx.ConnectError("Injected Qdrant outage", request=request)

    qhttp = stack.enter_context(httpx.Client(base_url="http://qdrant.invalid", transport=httpx.MockTransport(offline)))
    ehttp = stack.enter_context(httpx.Client(base_url="http://embeddings.invalid", transport=httpx.MockTransport(offline)))
    if case.fault != "retrieval_unavailable":
        # A synthetic empty index. Eligibility and routing still run through search_references.
        stack.enter_context(patch.object(search, "_generation", return_value=("synthetic-empty", {"point_count": 0})))
    return Qdrant(qhttp), OllamaEmbeddings(ehttp, model="nomic-embed-text:synthetic", digest="0" * 64,
                                          dimension=768, context=1024)


def report_results(report):
    output = {}
    for item in report.results:
        if item.rule_id in output:
            raise ValueError(f"Duplicate rule ID {item.rule_id}")
        citations = []
        for role, facts in (("subject", item.subject_evidence), ("reference", item.reference_evidence)):
            for fact in facts:
                for quote in fact.citations:
                    pin, anchor = fact.pin, quote.anchor
                    citations.append(citation_key(item.rule_id, role, pin.document_id, pin.version_id, pin.source_hash,
                                                  anchor.source_id, anchor.start, anchor.end, quote.text))
        output[item.rule_id] = {"status": item.decision.status, "reason": item.decision.reason, "citations": citations}
    return output


async def run_one(case, mode, settings, phase, repeat, model_before=None):
    stages, baseline = defaultdict(float), {}
    tools, llm_http, attempts = [], [], []
    report = body = issue = resolution = run_id = exception_type = None
    warnings = []
    with ExitStack() as stack:
        fixture = packet(case, settings, stack)
        observe(stack, case, fixture, mode, stages, baseline, tools, attempts, llm_http)
        if mode != "A":
            controls = {"agent_budget": BUDGET, "retrieval": retrieval_boundary(case, stack),
                        "operation_timeout": OPERATION_TIMEOUT}
            if mode == "D":
                workflow = SequentialValidation(fixture.service, **controls)
            else:
                workflow = graph.PublishedValidationGraph(
                    fixture.service, agent_mode={"B": "deterministic", "C": "ollama"}[mode], **controls,
                )
        wall, cpu = perf_counter(), process_time()
        try:
            if mode == "A":
                body = fixture.service.start(fixture.actor, fixture.request)
            else:
                run = await workflow.run(fixture.actor, fixture.request)
                report, issue, resolution = run.report, run.error, run.agent
                run_id = run.run_id
                warnings = [warning.code for warning in run.warnings]
        except DocumentError as error:
            issue = graph.RunIssue(None, error.code)
        except Exception as error:
            issue = graph.RunIssue(None, "benchmark_entry_point_error")
            exception_type = type(error).__name__
        finally:
            latency_ms, cpu_ms = (perf_counter() - wall) * 1000, (process_time() - cpu) * 1000
        if body is not None:
            report = validation.ValidationReport.model_validate_json(body)
            run_id = report.run_id
        results = report_results(report) if report is not None else None
        request = fixture.request.model_dump(mode="json")
        input_config = {"request": request, "documents": fixture.documents, "case": asdict(case)}
        actual_error = issue.code if issue else None
        reason = resolution.reason if resolution else None
        errors = set(filter(None, [actual_error, *(event["error"] for event in attempts),
                                   *(event["error"] for event in tools)]))
        if reason in INVALID_SELECTIONS:
            errors.add(reason)
        agent_status = "disabled" if mode == "A" else "not_reached"
        if mode != "A" and baseline:
            agent_status = "entered" if any(stage.endswith(".agent_start") for stage in stages) else (
                "skipped_no_unknown" if "unknown" not in baseline.values() else "not_reached"
            )
        return {
            "case": case.key, "fault": case.fault, "mode": mode, "phase": phase, "repeat": repeat,
            "run_id": str(run_id) if run_id else None,
            "input_sha256": digest(input_config), "input": input_config,
            "model_before": model_before, "agent_status": agent_status, "agent_reason": reason,
            "target_rule": str(resolution.target.rule_id) if resolution else None,
            "remaining_review_rules": [str(item.rule_id) for item in resolution.review.items]
            if resolution and resolution.review else [],
            "fragment_count": len(resolution.fragments) if resolution else 0,
            "agent_fragments": [{
                "rule_id": str(fragment.rule_id), "pin": fragment.pin.model_dump(mode="json"),
                "citations": [asdict(citation) for citation in fragment.citations],
            } for fragment in resolution.fragments] if resolution else [],
            "baseline_decisions": baseline, "report_status": report.status if report else None,
            "report_complete": report.complete if report else None, "results": results, "gold": fixture.gold,
            "expected_error": case.error, "error": asdict(issue) if issue else None, "errors": sorted(errors),
            "warnings": warnings, "timed_out": any("timeout" in code for code in errors),
            "exception_type": exception_type,
            "llm_attempts": len(attempts), "llm_selections": attempts, "llm_http": llm_http, "tools": tools,
            "latency_ms": latency_ms, "process_cpu_ms": cpu_ms, "stages_ms": dict(stages),
            "score": score(fixture.gold, results, expected_error=case.error, error=actual_error),
        }


def local_endpoint(value):
    url = httpx.URL(value)
    if (url.scheme not in {"http", "https"} or not url.host or url.userinfo or url.query or url.fragment
            or url.path.rstrip("/") != "/v1"
            or (url.host != "localhost" and not ip_address(url.host).is_loopback)):
        raise ValueError("Use a loopback Ollama URL with /v1.")
    return str(url).rstrip("/")


class OllamaRuntime:
    def __init__(self, client, model):
        self.client, self.model = client, model
        tags = client.get("/api/tags").raise_for_status().json()["models"]
        tag = next((entry for entry in tags if model == entry["name"]), None)
        if tag is None:
            raise ValueError(f"Use an installed local Ollama tag. Missing tag {model!r}.")
        show = client.post("/api/show", json={"model": model}).raise_for_status().json()
        self.metadata = {
            "version": client.get("/api/version").raise_for_status().json()["version"],
            "model": model, "digest": tag["digest"], "model_size_bytes": tag["size"],
            "details": show.get("details"), "parameters": show.get("parameters"),
            "model_info": show.get("model_info"), "definition_sha256": digest(show),
        }

    async def prepare(self, phase):
        warm = phase == "warm"
        start = perf_counter()
        self.client.post("/api/generate", json={
            "model": self.model, "prompt": "", "stream": False, "keep_alive": "10m" if warm else 0,
        }).raise_for_status()
        for _ in range(50):
            models = self.client.get("/api/ps").raise_for_status().json()["models"]
            resident = next((item for item in models if item["digest"] == self.metadata["digest"]), None)
            if (resident is not None) == warm:
                return {"state": phase, "resident": resident, "preparation_ms": (perf_counter() - start) * 1000}
            await asyncio.sleep(0.1)
        raise RuntimeError(f"Ollama residency did not reach {phase!r} for {self.model!r}.")


def live_candidate(case):
    return case.fault not in SCRIPTED and not case.error and (
        "unknown" in case.decisions or case.fault == "transient_extraction"
    )


async def measure(settings, runtime, repeats, record):
    for repeat in range(repeats):
        phases = ("cold", "warm") if repeat % 2 == 0 else ("warm", "cold")
        for phase in phases:
            for index, case in enumerate(CASES):
                offset = (repeat + index + (phase == "warm")) % len(MODES)
                for mode in MODES[offset:] + MODES[:offset]:
                    model_before = await runtime.prepare(phase) if mode == "C" and live_candidate(case) else None
                    record(await run_one(case, mode, settings, phase, repeat, model_before))


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT, text=True, encoding="utf-8").strip()


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--ollama-url", default="http://127.0.0.1:11434/v1")
    cli.add_argument("--model", required=True, help="Exact locally installed Ollama tag")
    cli.add_argument("--repeats", type=int, default=5, help="Paired repetitions per case and residency phase")
    cli.add_argument("--output", type=Path, required=True, help="New directory for this experiment")
    cli.add_argument("--hardware", required=True, help="CPU/GPU, RAM/VRAM, Ollama deployment and runtime options")
    options = cli.parse_args()
    if options.repeats < 2:
        cli.error("--repeats must be at least 2")
    try:
        endpoint = local_endpoint(options.ollama_url)
        settings = Settings(_env_file=None, ollama_base_url=endpoint, ollama_model=options.model,
                            ollama_api_key=SecretStr(""))
        OllamaProvider(settings)
    except (ValueError, LLMError) as error:
        cli.error(str(error))
    with httpx.Client(base_url=endpoint.removesuffix("/v1"), timeout=180, trust_env=False) as client:
        runtime = OllamaRuntime(client, options.model)
        metadata = {
            "schema": 2, "git_sha": git("rev-parse", "HEAD"), "git_branch": git("branch", "--show-current"),
            "tracked_status": git("status", "--short", "--untracked-files=no"),
            "evaluation_sha256": {file.name: sha256(file.read_bytes()).hexdigest()
                                  for file in sorted(Path(__file__).parent.glob("e1_*.py"))},
            "validation_graph_sha256": sha256(Path(graph.__file__).read_bytes()).hexdigest(),
            "python": platform.python_version(), "langgraph": version("langgraph"), "platform": platform.platform(),
            "hardware": options.hardware, "ollama_url": endpoint, "ollama": runtime.metadata,
            "modes": {"A": "ValidationService.start", "B": "PublishedValidationGraph/deterministic",
                      "C": "PublishedValidationGraph/ollama", "D": "SequentialValidation/deterministic"},
            "configuration": {
                "repeats_per_phase": options.repeats, "phases": ["cold", "warm"],
                "agent_budget": BUDGET, "max_model_calls": agent._MAX_MODEL_CALLS,
                "model_budget_seconds": agent._MODEL_SECONDS, "model_response_max_chars": agent._MODEL_RESPONSE_CHARS,
                "temperature": 0, "max_tokens": agent._MODEL_TOKENS, "max_retries": 0,
                "format": "json_schema", "provider_timeout_seconds": settings.llm_timeout_seconds,
                "provider_total_timeout_seconds": settings.llm_total_timeout_seconds,
                "validation_run_timeout_seconds": graph._RUN_TIMEOUT_SECONDS,
                "validation_operation_timeout_seconds": OPERATION_TIMEOUT,
                "validation_step_limit": graph._step_limit(graph._MAX_STEPS, "deterministic", BUDGET),
                "fixture_settings": settings.model_dump(mode="json", include={
                    "max_upload_bytes", "max_zip_entries", "max_uncompressed_bytes", "max_zip_ratio",
                    "reference_rrf_k", "reference_rrf_bm25_weight", "reference_rrf_dense_weight",
                }),
                "admission": "simulated SQL; real snapshot validation", "storage": "in-memory deterministic DOCX",
                "retrieval": "real search entry point; simulated empty index or Qdrant connection failure",
                "scripted_planner_faults": sorted(SCRIPTED),
            },
            "corpus": [asdict(case) for case in CASES],
        }
        options.output.mkdir(parents=True, exist_ok=False)
        (options.output / "metadata.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8")
        rows = []
        with (options.output / "runs.jsonl").open("w", encoding="utf-8") as journal:
            def record(row):
                rows.append(row)
                journal.write(json.dumps(row, ensure_ascii=False) + "\n")
                journal.flush()

            asyncio.run(measure(settings, runtime, options.repeats, record))
        write_results(options.output, rows, paired(rows))
    print(f"{len(rows)} runs saved to {options.output}")


if __name__ == "__main__":
    main()
