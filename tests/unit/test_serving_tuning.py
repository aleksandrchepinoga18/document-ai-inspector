import json

import pytest

from evaluation.serving_load import Profile, input_fingerprint
from evaluation import serving_tuning
from evaluation.serving_tuning import (
    CONFIG, Matrix, SERVING_FLAGS, check_runtime, compare, paired_interval, prefix_flag, prepare,
)
from evaluation.tuning_quality import compare_quality, score


@pytest.mark.parametrize("experiment", json.loads(CONFIG.read_text(encoding="utf-8"))["experiments"])
def test_plan_changes_only_declared_factor_and_keeps_inputs(tmp_path, experiment):
    config = Matrix.model_validate_json(CONFIG.read_text(encoding="utf-8"))
    root = tmp_path / "plan"
    prepare(root, config, experiment, 3, "a" * 40)
    plan = json.loads((root / "plan.json").read_text())
    assert [(row["repeat"], row["arm"]) for row in plan["slots"]] == [
        (1, "baseline"), (1, "tuned"), (2, "tuned"), (2, "baseline"), (3, "baseline"), (3, "tuned"),
    ]
    baseline, tuned = plan["slots"][:2]
    before = baseline["server"] | baseline["profile"]
    after = tuned["server"] | tuned["profile"]
    assert {name for name in before if before[name] != after[name]} == {plan["factor"]}
    assert input_fingerprint(Profile.model_validate(tuned["profile"]), True) == plan["input_sha256"]
    assert compare(root)["status"] == "experiment_blocked"


def test_runtime_config_rejects_flag_drift(tmp_path):
    matrix = Matrix.model_validate_json(CONFIG.read_text(encoding="utf-8"))
    server = matrix.server.model_dump()
    params = ["--model", "/model", "--served-model-name", matrix.model,
              "--max-model-len", "2048", "--seed", "42", prefix_flag(server)]
    for key, (_, flag) in SERVING_FLAGS.items():
        params.extend((flag, str(server[key])))
    config = {"Image": "vllm/vllm-openai@" + matrix.image_digest, "Cmd": params}
    path = tmp_path / "runtime.json"
    path.write_text(json.dumps(config))
    assert len(check_runtime(tmp_path, server, matrix.model_dump())) == 64
    params[params.index("--max-num-seqs") + 1] = "1"
    path.write_text(json.dumps(config))
    with pytest.raises(ValueError, match="max-num-seqs"):
        check_runtime(tmp_path, server, matrix.model_dump())


def test_paired_intervals_preserve_direction_and_missing_data():
    result = paired_interval([3, 4, 5], [2, 3, 4])
    assert result["delta"] == -1 and result["delta_ci95"] == [-1, -1]
    assert paired_interval([1, None, 1], [1, 1, 1]) is None


def test_compare_pairs_and_rejects_an_extra_tuning_factor(tmp_path, monkeypatch):
    config = Matrix.model_validate_json(CONFIG.read_text(encoding="utf-8"))
    root = tmp_path / "plan"
    prepare(root, config, "prefix-shared", 3, "a" * 40)

    def completed(root, slot, plan):
        return {"device": ["GPU", "566.07", 4096], "command_signature": "same",
                "warm_requests_per_second": 4 if slot["arm"] == "baseline" else 5}

    monkeypatch.setattr(serving_tuning, "read_slot", completed)
    comparison = compare(root)
    assert comparison["arm_values"] == {"baseline": False, "tuned": True}
    assert comparison["paired_metrics"]["warm_requests_per_second"]["delta_ci95"] == [1, 1]
    assert comparison["quality"] == {"status": "not_measured"}
    plan = json.loads((root / "plan.json").read_text())
    for slot in plan["slots"]:
        if slot["arm"] == "tuned":
            slot["server"]["max_num_seqs"] = 3
    (root / "plan.json").write_text(json.dumps(plan))
    with pytest.raises(ValueError, match="exactly one declared factor"):
        compare(root)


def test_extraction_requires_grounding_and_missing_quality_is_visible(tmp_path):
    assert score('{"value":"12 bar","quote":"limit is 12 bar"}', "The limit is 12 bar.", "12 bar")["passed"]
    assert not score('{"value":"12 bar","quote":"limit is 120 bar"}', "The limit is 12 bar.", "12 bar")["passed"]
    assert compare_quality(tmp_path, tmp_path) == {"status": "not_measured"}
