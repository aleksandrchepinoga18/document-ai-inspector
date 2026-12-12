"""Requirement-level scoring and paired deltas for the E1 benchmark."""

from collections import Counter

from evaluation.c2_rag_evaluation import percentile
from evaluation.metrics import quality


MODES = ("A", "B", "C", "D")
LABELS = ("mismatch", "unknown", "evidence")
LLM_SOURCES = ("live", "injected")


def score(gold, actual, *, expected_error=None, error=None):
    correct_rejection = expected_error is not None and error == expected_error and actual is None
    predicted = {} if actual is None else actual
    expected_ids, actual_ids = set(gold), set(predicted)
    grades = {}
    for label in LABELS:
        if label == "evidence":
            expected = {tuple(citation) for item in gold.values() for citation in item["citations"]}
            observed = {tuple(citation) for item in predicted.values() for citation in item["citations"]}
        else:
            expected = {key for key, item in gold.items() if item["status"] == label}
            observed = {key for key, item in predicted.items() if item["status"] == label}
        grades[label] = quality(len(expected & observed), len(observed - expected), len(expected - observed))
    false_matches = sorted(key for key, item in predicted.items()
                           if item["status"] == "match" and gold.get(key, {}).get("status") != "match")
    correct = sum(predicted.get(key, {}).get("status") == item["status"] for key, item in gold.items())
    return {
        **grades, "false_matches": false_matches, "missing_rules": sorted(expected_ids - actual_ids),
        "unexpected_rules": sorted(actual_ids - expected_ids), "expected_rules": len(gold),
        "correct_rules": correct, "unknown_predictions": sum(item["status"] == "unknown" for item in predicted.values()),
        "expected_input_outcome": correct_rejection if expected_error else actual is not None and error is None,
        "unexpected_report": expected_error is not None and actual is not None,
    }


def distribution(values):
    return {"n": len(values), "p50": percentile(values, 0.5) if values else None,
            "p95": percentile(values, 0.95) if values else None}


def transport_timeout(event):
    return (event["error"] or "").endswith("Timeout")


def transport_metrics(rows, source):
    by_run = [[event for event in row["llm_http"] if event["source"] == source] for row in rows]
    events = [event for requests in by_run for event in requests]
    return {
        "runs": sum(bool(requests) for requests in by_run),
        "requests": len(events),
        "timeout_runs": sum(any(map(transport_timeout, requests)) for requests in by_run),
        "timeout_requests": sum(map(transport_timeout, events)),
        "http_ms": distribution([event["ms"] for event in events]),
    }


def summarize(rows):
    count = len(rows)
    result = {
        label: quality(*(sum(row["score"][label][key] for row in rows) for key in ("tp", "fp", "fn")))
        for label in LABELS
    }
    expected_rules = sum(row["score"]["expected_rules"] for row in rows)
    result.update({
        "runs": count,
        "report_completion_rate": sum(row["results"] is not None for row in rows) / count,
        "expected_outcome_rate": sum(row["score"]["expected_input_outcome"] for row in rows) / count,
        "rule_accuracy": sum(row["score"]["correct_rules"] for row in rows) / expected_rules if expected_rules else None,
        "false_matches": sum(len(row["score"]["false_matches"]) for row in rows),
        "unknown_predictions": sum(row["score"]["unknown_predictions"] for row in rows),
        "unexpected_reports": sum(row["score"]["unexpected_report"] for row in rows),
        "errors": Counter(code for row in rows for code in row["errors"]),
        "warnings": Counter(code for row in rows for code in row["warnings"]),
        "timeouts": sum(row["timed_out"] for row in rows),
        "agent_status": Counter(row["agent_status"] for row in rows),
        "agent_reasons": Counter(row["agent_reason"] for row in rows if row["agent_reason"]),
        "llm_attempts": sum(row["llm_attempts"] for row in rows),
        "llm_transport": {source: transport_metrics(rows, source) for source in LLM_SOURCES},
        "tool_calls": sum(len(row["tools"]) for row in rows),
        "latency_ms": distribution([row["latency_ms"] for row in rows]),
        "process_cpu_ms": distribution([row["process_cpu_ms"] for row in rows]),
        "stages_ms": {
            stage: distribution([row["stages_ms"][stage] for row in rows if stage in row["stages_ms"]])
            for stage in sorted({stage for row in rows for stage in row["stages_ms"]})
        },
    })
    requests = [event for row in rows for event in row["llm_http"] if event["source"] == "live"]
    for key in ("prompt_tokens", "completion_tokens"):
        known = [event[key] for event in requests if event[key] is not None]
        result[key] = {"observed_total": sum(known) if known else None,
                       "requests_with_usage": len(known), "live_requests": len(requests)}
    return result


def paired(rows):
    groups = {}
    for row in rows:
        key = (row["case"], row["phase"], row["repeat"])
        group = groups.setdefault(key, {})
        if row["mode"] not in MODES or row["mode"] in group:
            raise ValueError(f"Invalid or duplicate mode for pair {key}")
        group[row["mode"]] = row
    pairs = []
    for (case, phase, repeat), group in groups.items():
        if (set(group) != set(MODES) or len({row["input_sha256"] for row in group.values()}) != 1
                or any(row["gold"] != group["A"]["gold"] for row in group.values())):
            raise ValueError(f"Incomplete or inconsistent pair {(case, phase, repeat)}")
        for base_mode, mode in (("A", "B"), ("B", "C"), ("A", "C"), ("A", "D"), ("D", "B")):
            base, row = group[base_mode], group[mode]
            old_calls, new_calls = (Counter(event["source"] for event in item["llm_http"]) for item in (base, row))
            old, new = base["results"] or {}, row["results"] or {}
            resolved = [key for key, item in old.items()
                        if item["status"] == "unknown" and new.get(key, {}).get("status") in {"match", "mismatch"}]
            # A change counts as recovery only when it agrees with independent ground truth.
            correct_resolutions = [key for key in resolved
                                   if new[key]["status"] == row["gold"].get(key, {}).get("status")]
            pairs.append({
                "case": case, "phase": phase, "repeat": repeat, "contrast": f"{mode}-{base_mode}",
                "latency_delta_ms": row["latency_ms"] - base["latency_ms"],
                "process_cpu_delta_ms": row["process_cpu_ms"] - base["process_cpu_ms"],
                "llm_attempts_delta": row["llm_attempts"] - base["llm_attempts"],
                "live_llm_requests_delta": new_calls["live"] - old_calls["live"],
                "injected_llm_requests_delta": new_calls["injected"] - old_calls["injected"],
                "tool_calls_delta": len(row["tools"]) - len(base["tools"]),
                "correct_rules_delta": row["score"]["correct_rules"] - base["score"]["correct_rules"],
                "evidence_tp_delta": row["score"]["evidence"]["tp"] - base["score"]["evidence"]["tp"],
                "evidence_fp_delta": row["score"]["evidence"]["fp"] - base["score"]["evidence"]["fp"],
                "unknown_delta": row["score"]["unknown_predictions"] - base["score"]["unknown_predictions"],
                "false_matches_delta": len(row["score"]["false_matches"]) - len(base["score"]["false_matches"]),
                "correct_resolutions": correct_resolutions, "incorrect_resolutions": sorted(set(resolved) - set(correct_resolutions)),
            })
    return pairs
