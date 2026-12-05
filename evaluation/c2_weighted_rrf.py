"""Replay Weighted RRF on complete, admitted branches from the C2.3.3 corpus."""

import argparse
import json
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from operator import itemgetter
from statistics import mean
from uuid import UUID

from backend.retrieval.search import _fuse
from evaluation.c2_rag_evaluation import ranking_metrics


WEIGHT_PAIRS = tuple((Decimal(bm25), Decimal("1") - Decimal(bm25)) for bm25 in (
    "0.3", "0.4", "0.5", "0.6", "0.7",
))


def _read(path):
    raw = path.read_bytes()
    return json.loads(raw), sha256(raw).hexdigest()


def _picks(hits, sources, limit):
    return [{"rank": rank, **hit, "key": sources[hit["chunk_id"]]["key"]}
            for rank, hit in enumerate(hits[:limit], 1)]


def _metrics(queries, rows, sources):
    pairs = [(query, rows[query["id"]]) for query in queries if query["grades"]]
    values = [ranking_metrics(query["grades"], [hit["key"] for hit in hits]) for query, hits in pairs]
    exact = [(query, hits) for query, hits in pairs if "identifier" in query]
    exact_hits = sum(bool(hits) and query["grades"].get(hits[0]["key"]) == 3
                     and query["identifier"].casefold() in sources[hits[0]["chunk_id"]]["text"].casefold()
                     for query, hits in exact)
    return {
        "queries": len(pairs),
        **{label: mean(row[label] for row in values) for label in (
            "recall_5", "recall_10", "mrr", "ndcg_5", "ndcg_10",
        )},
        "exact_hits": exact_hits,
        "exact_queries": len(exact),
        "per_query": {query["id"]: metrics for (query, _), metrics in zip(pairs, values, strict=True)},
    }


def replay(capture, baseline):
    if (capture["rrf_k"] != 60 or capture["weights"] != ["0.5", "0.5"]
            or any(capture[key] != baseline[key] for key in ("dataset_sha256", "queries", "top_k"))
            or capture["manifest"] != baseline["manifest"]):
        raise ValueError("The capture does not match the fixed baseline.")
    queries, limit = capture["queries"], capture["top_k"]
    sources = {source["chunk_id"]: source for source in capture["sources"] if source["state"] == "eligible"}
    original = {(row["mode"], row["query_id"]): row["hits"]
                for row in baseline["observations"] if row["repeat"] == 1}
    captured = {row["query_id"]: row for row in capture["observations"]}
    if len(capture["observations"]) != len(queries) or set(captured) != {query["id"] for query in queries}:
        raise ValueError("The capture does not contain one observation per query.")
    names = {f"{bm25}/{dense}": (bm25, dense) for bm25, dense in WEIGHT_PAIRS}
    results = {name: {} for name in ("bm25_only", "dense_only", *names)}

    for query in queries:
        query_id = query["id"]
        row = captured[query_id]
        if row["status"] != 200:
            raise ValueError(f"{query_id}: baseline REST request failed.")
        for branch, mode in (("bm25", "bm25_only"), ("dense", "dense_only")):
            hits = row["branches"][branch]
            ranked_ids = [hit["chunk_id"] for hit in hits]
            if (len(ranked_ids) != len(set(ranked_ids))
                    or any(sources[hit["chunk_id"]]["version_id"] != hit["version_id"] for hit in hits)):
                raise ValueError(f"{query_id}: forbidden or mismatched source in {branch}.")
            if branch == "dense" and set(ranked_ids) != set(sources):
                raise ValueError(f"{query_id}: incomplete dense branch for this corpus.")
            results[mode][query_id] = _picks(hits, sources, limit)
            # Qdrant scores can differ slightly between builds. RRF consumes rank alone.
            if ranked_ids[:limit] != list(map(itemgetter("chunk_id"), original[mode, query_id])):
                raise ValueError(f"{query_id}: {branch} differs from C2.3.3.")

        branches = tuple([(UUID(hit["chunk_id"]), hit["version_id"], hit["score"]) for hit in row["branches"][branch]]
                         for branch in ("bm25", "dense"))
        for name, weights in names.items():
            hits = [{"chunk_id": str(pid), "version_id": version_id, "score": score}
                    for pid, version_id, score in _fuse(branches, 60, weights)]
            results[name][query_id] = _picks(hits, sources, limit)
        if not (results["0.5/0.5"][query_id] == row["hits"] == original["hybrid_rrf", query_id]):
            raise ValueError(f"{query_id}: replay does not reproduce the original and new equal-weight REST ranks.")

    groups = {"all": queries, "ru": [query for query in queries if query["lang"] == "ru"]}
    summary = {name: {group: _metrics(group_queries, rows, sources) for group, group_queries in groups.items()}
               for name, rows in results.items()}
    return {"results": results, "summary": summary}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("branches", type=Path)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    capture, capture_hash = _read(args.branches)
    baseline, baseline_hash = _read(args.baseline)
    result = replay(capture, baseline)
    result["provenance"] = {"capture_sha256": capture_hash, "baseline_sha256": baseline_hash,
                            "dataset_sha256": capture["dataset_sha256"], "manifest": capture["manifest"]["fingerprint"],
                            "embedding_version": capture["manifest"]["embedding_version"], "rrf_k": capture["rrf_k"],
                            "top_k": capture["top_k"]}
    args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
