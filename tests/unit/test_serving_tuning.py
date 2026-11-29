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
    assert plan["engine"] == ("v0" if experiment == "kv-fp8" else "v1")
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


@pytest.mark.parametrize("fault,reason", [
    (None, None),
    ("env", "VLLM_USE_V1=0"),
    ("missing-env", "runtime-engine.env"),
    ("engine", "intended V0 engine"),
    ("log-cache", "planned KV cache dtype"),
    ("fp16", "FP16 model dtype"),
    ("backend", "single XFormers"),
    ("extra-backend", "single XFormers"),
    ("args", "kv-cache-dtype"),
])
def test_fp8_checks_actual_environment_flags_and_engine_logs(tmp_path, fault, reason):
    matrix = Matrix.model_validate_json(CONFIG.read_text(encoding="utf-8"))
    root = tmp_path / "plan"
    prepare(root, matrix, "kv-fp8", 3, "a" * 40)
    plan = json.loads((root / "plan.json").read_text())
    for entry in plan["slots"][:2]:
        folder = root / entry["slot"]
        server = entry["server"]
        dtype = server["kv_cache_dtype"]
        args = ["--model", "/model", "--served-model-name", matrix.model, "--max-model-len", "2048",
                "--seed", "42", prefix_flag(server)]
        for key, (_, flag) in SERVING_FLAGS.items():
            args.extend((flag, str(server[key])))
        if fault == "args":
            args[args.index("--kv-cache-dtype") + 1] = "fp8_e5m2"
        (folder / "runtime.json").write_text(json.dumps({
            "Image": "vllm/vllm-openai@" + matrix.image_digest, "Cmd": args,
        }))
        if fault != "missing-env":
            use_v1 = "1" if fault == "env" else "0"
            (folder / "runtime-engine.env").write_text(
                f"VLLM_USE_V1={use_v1}\nVLLM_ATTENTION_BACKEND=XFORMERS\n"
            )
        engine = "V1" if fault == "engine" else "V0"
        model_dtype = "bfloat16" if fault == "fp16" else "float16"
        cache = "fp8_e5m2" if fault == "log-cache" else dtype
        backend = "Flash Attention" if fault == "backend" else "XFormers"
        logs = (f"Initializing a {engine} LLM engine (v0.8.5) with config: model='/model', "
                f"dtype=torch.{model_dtype}, max_seq_len=2048, kv_cache_dtype={cache}, device_config=cuda\n"
                f"Using {backend} backend.\n")
        if fault == "extra-backend":
            logs += "Using Flash Attention backend.\n"
        (folder / "runtime.log").write_text(logs)
        if reason is None:
            assert len(check_runtime(folder, server, plan)) == 64
        else:
            with pytest.raises(FileNotFoundError if fault == "missing-env" else ValueError, match=reason):
                check_runtime(folder, server, plan)


@pytest.mark.parametrize("message,code", [
    ("NotImplementedError: VLLM_USE_V1=1 is not supported with --kv-cache-dtype", "fp8_unsupported_by_engine"),
    ("RuntimeError: CUDA error: no kernel image is available for execution on the device", "fp8_gpu_kernel_unavailable"),
])
def test_fp8_unsupported_reports_blocked_with_original_diagnostic(tmp_path, message, code):
    matrix = Matrix.model_validate_json(CONFIG.read_text(encoding="utf-8"))
    root = tmp_path / "plan"
    prepare(root, matrix, "kv-fp8", 3, "a" * 40)
    folder = root / "01-tuned"
    (folder / "failure.kind").write_text("startup_failed\n")
    (folder / "runtime.log").write_text(message)
    result = compare(root)
    assert result["status"] == "experiment_blocked"
    assert result["blocked"][1] == {"slot": "01-tuned", "reason": f"{code}: {message}"}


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
