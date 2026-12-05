import math

import pytest

from evaluation.c2_rag_evaluation import dataset, fixture_id, make_docx, percentile, ranking_metrics


def test_graded_metrics_preserve_denominators_for_short_rankings():
    result = ranking_metrics({"first": 3, "second": 1}, ["false", "second"])
    assert result["recall_1"] == 0
    assert result["recall_5"] == result["recall_10"] == .5
    assert result["precision_5"] == .2
    assert result["mrr"] == .5
    assert result["ndcg_5"] == result["ndcg_10"] == pytest.approx((1 / math.log2(3)) / (7 + 1 / math.log2(3)))
    assert result["false_matches_10"] == 1


def test_empty_rankings_have_zero_quality_and_no_false_matches():
    assert set(ranking_metrics({"only": 3}, []).values()) == {0}
    assert percentile([30, 10, 20], .50) == 20
    assert percentile([30, 10, 20], .95) == pytest.approx(29)


def test_corpus_and_docx_bytes_are_reproducible():
    corpus, _ = dataset()
    keys = [document["key"] for document in corpus["documents"]]
    assert len(set(keys)) == len(keys)
    assert len({fixture_id("version", key) for key in keys}) == len(keys)
    clause = corpus["documents"][0]["text"]
    assert make_docx(clause) == make_docx(clause)
    positives = {document["key"] for document in corpus["documents"] if document.get("state", "eligible") == "eligible"}
    assert all(positives >= query["grades"].keys() for query in corpus["queries"])
