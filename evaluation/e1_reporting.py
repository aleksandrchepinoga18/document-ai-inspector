"""Export benchmark rows, aggregates, and a compact human-readable report."""

import csv
import json
from collections import defaultdict
from operator import itemgetter

from evaluation.e1_metrics import MODES, distribution, summarize


def cohort(row):
    if row["fault"] is None:
        return "ordinary"
    if row["fault"] == "transient_extraction":
        return "transient_extraction"
    return "injected_faults"


def aggregate(rows, pairs):
    groups, contrasts = defaultdict(list), defaultdict(list)
    for row in rows:
        groups[("all", "*", row["mode"])].append(row)
        groups[(cohort(row), row["phase"], row["mode"])].append(row)
        groups[(row["case"], row["phase"], row["mode"])].append(row)
    for pair in pairs:
        contrasts[(pair["case"], pair["phase"], pair["contrast"])].append(pair)
    return {
        "runs": [{"group": key, "phase": phase, "mode": mode, **summarize(group)}
                 for (key, phase, mode), group in sorted(groups.items())],
        "paired": [{
            "case": case, "phase": phase, "contrast": contrast,
            "latency_delta_ms": distribution(list(map(itemgetter("latency_delta_ms"), group))),
            "process_cpu_delta_ms": distribution(list(map(itemgetter("process_cpu_delta_ms"), group))),
            **{name: sum(row[name] for row in group) for name in (
                "llm_attempts_delta", "live_llm_requests_delta", "injected_llm_requests_delta",
                "tool_calls_delta", "correct_rules_delta", "evidence_tp_delta",
                "evidence_fp_delta", "unknown_delta", "false_matches_delta",
            )},
            "correct_resolutions": sum(len(row["correct_resolutions"]) for row in group),
            "incorrect_resolutions": sum(len(row["incorrect_resolutions"]) for row in group),
        } for (case, phase, contrast), group in sorted(contrasts.items())],
    }


def write_csv(path, rows):
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        for row in rows:
            writer.writerow({key: json.dumps(value, ensure_ascii=False) if isinstance(value, (list, dict)) else value
                             for key, value in row.items()})


def chart(path, aggregates):
    # Common scale for all modes within each panel. Ordinary inputs only.
    panels = [
        ("Cold block: p95 latency (ms)", "cold", lambda row: row["latency_ms"]["p95"], None),
        ("Warm block: p95 latency (ms)", "warm", lambda row: row["latency_ms"]["p95"], None),
        ("Cold block: mismatch F1", "cold", lambda row: row["mismatch"]["f1"], 1),
        ("Warm block: mismatch F1", "warm", lambda row: row["mismatch"]["f1"], 1),
    ]
    svg = ['<svg xmlns="http://www.w3.org/2000/svg" width="650" height="595" viewBox="0 0 650 595" '
           'role="img" aria-label="Ordinary cases: latency and mismatch F1">'
           '<rect width="100%" height="100%" fill="white"/>'
           '<g fill="#17283c" font-family="sans-serif" font-size="15">']
    for index, (title, phase, metric, limit) in enumerate(panels):
        y = 26 + index * 145
        values = {row["mode"]: metric(row) for row in aggregates if row["group"] == "ordinary" and row["phase"] == phase}
        scale = limit or max(values.values(), default=0) or 1
        svg.append(f'<text x="20" y="{y}" font-weight="bold">{title}</text>')
        for position, (mode, color) in enumerate(zip(MODES, ("#405e83", "#02716b", "#8d4a20", "#643f85"), strict=True)):
            if mode not in values:
                continue
            value = values[mode]
            row_y = y + 15 + position * 26
            bar = value / scale * 460
            svg.append(f'<text x="20" y="{row_y + 15}">{mode}</text>'
                       f'<rect x="46" y="{row_y}" width="{bar:.2f}" height="19" fill="{color}"/>'
                       f'<text x="{54 + bar:.2f}" y="{row_y + 15}">{value:.3f}</text>')
    svg.append("</g></svg>")
    path.write_text("\n".join(svg), encoding="utf-8")


def write_results(destination, rows, pairs):
    summary = aggregate(rows, pairs)
    (destination / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    write_csv(destination / "runs.csv", rows)
    write_csv(destination / "pairs.csv", pairs)
    write_csv(destination / "summary.csv", summary["runs"])
    chart(destination / "comparison.svg", summary["runs"])
    lines = [
        "# E1 LangGraph evaluation",
        "",
        "This run uses real Ollama for ordinary and transient-extraction cases that reach the model. "
        "Live Ollama and injected responses have separate HTTP request, timeout and latency metrics.",
        "",
        "D−A estimates the effect of adding deterministic evidence recovery to Python validation. "
        "B−D compares orchestration with the same recovery policy and limits. "
        "The B−A quality gain in the original smoke test came from an additional deterministic check. "
        "Attributing a gain to LangGraph requires the B−D control. "
        "C−B compares the model planner with the local policy within LangGraph.",
        "",
        "![Ordinary scenarios by residency block](comparison.svg)",
        "",
        "| Group | Block | Mode | Runs | Mismatch P / R / F1 | FP / FN | Unknown recall | Evidence P / R | "
        "False matches | Latency p50 / p95 (ms) | Live HTTP requests / timeouts | "
        "Injected HTTP requests / timeouts | Tool calls |",
        "|---|---|---|---:|---|---|---:|---|---:|---|---|---|---:|",
    ]
    for row in summary["runs"]:
        mismatch, unknown, evidence = (row[key] for key in ("mismatch", "unknown", "evidence"))
        timing = row["latency_ms"]
        live, injected = (row["llm_transport"][source] for source in ("live", "injected"))
        lines.append(
            f"| {row['group']} | {row['phase']} | {row['mode']} | {row['runs']} | "
            f"{mismatch['precision']:.3f} / {mismatch['recall']:.3f} / {mismatch['f1']:.3f} | "
            f"{mismatch['fp']} / {mismatch['fn']} | {unknown['recall']:.3f} | "
            f"{evidence['precision']:.3f} / {evidence['recall']:.3f} | {row['false_matches']} | "
            f"{timing['p50']:.2f} / {timing['p95']:.2f} | {live['requests']} / {live['timeout_requests']} | "
            f"{injected['requests']} / {injected['timeout_requests']} | {row['tool_calls']} |"
        )
    lines.extend(["", "## Paired differences", "",
                  "| Case | Block | Contrast | Latency Δ p50 / p95 (ms) | Correct rules Δ | Evidence TP / FP Δ | "
                  "Unknown Δ | Correct / incorrect resolutions | False matches Δ |",
                  "|---|---|---|---|---:|---|---:|---|---:|"])
    for pair in summary["paired"]:
        delta = pair["latency_delta_ms"]
        lines.append(f"| {pair['case']} | {pair['phase']} | {pair['contrast']} | "
                     f"{delta['p50']:+.2f} / {delta['p95']:+.2f} | {pair['correct_rules_delta']:+d} | "
                     f"{pair['evidence_tp_delta']:+d} / {pair['evidence_fp_delta']:+d} | {pair['unknown_delta']:+d} | "
                     f"{pair['correct_resolutions']} / {pair['incorrect_resolutions']} | "
                     f"{pair['false_matches_delta']:+d} |")
    (destination / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
