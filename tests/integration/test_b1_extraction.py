import hashlib
import json
from types import SimpleNamespace

import httpx
import pytest
from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn

from backend.extraction.grounding import normalize
from backend.extraction.schemas import CandidateResponse, SourceRefResponse
from backend.extraction.service import PROMPTS, PROMPT_V1, run_extraction, source_ref
from backend.extraction.sources import load_sources
from evaluation.b1_corpus import corpus, paragraphs, serialize
from evaluation.b1_extraction import evaluate, mock_transport, score, summarize
from conftest import mock_chat_completion


def run_mock_payload(case, payload, settings, **kwargs):
    transport = httpx.MockTransport(lambda _: httpx.Response(
        200, json=mock_chat_completion(json.dumps(payload)),
    ))
    return run_extraction(case.data, settings, "ollama", parser="ooxml", transport=transport, **kwargs)


def run_mock_fields(case, fields, settings, **kwargs):
    return run_mock_payload(case, {"fields": fields}, settings, **kwargs)


@pytest.mark.parametrize("provider", ["ollama", "vllm", "yandex"])
def test_existing_adapters_ground_table_and_preserve_original(provider, llm_settings):
    case = next(case for case in corpus() if case.id == "table")
    before = hashlib.sha256(case.data).hexdigest()
    result = run_extraction(case.data, llm_settings, provider, parser="ooxml",
                            allow_cloud=True, synthetic_data=True, transport=mock_transport(case))
    assert result.status == "completed"
    assert not result.source_refs
    assert result.document_sha256 == before == hashlib.sha256(case.data).hexdigest()
    assert [field.status for field in result.fields] == ["verified"] * 3
    assert [source.order for source in result.sources] == list(range(len(result.sources)))
    index = {source.id: source for source in result.sources}
    for field in result.fields:
        assert field.quote_origin == "model"
        value = index[field.source_id]
        assert value.text[field.quote_start:field.quote_end] == field.quote
        label = index[field.label_source_id]
        assert (value.table_id, value.row, value.column) == (label.table_id, label.row, label.column + 1)
        assert label.text == field.name


def ref_fields(case, settings):
    sources, _ = load_sources(case.data, settings, "ooxml")
    refs = {source_ref(source): source.id for source in sources if source.citable}
    by_id = {source_id: ref for ref, source_id in refs.items()}
    fields = [dict(gold.model_dump(exclude={"source_id", "quote"}), source_ref=by_id[gold.source_id])
              for gold in case.gold]
    return refs, fields


@pytest.mark.parametrize(("case_id", "provider", "structured"), [
    ("prose", "ollama", False), ("table", "ollama", True),
    ("table", "vllm", False), ("table", "yandex", False),
])
def test_source_ref_contract_preserves_verified_docx_evidence(case_id, provider, structured, llm_settings):
    case = next(case for case in corpus() if case.id == case_id)
    refs, fields = ref_fields(case, llm_settings)
    before = hashlib.sha256(case.data).hexdigest()

    def handler(request):
        body = json.loads(request.content)
        items = json.loads(body["messages"][-1]["content"])
        assert [item["source_ref"] for item in items] == list(refs)
        assert all("source_id" not in item and "section_id" not in item for item in items)
        if structured:
            assert body["response_format"]["type"] == "json_schema"
            assert body["response_format"]["json_schema"]["schema"] == SourceRefResponse.model_json_schema()
        else:
            assert body["response_format"] == {"type": "json_object"}
        return httpx.Response(200, json=mock_chat_completion(json.dumps({"fields": fields})))

    result = run_extraction(case.data, llm_settings, provider, parser="ooxml",
                            structured_output=structured, source_ref_mode=True, allow_cloud=True,
                            synthetic_data=True, transport=httpx.MockTransport(handler))
    assert result.document_sha256 == before == hashlib.sha256(case.data).hexdigest()
    assert result.status == "completed" and result.valid_schema == 1
    assert result.source_refs == refs
    assert [field.status for field in result.fields] == ["verified"] * len(case.gold)
    assert [field.quote_origin for field in result.fields] == ["source_ref_verified"] * len(case.gold)
    assert [field.quote for field in result.fields] == [gold.quote for gold in case.gold]
    assert [field.source_id for field in result.fields] == [gold.source_id for gold in case.gold]
    sources = {source.id: source for source in result.sources}
    for field in result.fields:
        assert sources[field.source_id].text[field.quote_start:field.quote_end] == field.quote
        if case_id == "table":
            assert sources[field.label_source_id].text == field.name


def test_source_refs_from_a_different_chunk_are_rejected_even_with_an_exact_pair(llm_settings):
    case = next(case for case in corpus() if case.id == "prose")
    _, fields = ref_fields(case, llm_settings)
    target = fields[2]
    seen = set()

    def handler(request):
        items = json.loads(json.loads(request.content)["messages"][-1]["content"])
        current = {item["source_ref"] for item in items}
        assert current.isdisjoint(seen)
        reply = [target] if not seen or target["source_ref"] in current else []
        seen.update(current)
        return httpx.Response(200, json=mock_chat_completion(json.dumps({"fields": reply})))

    settings = llm_settings.model_copy(update={"llm_max_fragments": 2})
    result = run_extraction(case.data, settings, "ollama", parser="ooxml", source_ref_mode=True,
                            transport=httpx.MockTransport(handler))
    assert seen == result.source_refs.keys()
    assert result.status == "partial"
    assert [(issue.code, issue.chunk, issue.candidate_index) for issue in result.issues] == [
        ("unknown_or_out_of_chunk_source_ref", 0, 0),
    ]
    assert [field.status for field in result.fields] == ["verified"]


def test_source_ref_mixed_reply_keeps_candidates_and_reports_every_failed_stage(llm_settings):
    case = next(case for case in corpus() if case.id == "table")
    _, (voltage, frequency, mode) = ref_fields(case, llm_settings)
    sources, _ = load_sources(case.data, llm_settings, "ooxml")
    missing = next(source for source in sources if source.citable and source.text == "не указана")
    payload = [
        voltage,
        dict(voltage, source_ref="s999999"),
        dict(voltage, raw_value="от 220 В"),
        dict(frequency, name="Мощность"),
        dict(mode, quote="model quote must not be added"),
        dict(frequency, unit="W"),
        dict(frequency, normalized_value={"kind": "number", "value": "51"}),
        dict(mode, source_ref=source_ref(missing), name="Мощность", raw_value=missing.text),
        mode,
    ]
    result = run_mock_fields(case, payload, llm_settings, source_ref_mode=True)
    assert result.status == "partial" and result.valid_schema == 0
    assert [(issue.candidate_index, issue.code) for issue in result.issues] == [
        (4, "invalid_response_schema"),
        (1, "unknown_or_out_of_chunk_source_ref"),
        (2, "name_or_raw_mismatch"),
        (3, "name_or_raw_mismatch"),
        (5, "normalization_mismatch"),
        (6, "normalization_mismatch"),
        (7, "unsupported_or_missing_value"),
    ]
    assert [result.issues[i].diagnostic.mismatches for i in (4, 5)] == [["unit"], ["value"]]
    assert result.issues[0].diagnostic.violations[0].code == "extra_forbidden"
    assert all(field.quote_origin == "source_ref_verified" for field in result.fields)
    assert result.fields[1].unit == "W" and result.fields[2].normalized_value.value == "51"
    row = score(case, result)
    assert (row["tp"], row["fp"], row["fn"]) == (2, 0, 1)
    assert (row["schema_candidates"], row["valid_candidates"], row["invalid_candidates"]) == (9, 8, 1)
    assert (row["rejected_candidates"], row["source_ref_rejected"], row["verified_candidates"]) == (7, 3, 2)
    assert (row["model_quotes_confirmed"], row["source_ref_verified_quotes"]) == (0, 5)


@pytest.mark.parametrize("version", ["b1-technical-v1", "b1-technical-v2", "b1-technical-v3"])
def test_benchmark_source_ref_runs_on_the_same_gold_corpus(version):
    report = evaluate(case_ids=["prose", "table"], prompt_version=version, source_ref_mode=True)
    assert report["prompt_version"] == version
    assert report["source_ref_mode"]
    assert (report["metrics"]["tp"], report["metrics"]["fp"], report["metrics"]["fn"]) == (9, 0, 0)
    assert report["metrics"]["totals"]["source_ref_verified_quotes"] == 9


def test_yandex_requires_consent_before_sending(llm_settings):
    case = corpus()[0]

    def forbidden(_request):
        pytest.fail("Cloud request without opt-in")

    result = run_extraction(case.data, llm_settings, "yandex", parser="ooxml",
                            allow_cloud=True, transport=httpx.MockTransport(forbidden))
    assert [(issue.stage, issue.code) for issue in result.issues] == [("llm", "cloud_consent_required")]


def test_chunk_scope_keeps_valid_batch_with_schema_failure_and_foreign_citation(llm_settings):
    settings = llm_settings.model_copy(update={"llm_max_fragments": 2})
    case = corpus()[0]
    later = case.gold[-1]
    calls = []

    def mock(request):
        sources = json.loads(json.loads(request.content)["messages"][-1]["content"])
        calls.append(sources)
        if len(calls) == 1:
            content = '{"fields": [], "fields": []}'
        elif len(calls) == 2:
            content = json.dumps({"fields": [later.model_dump()]})
        else:
            return mock_transport(case).handle_request(request)
        return httpx.Response(200, json={
            "id": "test", "object": "chat.completion", "created": 0, "model": "test",
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": content}}],
        })

    result = run_extraction(case.data, settings, "ollama", parser="ooxml", transport=httpx.MockTransport(mock))
    assert result.status == "partial"
    assert result.chunks == result.replies == result.valid_json == len(calls) == 4
    assert result.valid_schema == 3
    assert [(i.stage, i.code) for i in result.issues] == [
        ("schema", "duplicate_json_keys"), ("grounding", "unknown_or_uncitable_source"),
    ]
    assert any(field.name == later.name and field.status == "verified" for field in result.fields)


def test_incomplete_table_association_cannot_be_forged(llm_settings):
    from backend.extraction.grounding import ground

    case = next(case for case in corpus() if case.id == "table")
    sources, _ = load_sources(case.data, llm_settings, "ooxml")
    field = case.gold[0].model_copy(update={"name": "Ток"})
    assert ground(field, {s.id: s for s in sources}).rejection == "name_or_raw_mismatch"


def test_mock_benchmark_stage_breakdown_and_metrics():
    report = evaluate()
    metrics = report["metrics"]
    assert (metrics["tp"], metrics["fp"], metrics["fn"]) == (14, 0, 3)
    assert metrics["numeric_accuracy"] == 11 / 13
    assert metrics["quote_confirmation_rate"] == 15 / 16
    assert metrics["valid_json_rate"] == 7 / 8
    assert metrics["rejected_unsupported_values"] == 2
    assert metrics["errors"] == {
        "parsing": {"invalid_docx": 1}, "schema": {"invalid_json": 1, "invalid_response_schema": 1},
        "grounding": {"quote_not_found": 1, "normalization_mismatch": 1}, "llm": {"llm_unavailable": 1},
    }
    rows = {row["case"]: row for row in report["cases"]}
    assert rows["conflict"]["ambiguous"] == 2
    assert rows["absent"]["candidates"] == 0


def test_schema_diagnostic_has_paths_types_and_limit_without_payload(llm_settings):
    case = next(case for case in corpus() if case.id == "prose")
    field = case.gold[0].model_dump()
    field["normalized_value"]["value"] = 220
    field["quote"] = "PRIVATE_DOCUMENT_TEXT"
    del field["unit"]
    field.update({f"PRIVATE_KEY_{index}": "PRIVATE_MODEL_VALUE" for index in range(20)})

    result = run_mock_fields(case, [field], llm_settings)
    row = score(case, result, synthetic_diagnostics=True)
    diagnostic = row["issues"][0]["diagnostic"]
    assert result.valid_json == 1 and result.valid_schema == 0 and result.fields == []
    assert result.status == "failed"
    assert (result.schema_candidates, result.valid_candidates, result.invalid_candidates) == (1, 0, 1)
    assert row["issues"][0]["code"] == "invalid_response_schema"
    assert diagnostic["error_count"] == 22
    assert len(diagnostic["violations"]) == 16
    assert {
        "path": ["fields", 0, "normalized_value", "number", "value"],
        "code": "string_type", "input_type": "integer",
    } in diagnostic["violations"]
    assert {"path": ["fields", 0, "unit"], "code": "missing"} in diagnostic["violations"]
    assert {"path": ["fields", 0, "*"], "code": "extra_forbidden", "input_type": "string"} in diagnostic["violations"]
    assert "PRIVATE_" not in json.dumps(row)


@pytest.mark.parametrize("structured_output", [False, True])
def test_mixed_response_keeps_valid_siblings_and_grounds_every_schema_valid_item(llm_settings, structured_output):
    case = next(case for case in corpus() if case.id == "prose")
    first, invalid, later, ungrounded = (field.model_dump() for field in case.gold[:4])
    invalid["normalized_value"]["kind"] = "maximum"
    ungrounded["quote"] = "Частота: 990 Hz"
    def handler(request):
        response_format = json.loads(request.content)["response_format"]
        if structured_output:
            assert response_format["type"] == "json_schema"
            assert response_format["json_schema"]["schema"] == CandidateResponse.model_json_schema()
        else:
            assert response_format == {"type": "json_object"}
        return httpx.Response(200, json=mock_chat_completion(json.dumps({
            "fields": [first, invalid, later, ungrounded],
        })))

    result = run_extraction(case.data, llm_settings, "ollama", parser="ooxml",
                            structured_output=structured_output, transport=httpx.MockTransport(handler))

    assert result.status == "partial"
    assert result.response_format == ("json_schema" if structured_output else "json_object")
    assert (result.replies, result.valid_json, result.valid_schema) == (1, 1, 0)
    assert (result.schema_candidates, result.valid_candidates, result.invalid_candidates) == (4, 3, 1)
    assert [field.source_id for field in result.fields] == [first["source_id"], later["source_id"],
                                                            ungrounded["source_id"]]
    assert [field.status for field in result.fields] == ["verified", "verified", "rejected"]
    row = score(case, result)
    schema, grounding = row["issues"]
    assert (schema["stage"], schema["code"], schema["chunk"], schema["candidate_index"]) == (
        "schema", "invalid_response_schema", 0, 1,
    )
    assert schema["diagnostic"]["violations"] == [
        {"path": ["fields", 1, "normalized_value"], "code": "union_tag_invalid", "input_type": "object",
         "observed_limit_tag": "maximum"},
    ]
    assert (grounding["stage"], grounding["code"], grounding["chunk"], grounding["candidate_index"]) == (
        "grounding", "quote_not_found", 0, 3,
    )
    metrics = summarize([row])
    assert (metrics["tp"], metrics["fp"], metrics["fn"]) == (2, 0, 4)
    assert metrics["valid_schema_rate"] == 0
    assert metrics["valid_candidate_rate"] == 0.75
    assert metrics["invalid_candidate_rate"] == 0.25


def test_invalid_kind_diagnostic_hides_unknown_model_text(llm_settings):
    case = corpus()[0]
    field = case.gold[0].model_dump()
    field["normalized_value"]["kind"] = "PRIVATE_MODEL_TAG"
    row = score(case, run_mock_fields(case, [field], llm_settings))
    violation = row["issues"][0]["diagnostic"]["violations"][0]
    assert violation["code"] == "union_tag_invalid"
    assert "observed_limit_tag" not in violation
    assert "PRIVATE_MODEL_TAG" not in json.dumps(row)


def test_v3_examples_match_the_strict_contract_and_grounding_normalization():
    fields = []
    for line in PROMPTS["b1-technical-v3"].splitlines():
        if " => " in line:
            raw, example = line.split(" => ", 1)
            parts = json.loads(example)
            assert normalize(raw) == (parts["normalized_value"], parts["unit"], parts["limit"])
            fields.append(dict(parts, name="Sample", raw_value=raw, source_id="example", quote=f"Sample: {raw}"))
    response = CandidateResponse.model_validate({"fields": fields})
    assert [field.normalized_value.kind for field in response.fields] == ["number", "range", "text"]
    assert evaluate(case_ids=["prose"])["prompt_version"] == "b1-technical-v3"


@pytest.mark.parametrize(("shape", "pydantic_code"), [
    ("extra", "extra_forbidden"), ("oversized", "too_long"),
    ("object", "list_type"), ("missing", "missing"),
])
def test_invalid_envelope_never_salvages_candidates(shape, pydantic_code, llm_settings):
    case = corpus()[0]
    field = case.gold[0].model_dump()
    payloads = {
        "extra": {"fields": [field], "status": "verified"},
        "oversized": {"fields": [field] * 101},
        "object": {"fields": field},
        "missing": {},
    }
    result = run_mock_payload(case, payloads[shape], llm_settings)
    assert result.status == "failed" and result.fields == []
    assert (result.valid_schema, result.schema_candidates, result.valid_candidates, result.invalid_candidates) == (0, 0, 0, 0)
    row = score(case, result)
    issue, = row["issues"]
    assert issue["code"] == "invalid_response_schema"
    assert "candidate_index" not in issue
    assert issue["diagnostic"]["violations"][0]["code"] == pydantic_code
    assert summarize([row])["valid_candidate_rate"] is None


def test_escaped_credential_does_not_reach_synthetic_diagnostics(llm_settings):
    case = next(case for case in corpus() if case.id == "table")
    field = case.gold[2].model_dump()
    credential = llm_settings.ollama_api_key.get_secret_value()
    field["normalized_value"]["value"] = credential
    content = json.dumps({"fields": [field]}).replace(credential, rf"\u{ord(credential[0]):04x}" + credential[1:])
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json=mock_chat_completion(content)))

    result = run_extraction(case.data, llm_settings, "ollama", parser="ooxml", transport=transport)
    row = score(case, result, synthetic_diagnostics=True)
    assert result.fields == []
    assert row["issues"] == [{"stage": "llm", "code": "llm_sensitive_response", "chunk": 0}]
    assert credential not in json.dumps(row)


def test_escaped_credential_in_schema_invalid_item_blocks_valid_sibling(llm_settings):
    case = corpus()[0]
    valid, invalid = (item.model_dump() for item in case.gold[:2])
    credential = llm_settings.ollama_api_key.get_secret_value()
    invalid["normalized_value"]["kind"] = credential
    content = json.dumps({"fields": [valid, invalid]}).replace(
        credential, rf"\u{ord(credential[0]):04x}" + credential[1:],
    )
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json=mock_chat_completion(content)))
    result = run_extraction(case.data, llm_settings, "ollama", parser="ooxml", transport=transport)
    row = score(case, result)
    assert result.status == "failed" and result.fields == []
    assert result.schema_candidates == 0
    assert row["issues"] == [{"stage": "llm", "code": "llm_sensitive_response", "chunk": 0}]
    assert credential not in json.dumps(row)


@pytest.mark.parametrize(("rejected_index", "part"), [(0, "limit"), (1, "limit"), (2, "value")])
def test_table_diagnostics_distinguish_same_historical_counters(rejected_index, part, llm_settings):
    case = next(case for case in corpus() if case.id == "table")
    fields = [spec.model_dump() for spec in case.gold]
    edited = fields[rejected_index]
    if part == "limit":
        edited["limit"] = "minimum"
    else:
        edited["normalized_value"]["value"] = "PRIVATE_MODEL_TEXT"

    result = run_mock_fields(case, fields, llm_settings)
    public = score(case, result)
    assert (public["tp"], public["fp"], public["fn"], public["numeric_correct"],
            public["numeric_candidates"], public["quotes_confirmed"], public["rejected"]) == (2, 0, 1, 2, 2, 3, 1)
    entry = public["issues"][0]
    assert entry["code"] == "normalization_mismatch"
    assert entry["diagnostic"]["mismatches"] == [part]
    assert entry["diagnostic"]["field_index"] == rejected_index
    assert "synthetic_values" not in entry
    assert case.gold[rejected_index].raw_value not in json.dumps(public, ensure_ascii=False)
    with_values = score(case, result, synthetic_diagnostics=True)
    details = with_values["issues"][0]["synthetic_values"]
    assert details["raw_value"] == case.gold[rejected_index].raw_value
    assert details["expected"]["normalized_value"] == case.gold[rejected_index].normalized_value.model_dump()
    if part == "value":
        assert details["proposed"]["normalized_value"]["value"] == "[redacted]"
    else:
        assert details["proposed"]["limit"] == "minimum"
    assert "PRIVATE_MODEL_TEXT" not in json.dumps(with_values)


def test_prompt_revision_is_selectable_and_uses_same_grounding(llm_settings):
    case = next(case for case in corpus() if case.id == "table")
    sent_prompts = []
    field = case.gold[0].model_dump()
    field["normalized_value"]["maximum"] = "0.24"

    def handler(request):
        sent_prompts.append(json.loads(request.content)["messages"][0]["content"])
        return httpx.Response(200, json=mock_chat_completion(json.dumps({"fields": [field]})))

    for version in ("b1-technical-v1", "b1-technical-v2"):
        result = run_extraction(case.data, llm_settings, "ollama", parser="ooxml",
                                transport=httpx.MockTransport(handler), prompt_version=version)
        assert result.prompt_version == version
        assert result.status == "partial"
        assert result.issues[0].diagnostic.mismatches == ["maximum"]
    assert sent_prompts[0] == PROMPT_V1
    assert "each endpoint's own unit" in sent_prompts[1]
    assert 'unit null, limit "unspecified"' in sent_prompts[1]


def test_benchmark_case_filter_and_prompt_version():
    report = evaluate(case_ids=["prose", "table"], prompt_version="b1-technical-v1")
    assert report["prompt_version"] == "b1-technical-v1"
    assert [row["case"] for row in report["cases"]] == ["prose", "table"]
    assert report["metrics"]["tp"] == 9


def test_docling_projection_rejects_rewritten_text_and_aligns_only_unique_text(monkeypatch, llm_settings):
    import backend.extraction.sources as sources

    def fake_document(texts):
        items = [SimpleNamespace(text=text, self_ref=f"#/texts/{i}", label=SimpleNamespace(value="text"))
                 for i, text in enumerate(texts)]
        return SimpleNamespace(iterate_items=lambda: iter((item, 1) for item in items))

    lines = ["Технические характеристики", "Ток: 2 A", "Мощность: 4 W", "Мощность: 4 W", "Напряжение: 991 V"]
    monkeypatch.setattr(sources, "convert_docling", lambda _: (fake_document(lines), False))
    data = paragraphs("Ток: 2 A", "Мощность: 4 W", "Мощность: 4 W", "Напряжение: 220 V")
    items, notes = load_sources(data, llm_settings, "docling")
    assert [s.docling_ref for s in items] == ["#/texts/0", "#/texts/1", None, None, None]
    assert items[-1].text == "Напряжение: 220 V"
    assert "docling_unaligned_blocks:3" in notes


def test_docling_compares_table_coordinates_and_cell_text(llm_settings):
    from backend.extraction.sources import align_docling

    case = next(case for case in corpus() if case.id == "table")
    sources, _ = load_sources(case.data, llm_settings, "ooxml")
    cells = [s for s in sources if s.kind == "cell"]
    table_cells = [
        SimpleNamespace(start_row_offset_idx=s.row, start_col_offset_idx=s.column, text=s.text,
                        row_span=1, col_span=1) for s in cells
    ]
    table = SimpleNamespace(label=SimpleNamespace(value="table"), self_ref="#/tables/0",
                            data=SimpleNamespace(num_rows=6, num_cols=2, table_cells=table_cells))
    document = SimpleNamespace(iterate_items=lambda: iter([(table, 1)]))
    table_cells[1].start_col_offset_idx = 0
    assert "docling_unaligned_blocks:2" in align_docling(sources, document)
    assert all(s.docling_ref is None for s in cells)
    table_cells[1].start_col_offset_idx = 1
    assert "docling_unaligned_blocks:1" in align_docling(sources, document)
    assert [s.docling_ref for s in cells] == [f"#/tables/0@{s.row},{s.column}" for s in cells]


def test_docling_skips_invalid_grid_span_without_losing_inline_evidence(monkeypatch, llm_settings):
    import backend.extraction.sources as sources

    def forbidden(_data):
        pytest.fail("Unsafe grid spans must not reach the converter")

    monkeypatch.setattr(sources, "convert_docling", forbidden)
    document = Document()
    cell = document.add_table(rows=1, cols=1).cell(0, 0)
    cell.text = "Power: 1 W"
    span = OxmlElement("w:gridSpan")
    span.set(qn("w:val"), "0")
    cell._tc.get_or_add_tcPr().append(span)
    items, notes = load_sources(serialize(document), llm_settings, "docling")
    assert "docling_skipped_invalid_grid_span" in notes
    assert any(item.citable and item.text == "Power: 1 W" for item in items)


@pytest.mark.external
def test_b1_docling_real_conversion(llm_settings):
    pytest.importorskip("docling")
    for case in corpus()[:3]:
        result = run_extraction(case.data, llm_settings, "ollama", parser="docling",
                                transport=mock_transport(case))
        assert result.status == "completed", result.issues
        assert len(result.fields) == len(case.gold)
        if case.id == "table":
            assert any(s.kind == "table" and s.docling_ref for s in result.sources)
            assert any(s.kind == "cell" and s.docling_ref for s in result.sources)
        if case.id == "prose":
            assert any(s.kind == "heading" and s.docling_ref for s in result.sources)
        assert all(field.status == "verified" for field in result.fields)
