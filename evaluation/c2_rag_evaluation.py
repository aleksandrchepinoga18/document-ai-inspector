"""Reproduce the measures for the C2.3.3 hybrid-retrieval experiment."""

import argparse
import json
import math
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from statistics import mean
from time import perf_counter
from uuid import NAMESPACE_URL, uuid5
from zipfile import ZIP_STORED, ZipFile, ZipInfo

from docx import Document


DATASET = Path(__file__).with_name("datasets") / "c2-reference-rag-v1.json"
MODES = ("bm25_only", "dense_only", "hybrid_rrf")
TOP_K = 10
REPEATS = 3


def fixture_id(kind, key):
    return uuid5(NAMESPACE_URL, f"document-ai-inspector/c2-reference-rag-v1/{kind}/{key}")


def dataset():
    raw = DATASET.read_bytes()
    return json.loads(raw), sha256(raw).hexdigest()


def make_docx(text):
    document = Document()
    document.add_paragraph(text)
    original, stable = BytesIO(), BytesIO()
    document.save(original)
    with ZipFile(original) as source, ZipFile(stable, "w", compression=ZIP_STORED) as target:
        for name in sorted(source.namelist()):
            target.writestr(ZipInfo(name), source.read(name))
    return stable.getvalue()


def measure(client, request, queries, sources, *, modes=MODES, repeats=REPEATS, warmup=True):
    """Interleave modes and persist every measured REST response's rank identifiers."""
    if warmup:
        for mode in modes:
            response = client.post("/reference-search", json={
                **request, "query": queries[0]["text"], "mode": mode, "top_k": TOP_K,
            })
            response.raise_for_status()
    observations = []
    for repeat in range(repeats):
        for offset, query in enumerate(queries):
            start = (repeat + offset) % len(modes)
            for mode in modes[start:] + modes[:start]:
                started = perf_counter()
                response = client.post("/reference-search", json={
                    **request, "query": query["text"], "mode": mode, "top_k": TOP_K,
                })
                duration = (perf_counter() - started) * 1000
                response.raise_for_status()
                payload = response.json()
                if payload["mode"] != mode:
                    raise ValueError(f"{query['id']}: response changed the requested mode.")
                hits = []
                for rank, hit in enumerate(payload["hits"], start=1):
                    chunk = hit["chunk"]
                    pair = (chunk["version_id"], chunk["chunk_id"])
                    reference = sources[pair]
                    if reference["state"] != "eligible" or chunk["text"] != reference["text"]:
                        raise ValueError(f"{query['id']}: unauthorized or altered source at rank {rank}.")
                    hits.append({
                        "rank": rank, "key": reference["key"], "version_id": pair[0], "chunk_id": pair[1],
                        "score": hit["score"],
                    })
                if len({hit["chunk_id"] for hit in hits}) != len(hits):
                    raise ValueError(f"{query['id']}: duplicate chunks in the same ranking.")
                observations.append({
                    "query_id": query["id"], "mode": mode, "repeat": repeat + 1,
                    "latency_ms": duration, "status": response.status_code,
                    "collection": payload["collection"], "hits": hits,
                })
    return observations


def percentile(numbers, probability):
    values = sorted(numbers)
    position = probability * (len(values) - 1)
    low, high = math.floor(position), math.ceil(position)
    return values[low] + (values[high] - values[low]) * (position - low)


def ranking_metrics(grades, keys):
    def dcg(scores):
        return sum((2 ** grade - 1) / math.log2(rank + 2) for rank, grade in enumerate(scores))

    ideal = sorted(grades.values(), reverse=True)
    scores = [grades.get(key, 0) for key in keys]
    return {
        **{f"recall_{k}": sum(score > 0 for score in scores[:k]) / len(grades) for k in (1, 5, 10)},
        "precision_5": sum(score > 0 for score in scores[:5]) / 5,
        "mrr": next((1 / rank for rank, score in enumerate(scores, 1) if score), 0.0),
        **{f"ndcg_{k}": dcg(scores[:k]) / dcg(ideal[:k]) for k in (5, 10)},
        "false_matches_10": sum(score == 0 for score in scores[:10]),
    }


def summarize(run):
    queries = {query["id"]: query for query in run["queries"]}
    sources = {source["key"]: source for source in run["sources"]}
    groups = {
        "all": lambda query: True,
        "ru": lambda query: query["lang"] == "ru",
        "en": lambda query: query["lang"] == "en",
        **{kind: lambda query, kind=kind: query["kind"] == kind for kind in ("exact", "semantic", "numeric", "mixed")},
    }
    summary = {}
    per_query = {}
    for group, include in groups.items():
        ids = {qid for qid, query in queries.items() if query["grades"] and include(query)}
        summary[group] = {}
        for mode in MODES:
            rows = [row for row in run["observations"] if row["mode"] == mode and row["query_id"] in ids]
            first = [row for row in rows if row["repeat"] == 1]
            if len(first) != len(ids) or len(rows) != len(ids) * REPEATS:
                raise ValueError(f"Incomplete observations for {group}/{mode}.")
            metrics = [ranking_metrics(queries[row["query_id"]]["grades"], [hit["key"] for hit in row["hits"]])
                       for row in first]
            if group == "all":
                per_query[mode] = {row["query_id"]: values for row, values in zip(first, metrics, strict=True)}
            latency = [row["latency_ms"] for row in rows]
            identifiers = [row for row in first if "identifier" in queries[row["query_id"]]]
            identifier_hits = 0
            for row in identifiers:
                if not row["hits"]:
                    continue
                key = row["hits"][0]["key"]
                query = queries[row["query_id"]]
                identifier_hits += (
                    query["grades"].get(key, 0) == 3 and query["identifier"].casefold() in sources[key]["text"].casefold()
                )
            summary[group][mode] = {
                "queries": len(ids), **{name: mean(item[name] for item in metrics)
                                         for name in metrics[0] if name != "false_matches_10"},
                "false_matches_10": sum(item["false_matches_10"] for item in metrics),
                "exact_hits": identifier_hits, "exact_queries": len(identifiers),
                "mean_ms": mean(latency), "p50_ms": percentile(latency, .50), "p95_ms": percentile(latency, .95),
                "samples": len(latency),
            }
    return {"groups": summary, "per_query": per_query}


def plot(summary, destination):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    labels = ("BM25", "Dense", "Hybrid RRF")
    colors = ("#245e85", "#ad5b29", "#147d64")
    groups = summary["groups"]["all"]
    fig, (quality, latency) = plt.subplots(1, 2, figsize=(10, 4), layout="constrained")
    for index, (mode, label, color) in enumerate(zip(MODES, labels, colors, strict=True)):
        stats = groups[mode]
        offset = (index - 1) * .24
        quality.bar([base + offset for base in range(3)],
                    [stats[name] for name in ("recall_5", "mrr", "ndcg_5")], .24, label=label, color=color)
        latency.bar([base + offset for base in range(2)],
                    [stats["p50_ms"], stats["p95_ms"]], .24, color=color)
    quality.set(title="Релевантность · 24 запроса", ylim=(0, 1.05))
    quality.set_xticks(range(3), ["Recall@5", "MRR", "nDCG@5"])
    latency.set(title="Задержка REST · 72 запроса на режим", ylabel="мс")
    latency.set_xticks(range(2), ["p50", "p95"])
    for axis in (quality, latency):
        axis.set_axisbelow(True)
        axis.grid(axis="y", alpha=.2)
        axis.spines[["top", "right"]].set_visible(False)
    quality.legend(loc="lower center", ncols=3, bbox_to_anchor=(.5, -.28), frameon=False)
    fig.savefig(destination, dpi=160)
    plt.close(fig)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("observations", type=Path)
    parser.add_argument("--chart", type=Path)
    args = parser.parse_args()
    run = json.loads(args.observations.read_text(encoding="utf-8"))
    summary = summarize(run)
    if args.chart is not None:
        plot(summary, args.chart)
    print(json.dumps(summary, ensure_ascii=True, indent=2))


if __name__ == "__main__":
    main()
