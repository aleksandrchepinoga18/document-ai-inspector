"""Optional server and GPU evidence with explicit missing measurements."""

import asyncio
from contextlib import suppress
import csv
import math
import re

import httpx


HISTOGRAMS = {
    "queue": "request_queue_time_seconds",
    "engine_e2e": "e2e_request_latency_seconds",
    "inference": "request_inference_time_seconds",
    "prefill": "request_prefill_time_seconds",
    "decode": "request_decode_time_seconds",
    "ttft": "time_to_first_token_seconds",
    "tpot": "request_time_per_output_token_seconds",
}
GAUGES = ("num_requests_running", "num_requests_waiting", "gpu_cache_usage_perc", "kv_cache_usage_perc")
COUNTERS = ("prompt_tokens_total", "generation_tokens_total", "prefix_cache_hits_total",
            "prefix_cache_queries_total", "gpu_prefix_cache_hits_total", "gpu_prefix_cache_queries_total",
            "iteration_tokens_total_count", "iteration_tokens_total_sum",
            "num_preemptions_total", "request_success_total")
SELECTED = set(GAUGES + COUNTERS) | {
    stem + suffix for stem in HISTOGRAMS.values() for suffix in ("_sum", "_count")
}
METRIC = re.compile(r'^vllm:([\w:]+)(?:\{(?:[^"\\}]|"(?:[^"\\]|\\.)*")*\})?\s+(\S+)')


def parse_metrics(text: str) -> dict[str, float]:
    result = {}
    for line in text.splitlines():
        match = METRIC.match(line)
        if match and match[1] in SELECTED:
            try:
                value = float(match[2])
            except ValueError:
                continue
            if math.isfinite(value):
                result[match[1]] = result.get(match[1], 0.0) + value
    return result


async def scrape(client: httpx.AsyncClient) -> dict[str, float]:
    try:
        response = await client.get("/metrics", timeout=3)
        return parse_metrics(response.text) if response.status_code == 200 else {}
    except httpx.RequestError:
        return {}


def server_summary(before: dict, after: dict, samples: list[dict]) -> dict:
    def delta(key):
        if key in before and key in after and after[key] >= before[key]:
            return after[key] - before[key]
        return None

    histograms = {}
    for label, stem in HISTOGRAMS.items():
        count = delta(stem + "_count")
        total = delta(stem + "_sum")
        histograms[label] = {
            "observations": count,
            "mean_seconds": total / count if count and total is not None else None,
        }
    peaks = {key: max((sample[key] for sample in samples if key in sample), default=None) for key in GAUGES}
    return {"histograms": histograms, "counter_deltas": {key: delta(key) for key in COUNTERS},
            "sampled_gauge_peaks": peaks, "scrapes_with_metrics": sum(bool(s) for s in samples)}


def parse_gpu(text: str) -> list[dict]:
    def number(value):
        try:
            return int(value)
        except ValueError:
            return None

    rows = []
    for row in csv.reader(text.splitlines(), skipinitialspace=True):
        if len(row) == 6 and row[0].isdigit():
            rows.append({"gpu_index": int(row[0]), "gpu": row[1], "driver": row[2],
                         "utilization_pct": number(row[3]), "memory_used_mib": number(row[4]),
                         "memory_total_mib": number(row[5])})
    return rows


async def sample_gpu() -> list[dict]:
    try:
        process = await asyncio.create_subprocess_exec(
            "nvidia-smi", "--query-gpu=index,name,driver_version,utilization.gpu,memory.used,memory.total",
            "--format=csv,noheader,nounits", stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError:
        return []
    try:
        output, _ = await asyncio.wait_for(process.communicate(), 3)
    except (TimeoutError, asyncio.CancelledError):
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
        await process.wait()
        if asyncio.current_task().cancelling():
            raise
        return []
    return parse_gpu(output.decode(errors="replace")) if process.returncode == 0 else []


def gpu_summary(samples: list[dict]) -> list[dict]:
    rows = []
    for index in sorted({row["gpu_index"] for row in samples}):
        device = [row for row in samples if row["gpu_index"] == index]
        metadata = {key: device[0][key] for key in ("gpu_index", "gpu", "driver", "memory_total_mib")}
        rows.append(metadata | {
            "samples": len(device),
            "peak_memory_used_mib": max((row["memory_used_mib"] for row in device
                                         if row["memory_used_mib"] is not None), default=None),
            "peak_utilization_pct": max((row["utilization_pct"] for row in device
                                         if row["utilization_pct"] is not None), default=None),
        })
    return rows
