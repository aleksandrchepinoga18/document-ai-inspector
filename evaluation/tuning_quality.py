"""Small frozen extraction probe and offline comparison of A3 quality artifacts."""

import argparse
from hashlib import sha256
import json
from pathlib import Path
import sys

import httpx
from pydantic import BaseModel, ConfigDict, ValidationError


CASES = (
    ("The pressure limit is 12 bar. The facility has two pumps.", "pressure_limit", "12 bar"),
    ("The warranty period is 24 months. Delivery takes 6 weeks.", "warranty_period", "24 months"),
    ("Keep the backup for 30 days. The device has 16 ports.", "backup_retention", "30 days"),
    ("Delivery takes 6 weeks. Storage life is 12 months.", "storage_life", "12 months"),
    ("The transport limit is 20 kg. Installed mass is 35 kg.", "installed_mass", "35 kg"),
    ("Rated temperature is 60 °C. The warning threshold is 50 °C.", "warning_temperature", "50 °C"),
)
INSTRUCTION = ('Extract the requested value from the document. Return only a JSON object with '
               'keys "value" and "quote". Copy the value including its unit and quote the exact source substring.')
SETUP = {"temperature": 0, "top_p": 1, "seed": 42, "max_tokens": 96,
         "response_format": {"type": "json_object"}}


class Extraction(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    value: str
    quote: str


def score(content, source, expected):
    answer = Extraction.model_validate_json(content)
    exact = answer.value == expected
    grounded = expected in answer.quote and answer.quote in source
    return {"exact": exact, "grounded": grounded, "passed": exact and grounded}


def probe(output):
    identifier = sha256(json.dumps([CASES, INSTRUCTION, SETUP], sort_keys=True).encode()).hexdigest()
    rows = []
    with httpx.Client(base_url="http://vllm:8000", timeout=30, trust_env=False) as client:
        for index, (source, field, expected) in enumerate(CASES):
            try:
                payload = client.post("/v1/chat/completions", json=SETUP | {
                    "model": "qwen2.5-0.5b-a1", "messages": [
                        {"role": "system", "content": INSTRUCTION},
                        {"role": "user", "content": f"Field: {field}. Document: {source}"},
                    ],
                }).raise_for_status().json()["choices"][0]
                if payload["finish_reason"] != "stop":
                    rows.append({"index": index, "error": "incomplete_response", "passed": False})
                    continue
                rows.append({"index": index, **score(payload["message"]["content"], source, expected)})
            except (httpx.HTTPError, ValidationError, ValueError, KeyError, TypeError, IndexError):
                rows.append({"index": index, "error": "probe_failed", "passed": False})
    result = {"fingerprint": identifier, "cases": rows, "exact_and_grounded": sum(row["passed"] for row in rows)}
    with output.open("x", encoding="utf-8") as stream:
        json.dump(result, stream, indent=2)
        stream.write("\n")


def compare_quality(baseline, tuned):
    results = []
    for directory in (baseline, tuned):
        contradictions = list(directory.glob("quality/contradictions/*/summary.json"))
        extraction = directory / "quality" / "extraction.json"
        if len(contradictions) != 1 or not extraction.is_file():
            return {"status": "not_measured"}
        result = json.loads(contradictions[0].read_text(encoding="utf-8"))
        cases = json.loads(contradictions[0].with_name("cases.json").read_text(encoding="utf-8"))
        extracted = json.loads(extraction.read_text(encoding="utf-8"))
        params = result["params"]
        if (params["mode"] != "real" or params["provider"] != "vllm" or len(cases) != 24
                or len({case["document_id"] for case in cases}) != 24
                or [row["index"] for row in extracted["cases"]] != list(range(len(CASES)))):
            raise ValueError("incomplete A3 quality dataset")
        results.append((params, sorted(case["document_id"] for case in cases), extracted["fingerprint"], {
            "contradiction_f1": result["metrics"]["f1"],
            "valid_references_rate": result["metrics"]["references_valid_rate"],
            "failed_case_count": result["metrics"]["failed_case_count"],
            "extraction_exact_and_grounded": extracted["exact_and_grounded"],
            "extraction_cases": len(extracted["cases"]),
        }))
    before, after = results
    if before[:3] != after[:3]:
        raise ValueError("quality prompts, cases, settings or scoring differ")
    return {"status": "measured", "baseline": before[3], "tuned": after[3],
            "delta": {key: after[3][key] - before[3][key] for key in before[3]}}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    try:
        probe(parser.parse_args().output)
    except OSError:
        sys.exit("cannot write extraction evidence")
