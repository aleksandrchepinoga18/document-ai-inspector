"""Prepare reproducible A3 pairs and compare completed artifacts offline."""

import argparse
import csv
from hashlib import sha256
import json
import math
from pathlib import Path
from random import Random
import re
from statistics import mean
import sys
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from evaluation.serving_load import Profile, input_fingerprint


CONFIG = Path(__file__).with_name("profiles") / "serving-a3.json"
SERVING_FLAGS = {
    "max_num_seqs": ("A3_MAX_NUM_SEQS", "--max-num-seqs"),
    "max_num_batched_tokens": ("A3_BATCH_TOKENS", "--max-num-batched-tokens"),
    "gpu_memory_utilization": ("A3_GPU_UTILIZATION", "--gpu-memory-utilization"),
    "dtype": ("A3_DTYPE", "--dtype"),
    "kv_cache_dtype": ("A3_KV_DTYPE", "--kv-cache-dtype"),
}


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Server(Contract):
    max_num_seqs: int = Field(ge=1, le=4)
    max_num_batched_tokens: int = Field(ge=512, le=2048)
    gpu_memory_utilization: float = Field(ge=0.50, le=0.75)
    dtype: Literal["half", "bfloat16"]
    kv_cache_dtype: Literal["auto", "fp8_e4m3"]
    prefix_caching: bool


class Experiment(Contract):
    factor: Literal["max_num_seqs", "max_num_batched_tokens", "gpu_memory_utilization",
                    "dtype", "kv_cache_dtype", "prefix_caching", "max_output_tokens"]
    value: int | float | str | bool
    prefix: Literal["shared", "unique"] | None = None
    engine: Literal["v0", "v1"] = "v1"


class Matrix(Contract):
    runtime_version: str = Field(pattern=r"^[0-9.]+$")
    image_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    model: str = Field(pattern=r"^[a-z0-9.-]+$")
    model_revision: str = Field(pattern=r"^[0-9a-f]{40}$")
    weights_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    server: Server
    workload: Profile
    experiments: dict[str, Experiment]


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path, payload):
    path.write_text(json.dumps(payload, indent=2, allow_nan=False) + "\n", encoding="utf-8")


def prefix_flag(server):
    return "--enable-prefix-caching" if server["prefix_caching"] else "--no-enable-prefix-caching"


def prepare(root: Path, matrix: Matrix, experiment: str, repeats: int, git_sha: str):
    if not 3 <= repeats <= 10 or not re.fullmatch(r"[0-9a-f]{40}", git_sha):
        raise ValueError("expected 3–10 repeats and a full Git SHA")
    change = matrix.experiments[experiment]
    if (change.engine == "v0") != (experiment == "kv-fp8"):
        raise ValueError("the V0 configuration is required for kv-fp8 and reserved for that experiment")
    baseline_server = matrix.server.model_dump()
    baseline_workload = matrix.workload.model_dump()
    if change.prefix:
        baseline_workload["prefix"] = change.prefix
    if baseline_workload["concurrency"] > 4 or baseline_workload["context_limit"] != 2048:
        raise ValueError("matrix exceeds the local A3 profile")
    tuned_server, tuned_workload = baseline_server.copy(), baseline_workload.copy()
    changed = tuned_workload if change.factor == "max_output_tokens" else tuned_server
    if changed[change.factor] == change.value:
        raise ValueError("variant must change its declared factor")
    if change.factor == "max_output_tokens" and type(change.value) is not int:
        raise ValueError("invalid output budget")
    changed[change.factor] = change.value
    Server.model_validate(tuned_server)
    profiles = {"baseline": Profile.model_validate(baseline_workload),
                "tuned": Profile.model_validate(tuned_workload)}
    root.mkdir(parents=True, exist_ok=False)
    metadata = matrix.model_dump(exclude={"experiments", "server", "workload"})
    plan = metadata | {
        "git_sha": git_sha, "experiment": experiment, "factor": change.factor, "engine": change.engine,
        "repeats": repeats, "input_sha256": input_fingerprint(profiles["baseline"], True), "slots": [],
    }
    rows = []
    for repeat in range(1, repeats + 1):
        order = ("baseline", "tuned") if repeat % 2 else ("tuned", "baseline")
        for arm in order:
            slot = f"{repeat:02d}-{arm}"
            folder = root / slot
            folder.mkdir()
            server = baseline_server if arm == "baseline" else tuned_server
            profile = profiles[arm].model_dump()
            write_json(folder / "workload.json", {"paired-a3": profile})
            env = {name: str(server[field]) for field, (name, _) in SERVING_FLAGS.items()}
            env["A3_PREFIX_FLAG"] = prefix_flag(server)
            (folder / "server.env").write_bytes("".join(f"{k}={v}\n" for k, v in env.items()).encode())
            plan["slots"].append({"slot": slot, "repeat": repeat, "arm": arm,
                                  "server": server, "profile": profile})
            rows.append("\t".join((slot, str(server["max_num_seqs"]), arm, str(repeat))))
    check_pairs(plan)
    write_json(root / "plan.json", plan)
    (root / "slots.tsv").write_bytes(("\n".join(rows) + "\n").encode())
    (root / "provenance.tsv").write_bytes(("\t".join(
        str(plan[key]) for key in ("git_sha", "image_digest", "model", "model_revision", "weights_sha256", "engine")
    ) + "\n").encode())


def check_runtime(folder, server, plan):
    info = read_json(folder / "runtime.json")
    if info["Image"] != "vllm/vllm-openai@" + plan["image_digest"]:
        raise ValueError("runtime image mismatch")
    args = info["Cmd"]
    fixed_args = args.copy()
    for field, (_, flag) in SERVING_FLAGS.items():
        actual = args[args.index(flag) + 1]
        expected = server[field]
        if (float(actual) if isinstance(expected, float) else actual) != (
                expected if isinstance(expected, float) else str(expected)):
            raise ValueError(f"runtime flag mismatch: {flag}")
        fixed_args[fixed_args.index(flag) + 1] = "<tuning>"
    if set(args) & {"--enable-prefix-caching", "--no-enable-prefix-caching"} != {prefix_flag(server)}:
        raise ValueError("prefix cache flag mismatch")
    for flag, expected in (("--model", "/model"), ("--served-model-name", plan["model"]),
                           ("--max-model-len", "2048"), ("--seed", "42")):
        if args[args.index(flag) + 1] != expected:
            raise ValueError(f"runtime flag mismatch: {flag}")
    fixed_args[fixed_args.index(prefix_flag(server))] = "<prefix-cache>"
    if plan.get("engine") == "v0":
        observed = (folder / "runtime-engine.env").read_text(encoding="utf-8").splitlines()
        if sorted(observed) != ["VLLM_ATTENTION_BACKEND=XFORMERS", "VLLM_USE_V1=0"]:
            raise ValueError("runtime must use VLLM_USE_V1=0 and XFORMERS")
        log = (folder / "runtime.log").read_text(encoding="utf-8", errors="replace")
        init = re.findall(r"Initializing a (V[01]) LLM engine \(v([^)]*)\) with config: ([^\r\n]+)", log)
        if not init or {(engine, version) for engine, version, _ in init} != {("V0", plan["runtime_version"])}:
            raise ValueError("runtime logs do not confirm the intended V0 engine")
        expected_config = ("dtype=torch.float16", f'kv_cache_dtype={server["kv_cache_dtype"]}')
        if any(not set(expected_config).issubset(config.split(", ")) for _, _, config in init):
            raise ValueError("runtime logs do not confirm FP16 model dtype and the planned KV cache dtype")
        backends = set(re.findall(
            r"\bUsing (XFormers|Flash Attention|FlashInfer|Triton|Triton MLA|FlashMLA) backend"
            r"(?: on V[01] engine)?\.", log
        ))
        if backends != {"XFormers"}:
            raise ValueError("runtime logs do not confirm a single XFormers attention backend")
    return sha256(json.dumps(fixed_args).encode()).hexdigest()


def read_slot(root, slot, plan):
    folder = root / slot["slot"]
    if (folder / "failure.kind").is_file():
        raise ValueError("recorded slot failure")
    command_signature = check_runtime(folder, slot["server"], plan)
    (path,) = folder.glob("performance/*/manifest.json")
    manifest = read_json(path)
    expected = {key: plan[key] for key in ("git_sha", "model", "model_revision", "image_digest", "input_sha256")}
    expected |= {"engine": "vllm", "cold": True, "profile_config": slot["profile"],
                 "server_max_seqs": slot["server"]["max_num_seqs"]}
    if any(manifest.get(key) != value for key, value in expected.items()):
        raise ValueError("workload or provenance mismatch")
    result = read_json(path.with_name("summary.json"))
    if result["runtime_version"] != plan["runtime_version"] or result["status"] != "ok":
        raise ValueError("benchmark did not complete on the intended runtime")
    m = result["metrics"]
    if (m["successful"] != slot["profile"]["requests"] or m["errors"]
            or m["max_in_flight"] != slot["profile"]["concurrency"]):
        raise ValueError("incomplete measured workload")
    (gpu,) = m["gpu"]
    with path.with_name("requests.csv").open(encoding="utf-8", newline="") as stream:
        (cold,) = [row for row in csv.DictReader(stream) if row["phase"] == "cold" and row["status"] == "ok"]
    blocks = m["server"]["counter_deltas"]
    hits, queries = blocks.get("gpu_prefix_cache_hits_total"), blocks.get("gpu_prefix_cache_queries_total")
    step_total, step_count = blocks.get("iteration_tokens_total_sum"), blocks.get("iteration_tokens_total_count")
    log = (folder / "runtime.log").read_text(encoding="utf-8", errors="replace")
    capacity = re.search(r"GPU KV cache size:\s*([\d,]+) tokens", log)
    return {
        "device": [gpu[key] for key in ("gpu", "driver", "memory_total_mib")],
        "command_signature": command_signature,
        "startup_seconds": int((folder / "startup.seconds").read_text()),
        "warm_e2e_p95_seconds": m["e2e_seconds"]["p95"],
        "warm_ttft_p95_seconds": m["ttft_seconds"]["p95"],
        "warm_requests_per_second": m["requests_per_second"],
        "warm_output_tokens_per_second": m["output_tokens_per_second"],
        "warm_output_tokens": m["output_tokens"],
        "peak_vram_mib": gpu["peak_memory_used_mib"],
        "cold_e2e_seconds": float(cold["e2e_seconds"]),
        "cold_ttft_seconds": float(cold["ttft_seconds"]),
        "cache_hit_blocks": hits,
        "cache_query_blocks": queries,
        "cache_hit_fraction": hits / queries if hits is not None and queries else None,
        "mean_tokens_per_engine_step": step_total / step_count if step_total is not None and step_count else None,
        "queue_mean_seconds": m["server"]["histograms"]["queue"]["mean_seconds"],
        "kv_capacity_tokens": int(capacity[1].replace(",", "")) if capacity else None,
    }


def paired_interval(baseline, tuned):
    if any(x is None for x in baseline + tuned):
        return None
    diffs = [b - a for a, b in zip(baseline, tuned, strict=True)]
    rng = Random(42)
    draws = sorted(mean(rng.choices(diffs, k=len(diffs))) for _ in range(5000))
    return {"baseline_mean": mean(baseline), "tuned_mean": mean(tuned), "delta": mean(diffs),
            "delta_ci95": [draws[math.ceil(.025 * len(draws)) - 1], draws[math.ceil(.975 * len(draws)) - 1]],
            "pairs": len(diffs)}


def check_pairs(plan):
    repeats = plan["repeats"]
    if type(repeats) is not int or not 3 <= repeats <= 10:
        raise ValueError("invalid paired replicate count")
    expected = [(index, arm) for index in range(1, repeats + 1)
                for arm in (("baseline", "tuned") if index % 2 else ("tuned", "baseline"))]
    arms = {}
    if [(s["repeat"], s["arm"]) for s in plan["slots"]] != expected:
        raise ValueError("missing or out-of-order paired slots")
    for slot in plan["slots"]:
        if slot["slot"] != f'{slot["repeat"]:02d}-{slot["arm"]}':
            raise ValueError("invalid slot identifier")
        profile = Profile.model_validate(slot["profile"])
        settings = Server.model_validate(slot["server"]).model_dump() | profile.model_dump()
        if input_fingerprint(profile, True) != plan["input_sha256"]:
            raise ValueError("paired request inputs differ")
        if arms.setdefault(slot["arm"], settings) != settings:
            raise ValueError("configuration drift within an arm")
    changes = {key for key, value in arms["baseline"].items() if value != arms["tuned"][key]}
    if changes != {plan["factor"]}:
        raise ValueError("comparison requires exactly one declared factor")
    if plan.get("engine") == "v0" or plan["experiment"] == "kv-fp8":
        if (plan.get("engine") != "v0" or plan["experiment"] != "kv-fp8"
                or plan["factor"] != "kv_cache_dtype"
                or arms["baseline"]["kv_cache_dtype"] != "auto"
                or arms["tuned"]["kv_cache_dtype"] != "fp8_e4m3"
                or arms["baseline"]["dtype"] != "half"
                or arms["baseline"]["prefix_caching"]):
            raise ValueError("kv-fp8 requires V0 for both arms and FP16 with prefix cache disabled")
    return arms


def failure_reason(folder, error, fp8_tuned):
    path = folder / "failure.kind"
    if not path.is_file():
        return str(error)
    kind = path.read_text().strip()
    logs = "\n".join((folder / name).read_text(encoding="utf-8", errors="replace")
                     for name in ("runtime.log", "startup.log", "benchmark.log") if (folder / name).is_file())
    if fp8_tuned:
        patterns = (
            ("fp8_gpu_kernel_unavailable", r"no kernel image is available|invalid device function|"
             r"(?:FP8|fp8_e4m3).*requires.*(?:compute capability|SM [0-9])"),
            ("fp8_unsupported_by_engine", r"VLLM_USE_V1=1 is not supported with --kv-cache-dtype|"
             r"(?:NotImplementedError|ValueError|RuntimeError):.*(?:FP8|fp8_e4m3|kv.cache.dtype).*(?:not supported|unsupported)|"
             r"(?:NotImplementedError|ValueError|RuntimeError):.*(?:not supported|unsupported).*(?:FP8|fp8_e4m3|kv.cache.dtype)"),
        )
        for code, pattern in patterns:
            match = next((line.strip() for line in logs.splitlines() if re.search(pattern, line, re.I)), None)
            if match:
                return f"{code}: {match}"
    if kind in {"startup_failed", "benchmark_failed"}:
        # Keep the original diagnostic when the runtime reports a different cause.
        match = next((line.strip() for line in logs.splitlines()
                      if re.search(r"\b(?:NotImplementedError|RuntimeError|ValueError|ImportError):", line)), None)
        if match:
            return f"{kind}: {match}"
    return kind


def compare(root):
    plan = read_json(root / "plan.json")
    if plan.get("experiment") == "kv-fp8" and plan.get("engine") != "v0":
        return {"status": "experiment_blocked", "blocked": [
            {"reason": "The old kv-fp8 plan does not establish V0 for both arms. Prepare a new run."}
        ], "completed_slots": {}}
    arms = check_pairs(plan)
    slots = {}
    blocked = []
    for entry in plan["slots"]:
        try:
            slots[entry["slot"]] = read_slot(root, entry, plan)
        except (OSError, KeyError, TypeError, IndexError, ValueError) as error:
            reason = failure_reason(root / entry["slot"], error,
                                    plan["experiment"] == "kv-fp8" and entry["arm"] == "tuned")
            blocked.append({"slot": entry["slot"], "reason": reason})
    if blocked:
        return {"status": "experiment_blocked", "blocked": blocked, "completed_slots": slots}
    if len({tuple(row["device"]) for row in slots.values()}) != 1:
        raise ValueError("GPU or driver changed between runs")
    if len({row["command_signature"] for row in slots.values()}) != 1:
        raise ValueError("fixed server arguments differ between runs")
    baseline = [slots[s["slot"]] for s in plan["slots"] if s["arm"] == "baseline"]
    tuned = [slots[s["slot"]] for s in plan["slots"] if s["arm"] == "tuned"]
    stats = {key: paired_interval([r[key] for r in baseline], [r[key] for r in tuned])
             for key in baseline[0] if key not in {"device", "command_signature"}}
    from evaluation.tuning_quality import compare_quality
    quality = compare_quality(root / "01-baseline", root / "01-tuned")
    return {"status": "measured", "engine": plan.get("engine", "v1"),
            "factor": plan["factor"], "input_sha256": plan["input_sha256"],
            "arm_values": {arm: values[plan["factor"]] for arm, values in arms.items()},
            "interval_method": "exploratory percentile bootstrap over paired run-level deltas",
            "paired_metrics": stats, "quality": quality, "runs": slots}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    prep = commands.add_parser("prepare")
    prep.add_argument("--experiment", required=True)
    prep.add_argument("--run-dir", required=True, type=Path)
    prep.add_argument("--repeats", type=int, default=3)
    prep.add_argument("--git-sha", required=True)
    prep.add_argument("--config", type=Path, default=CONFIG)
    report = commands.add_parser("compare")
    report.add_argument("--run-dir", required=True, type=Path)
    verify = commands.add_parser("verify-runtime")
    verify.add_argument("--run-dir", required=True, type=Path)
    verify.add_argument("--slot", required=True)
    opts = parser.parse_args(argv)
    try:
        if opts.command == "prepare":
            prepare(opts.run_dir, Matrix.model_validate(read_json(opts.config)), opts.experiment, opts.repeats, opts.git_sha)
            result = {"status": "planned"}
        elif opts.command == "compare":
            result = compare(opts.run_dir)
            write_json(opts.run_dir / "comparison.json", result)
        else:
            plan = read_json(opts.run_dir / "plan.json")
            check_pairs(plan)
            slot = next((entry for entry in plan["slots"] if entry["slot"] == opts.slot), None)
            if slot is None:
                raise ValueError("unknown slot")
            check_runtime(opts.run_dir / opts.slot, slot["server"], plan)
            result = {"status": "verified"}
        print(json.dumps({"status": result["status"]}))
        return int(result["status"] == "experiment_blocked")
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(json.dumps({"status": "failed", "error": str(error)}))
        return 2


if __name__ == "__main__":
    sys.exit(main())
