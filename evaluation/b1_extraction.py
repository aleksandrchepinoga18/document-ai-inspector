"""Score the same synthetic extraction cases with mock or configured providers."""

import argparse
import json
from collections import Counter

import httpx

from backend.core.config import Settings, get_settings
from backend.extraction.grounding import UNITS
from backend.extraction.schemas import Candidate, NormalizationDiagnostic, PromptVersion
from backend.extraction.service import EXTRACTOR_VERSION, PROMPTS, PROMPT_VERSION, run_extraction, source_ref
from backend.extraction.sources import load_sources
from evaluation.b1_corpus import Case, corpus
from evaluation.metrics import quality


def mock_transport(case: Case, *, source_refs: dict[str, str] | None = None) -> httpx.MockTransport:
    def handler(request):
        if case.mock == "provider_error":
            return httpx.Response(503, json={"error": {"message": "synthetic failure"}})
        sources = json.loads(json.loads(request.content)["messages"][-1]["content"])
        refs = {}
        if source_refs is not None:
            refs = {source_refs[item["source_ref"]]: item["source_ref"] for item in sources
                    if item["source_ref"] in source_refs}
        ids = refs.keys() if source_refs is not None else {source["source_id"] for source in sources}
        fields = [spec.model_dump() for spec in case.gold if spec.source_id in ids]
        if case.mock == "invented_evidence":
            field = fields[0]
            fake = dict(field, quote="Напряжение: 990 V", raw_value="990 V",
                        normalized_value={"kind": "number", "value": "990"})
            wrong = dict(field, normalized_value={"kind": "number", "value": "990"})
            fields = [field, fake, wrong]
        if source_refs is not None:
            for field in fields:
                field["source_ref"] = refs[field.pop("source_id")]
                del field["quote"]
        content = json.dumps({"fields": fields}, ensure_ascii=False)
        if case.mock == "invalid_json":
            content = '{"fields": ['
        elif case.mock == "invalid_schema":
            content = '{"fields": [], "status": "verified"}'
        return httpx.Response(200, json={
            "id": "b1-mock", "object": "chat.completion", "created": 0, "model": "b1-mock",
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": content}}],
        })
    return httpx.MockTransport(handler)


def signature(field):
    return tuple(getattr(field, name) if name != "normalized_value" else field.normalized_value.model_dump_json()
                 for name in Candidate.model_fields)


def synthetic_normalization_details(case, result, diagnostic):
    """Include values only from the built-in benchmark and typed model scalars."""
    field = result.fields[diagnostic.field_index]
    target = next((gold for gold in case.gold
                   if (gold.source_id, gold.name, gold.raw_value) ==
                   (field.source_id, field.name, field.raw_value)), None)
    if target is None:
        return None
    expected = target.normalized_value.model_dump()
    proposed = field.normalized_value.model_dump()
    if proposed["kind"] == "text" and proposed != expected:
        proposed["value"] = "[redacted]"
    recognized_units = {unit for unit, _ in UNITS.values()}
    return {
        "raw_value": target.raw_value,
        "expected": {"normalized_value": expected, "unit": target.unit, "limit": target.limit},
        "proposed": {"normalized_value": proposed,
                     "unit": field.unit if field.unit is None or field.unit in recognized_units else "[redacted]",
                     "limit": field.limit},
    }


def score(case, result, *, synthetic_diagnostics=False):
    gold = Counter(map(signature, case.gold))
    verified = Counter(signature(field) for field in result.fields if field.status == "verified")
    tp = sum((gold & verified).values())
    numeric = 0
    correct = 0
    for field in result.fields:
        targets = [target for target in case.gold
                   if target.source_id == field.source_id and target.name == field.name
                   and target.normalized_value.kind != "text"]
        if targets or field.normalized_value.kind != "text":
            numeric += 1
            correct += any(field.normalized_value == target.normalized_value and field.unit == target.unit
                           for target in targets)
    issues = []
    for issue in result.issues:
        entry = issue.model_dump(exclude_none=True)
        if synthetic_diagnostics and isinstance(issue.diagnostic, NormalizationDiagnostic):
            details = synthetic_normalization_details(case, result, issue.diagnostic)
            if details is not None:
                entry["synthetic_values"] = details
        issues.append(entry)
    grounding_rejections = sum(issue.stage == "grounding" for issue in result.issues)
    return {
        "case": case.id, "status": result.status, "tp": tp, "fp": sum(verified.values()) - tp,
        "fn": sum(gold.values()) - tp, "numeric_candidates": numeric, "numeric_correct": correct,
        "candidates": len(result.fields), "quotes_confirmed": sum(f.quote_confirmed for f in result.fields),
        "rejected": grounding_rejections,
        "rejected_candidates": result.invalid_candidates + grounding_rejections,
        "verified_candidates": sum(verified.values()),
        "source_ref_rejected": result.valid_candidates - len(result.fields) if result.source_ref_mode else 0,
        "model_quotes_confirmed": sum(f.quote_confirmed and f.quote_origin == "model" for f in result.fields),
        "source_ref_verified_quotes": sum(f.quote_origin == "source_ref_verified" for f in result.fields),
        "ambiguous": sum(f.ambiguous for f in result.fields), "chunks": result.chunks,
        "replies": result.replies, "valid_json": result.valid_json, "valid_schema": result.valid_schema,
        "response_format": result.response_format,
        "schema_candidates": result.schema_candidates, "valid_candidates": result.valid_candidates,
        "invalid_candidates": result.invalid_candidates,
        "source_count": len(result.sources), "docling_aligned_sources": sum(bool(s.docling_ref) for s in result.sources),
        "duration_seconds": result.duration_seconds, "parser_notes": result.parser_notes,
        "issues": issues,
    }


def summarize(rows):
    totals = Counter()
    breakdown = {}
    for row in rows:
        totals.update({key: value for key, value in row.items() if isinstance(value, (int, float))})
        for issue in row["issues"]:
            breakdown.setdefault(issue["stage"], Counter())[issue["code"]] += 1

    def rate(positive, population):
        return totals[positive] / totals[population] if totals[population] else None

    return {
        **quality(totals["tp"], totals["fp"], totals["fn"]),
        "numeric_accuracy": rate("numeric_correct", "numeric_candidates"),
        "quote_confirmation_rate": rate("quotes_confirmed", "candidates"),
        "valid_json_rate": rate("valid_json", "replies"),
        "valid_schema_rate": rate("valid_schema", "replies"),
        "valid_candidate_rate": rate("valid_candidates", "schema_candidates"),
        "invalid_candidate_rate": rate("invalid_candidates", "schema_candidates"),
        "rejected_unsupported_values": totals["rejected"],
        "errors": breakdown,
        "totals": dict(totals),
    }


def evaluate(provider="mock", parser="ooxml", *, allow_cloud=False, synthetic_data=False,
             prompt_version: PromptVersion = PROMPT_VERSION, case_ids=None, synthetic_diagnostics=False,
             structured_output=False, source_ref_mode=False):
    if structured_output and provider != "ollama":
        raise ValueError("--structured-output requires --provider ollama")
    offline = provider == "mock"
    settings = (Settings(_env_file=None, ollama_base_url="http://localhost:11434/v1",
                         ollama_model="b1-mock") if offline else get_settings())
    rows = []
    model = None
    cases = [case for case in corpus() if offline or case.mock == "gold"]
    if case_ids:
        unknown = set(case_ids) - {case.id for case in cases}
        if unknown:
            raise ValueError(f"Unknown or unavailable case(s) for {provider}: {', '.join(sorted(unknown))}")
        cases = [case for case in cases if case.id in case_ids]
    for case in cases:
        refs = None
        if offline and source_ref_mode:
            sources = load_sources(case.data, settings, "ooxml")[0] if case.gold else []
            refs = {source_ref(source): source.id for source in sources if source.citable}
        result = run_extraction(case.data, settings, "ollama" if offline else provider, parser=parser,
                                allow_cloud=allow_cloud, synthetic_data=synthetic_data,
                                transport=mock_transport(case, source_refs=refs) if offline else None,
                                prompt_version=prompt_version, structured_output=structured_output,
                                source_ref_mode=source_ref_mode)
        model = result.model or model
        rows.append(score(case, result, synthetic_diagnostics=synthetic_diagnostics))
    return {"provider": provider, "model": model, "parser": parser, "prompt_version": prompt_version,
            "extractor_version": EXTRACTOR_VERSION, "response_format": rows[0]["response_format"],
            "source_ref_mode": source_ref_mode,
            "metrics": summarize(rows), "cases": rows}


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--provider", choices=("mock", "ollama", "vllm", "yandex"), default="mock")
    cli.add_argument("--parser", choices=("docling", "ooxml"), default="ooxml")
    cli.add_argument("--allow-cloud", action="store_true")
    cli.add_argument("--synthetic-data", action="store_true")
    cli.add_argument("--prompt-version", choices=tuple(PROMPTS), default=PROMPT_VERSION)
    cli.add_argument("--structured-output", action="store_true", help="Request JSON Schema from local Ollama.")
    cli.add_argument("--source-ref-mode", action="store_true", help="Verify and recover quotes from selected sources.")
    cli.add_argument("--case", dest="case_ids", action="append", help="Run only this corpus case (repeatable).")
    cli.add_argument("--synthetic-diagnostics", action="store_true",
                     help="Add bounded value comparisons for the built-in synthetic corpus only.")
    args = cli.parse_args()
    try:
        report = evaluate(**vars(args))
    except ValueError as exc:
        cli.error(str(exc))
    print(json.dumps(report, ensure_ascii=True, indent=2))


if __name__ == "__main__":
    main()
