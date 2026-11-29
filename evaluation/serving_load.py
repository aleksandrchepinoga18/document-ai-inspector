"""Closed-loop streaming benchmark for a dedicated local completion endpoint."""

import argparse
import asyncio
import csv
from datetime import datetime, timezone
from hashlib import sha256
import json
import math
from pathlib import Path
import platform
import re
import sys
import time
from typing import Literal
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from evaluation.serving_telemetry import gpu_summary, sample_gpu, scrape, server_summary


CONFIG = Path(__file__).with_name("profiles") / "serving-a2.json"
OOM = re.compile(r"out.of.memory|cuda_error_out_of_memory|no available memory for the cache blocks", re.I)
MODEL_PATTERN = r"^[a-zA-Z0-9][a-zA-Z0-9_./:-]{0,119}$"


class Profile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    requests: int = Field(ge=1, le=5000)
    concurrency: int = Field(ge=1, le=16)
    warmup: int = Field(ge=0, le=100)
    prompt_rows: int = Field(ge=1, le=128)
    max_output_tokens: int = Field(ge=1, le=512)
    prefix: Literal["shared", "unique"]
    context_limit: int = Field(default=2048, ge=128, le=32768)
    timeout_seconds: float = Field(default=45, ge=0.1, le=180)
    poll_seconds: float = Field(default=1, ge=0.25, le=10)
    seed: int = Field(default=42, ge=0, le=2**31 - 1)

    @model_validator(mode="after")
    def check_budget(self):
        if self.requests < self.concurrency or self.max_output_tokens >= self.context_limit:
            raise ValueError("invalid concurrency or context budget")
        return self


class Options(BaseModel):
    endpoint: str
    engine: Literal["vllm", "ollama"]
    model: str = Field(pattern=MODEL_PATTERN)
    profile: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,49}$")
    config: Path
    output: Path
    git_sha: str | None = Field(default=None, pattern=r"^[0-9a-f]{7,40}$")
    image_digest: str | None = Field(default=None, pattern=r"^sha256:[0-9a-f]{64}$")
    model_revision: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9_.:-]{1,80}$")
    server_max_seqs: int | None = Field(default=None, ge=1)
    cold: bool = False

    @model_validator(mode="after")
    def check_endpoint(self):
        url = urlsplit(self.endpoint)
        hosts = {"localhost", "127.0.0.1", "::1", "vllm"} if self.engine == "vllm" else {
            "localhost", "127.0.0.1", "::1"
        }
        if (url.scheme != "http" or url.hostname not in hosts or url.username is not None
                or url.password is not None or url.query or url.fragment or url.path not in {"", "/"}
                or url.port == 0):
            raise ValueError("use a dedicated loopback endpoint or the internal vllm service name")
        if self.engine == "ollama" and (":cloud" in self.model.lower() or self.model.lower().endswith("-cloud")):
            raise ValueError("cloud models are outside this benchmark")
        return self


class RequestRecord(BaseModel):
    phase: str
    request_index: int
    status: str = "error"
    error: str | None = None
    http_status: int | None = None
    finish_reason: str | None = None
    prompt_tokens: int | None = None
    output_tokens: int | None = None
    content_events: int = 0
    headers_seconds: float | None = None
    ttft_seconds: float | None = None
    tpot_seconds: float | None = None
    e2e_seconds: float = 0


def make_messages(profile: Profile, index: int) -> list[dict]:
    prefix = ("Catalogue control 4172." if profile.prefix == "shared" else
              f"Catalogue control {sha256(f'{profile.seed}/{index}'.encode()).hexdigest()[:16]}.")
    # Keep the long shared prefix the same while changing the last line per request.
    rows = "\n".join(f"Item {i:03d}: amber sample, batch {i % 7}, accepted."
                     for i in range(profile.prompt_rows))
    return [
        {"role": "system", "content": "Use plain text. Follow the final instruction."},
        {"role": "user", "content": (f"{prefix}\n{rows}\nRun {index}. "
            "Repeat 'amber sample accepted' on 200 separate lines. Begin immediately.")},
    ]


def input_fingerprint(profile: Profile, cold: bool) -> str:
    digest = sha256()
    for index in range(-profile.warmup - int(cold), profile.requests):
        digest.update(json.dumps(make_messages(profile, index), sort_keys=True).encode())
        digest.update(b"\n")
    return digest.hexdigest()


def request_body(options: Options, profile: Profile, index: int) -> dict:
    return {
        "model": options.model, "messages": make_messages(profile, index),
        "max_tokens": profile.max_output_tokens, "temperature": 0, "top_p": 1, "seed": profile.seed,
        "stream": True, "stream_options": {"include_usage": True},
    }


async def sse_data(response: httpx.Response):
    fields = []
    async for line in response.aiter_lines():
        if line.startswith("data:"):
            fields.append(line[5:].lstrip(" "))
        elif not line and fields:
            yield "\n".join(fields)
            fields.clear()
    if fields:
        yield "\n".join(fields)


def usage_value(data: dict, key: str) -> int | None:
    value = data.get(key)
    return value if type(value) is int and value >= 0 else None


async def measure_request(client, options, profile, phase, index) -> RequestRecord:
    result = RequestRecord(phase=phase, request_index=index)
    started = time.perf_counter()
    first = last = None
    done = False
    try:
        async with asyncio.timeout(profile.timeout_seconds):
            async with client.stream("POST", "/v1/chat/completions", json=request_body(options, profile, index)) as response:
                result.headers_seconds = time.perf_counter() - started
                result.http_status = response.status_code
                if response.status_code != 200:
                    chunks = response.aiter_bytes(chunk_size=8192)
                    body = await anext(chunks, b"")
                    result.error = "oom" if OOM.search(body.decode(errors="replace")) else f"http_{response.status_code}"
                    return result
                async for event in sse_data(response):
                    if event == "[DONE]":
                        done = True
                        break
                    payload = json.loads(event)
                    if payload.get("error"):
                        result.error = "oom" if OOM.search(str(payload["error"])) else "stream_error"
                        return result
                    if usage := payload.get("usage"):
                        result.prompt_tokens = usage_value(usage, "prompt_tokens")
                        result.output_tokens = usage_value(usage, "completion_tokens")
                    for choice in payload.get("choices", []):
                        if reason := choice.get("finish_reason"):
                            result.finish_reason = reason if reason in {"stop", "length"} else "other"
                        if delta := choice.get("delta", {}).get("content"):
                            if not isinstance(delta, str):
                                raise ValueError("invalid content delta")
                            last = time.perf_counter()
                            if first is None:
                                first = last
                                result.ttft_seconds = first - started
                            result.content_events += 1
        if not done or first is None or result.finish_reason not in {"stop", "length"}:
            result.error = "incomplete_stream"
            return result
        if result.output_tokens is not None and result.output_tokens > profile.max_output_tokens:
            result.error = "output_budget_exceeded"
            return result
        if result.output_tokens and result.output_tokens == result.content_events and result.output_tokens > 1:
            result.tpot_seconds = (last - first) / (result.output_tokens - 1)
        result.status = "ok"
    except (TimeoutError, httpx.TimeoutException):
        result.error = "timeout"
    except httpx.ConnectError:
        result.error = "connect_error"
    except httpx.RequestError:
        result.error = "transport_error"
    except (ValueError, TypeError, AttributeError, KeyError):
        result.error = "invalid_stream"
    finally:
        result.e2e_seconds = time.perf_counter() - started
    return result


async def run_phase(client, options, profile, phase, count, start_index=0):
    jobs = iter(range(start_index, start_index + count))
    rows = []
    active = peak = 0
    exhausted = False

    async def worker():
        nonlocal active, peak, exhausted
        while not exhausted:
            index = next(jobs, None)
            if index is None:
                return
            active += 1
            peak = max(peak, active)
            row = await measure_request(client, options, profile, phase, index)
            active -= 1
            rows.append(row)
            exhausted = exhausted or row.error == "oom"

    started = time.perf_counter()
    await asyncio.gather(*(worker() for _ in range(min(count, profile.concurrency))))
    return sorted(rows, key=lambda row: row.request_index), time.perf_counter() - started, peak


def percentiles(values) -> dict:
    data = sorted(value for value in values if value is not None)
    return {f"p{q}": data[math.ceil(q / 100 * len(data)) - 1] if data else None for q in (50, 95, 99)}


def summarize(rows: list[RequestRecord], elapsed: float, peak: int, planned: int) -> dict:
    successful = [row for row in rows if row.status == "ok"]
    errors = {}
    for row in rows:
        if row.error:
            errors[row.error] = errors.get(row.error, 0) + 1

    def tokens(field):
        values = [getattr(row, field) for row in successful]
        return sum(values) if values and None not in values else None

    prompt_tokens = tokens("prompt_tokens")
    output_tokens = tokens("output_tokens")
    return {
        "planned": planned, "attempted": len(rows), "successful": len(successful),
        "not_started": planned - len(rows), "errors": errors,
        "error_fraction": (len(rows) - len(successful)) / len(rows) if rows else None,
        "max_in_flight": peak, "wall_seconds": elapsed,
        "requests_per_second": len(successful) / elapsed if rows and elapsed > 0 else None,
        "input_tokens": prompt_tokens, "output_tokens": output_tokens,
        "input_tokens_per_second": prompt_tokens / elapsed if prompt_tokens is not None and elapsed > 0 else None,
        "output_tokens_per_second": output_tokens / elapsed if output_tokens is not None and elapsed > 0 else None,
        "e2e_seconds": percentiles(row.e2e_seconds for row in successful),
        "headers_seconds": percentiles(row.headers_seconds for row in successful),
        "ttft_seconds": percentiles(row.ttft_seconds for row in successful),
        "tpot_seconds": percentiles(row.tpot_seconds for row in successful),
        "tpot_observations": sum(row.tpot_seconds is not None for row in successful),
        "transport_only_seconds": None,
    }


async def preflight(client, options, profile):
    version_path = "/version" if options.engine == "vllm" else "/api/version"
    version = (await client.get(version_path, timeout=5)).raise_for_status().json()["version"]
    if options.engine == "ollama":
        info = (await client.post("/api/show", json={"model": options.model}, timeout=5)).raise_for_status().json()
        if info.get("remote_host") or info.get("remote_model"):
            raise ValueError("cloud model")
    if options.engine == "vllm":
        # Check representative boundary inputs before doing any generation.
        sampled = (-profile.warmup - 1, 0, profile.requests - 1)
        for index in sampled:
            response = await client.post("/tokenize", json={
                "model": options.model, "messages": make_messages(profile, index),
                "add_generation_prompt": True,
            }, timeout=10)
            response.raise_for_status()
            data = response.json()
            if data["count"] + profile.max_output_tokens > min(profile.context_limit, data["max_model_len"]):
                raise ValueError("context budget exceeded")
    return version


async def run(options: Options, profile: Profile) -> tuple[dict, list, list, list]:
    records, gpu_samples, server_samples = [], [], []
    limits = httpx.Limits(max_connections=profile.concurrency, max_keepalive_connections=profile.concurrency)
    async with httpx.AsyncClient(base_url=options.endpoint, trust_env=False, limits=limits, timeout=None) as client, \
            httpx.AsyncClient(base_url=options.endpoint, trust_env=False) as telemetry:
        try:
            version = await preflight(client, options, profile)
        except httpx.TimeoutException:
            return {"status": "blocked", "error": "preflight_timeout"}, records, gpu_samples, server_samples
        except httpx.ConnectError:
            return {"status": "blocked", "error": "runtime_unreachable"}, records, gpu_samples, server_samples
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            return {"status": "blocked", "error": "preflight_rejected"}, records, gpu_samples, server_samples
        if options.cold:
            cold, _, _ = await run_phase(client, options, profile, "cold", 1, -profile.warmup - 1)
            records.extend(cold)
        if not any(row.error == "oom" for row in records):
            warmup, _, _ = await run_phase(client, options, profile, "warmup", profile.warmup, -profile.warmup)
            records.extend(warmup)
        if any(row.error == "oom" for row in records):
            return {"status": "failed", "runtime_version": version, "error": "oom_before_measurement"}, records, gpu_samples, server_samples
        before = await scrape(telemetry)
        sampled_at = time.perf_counter()
        finished = asyncio.Event()

        async def observe():
            while not finished.is_set():
                offset = time.perf_counter() - sampled_at
                server, gpu = await asyncio.gather(scrape(telemetry), sample_gpu())
                server_samples.append({"offset_seconds": offset, **server})
                gpu_samples.extend({"offset_seconds": offset, **row} for row in gpu)
                try:
                    await asyncio.wait_for(finished.wait(), timeout=profile.poll_seconds)
                except TimeoutError:
                    pass

        observer = asyncio.create_task(observe())
        try:
            measured, elapsed, peak = await run_phase(client, options, profile, "measured", profile.requests)
        finally:
            finished.set()
            await observer
        records.extend(measured)
        after = await scrape(telemetry)
    metrics = summarize(measured, elapsed, peak, profile.requests)
    metrics["server"] = server_summary(before, after, [{k: v for k, v in s.items() if k != "offset_seconds"}
                                                        for s in server_samples])
    metrics["gpu"] = gpu_summary(gpu_samples)
    okay = all(row.status == "ok" for row in records) and metrics["successful"] == profile.requests
    return {"status": "ok" if okay else "failed", "runtime_version": version, "metrics": metrics,
            "server_counter_samples": {"before": before, "after": after}}, records, gpu_samples, server_samples


def write_csv(path: Path, rows: list[dict], fields: list[str]):
    with path.open("x", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def save_run(options: Options, profile: Profile, summary: dict, records: list, gpu: list, server: list,
             started_utc: str) -> Path:
    target = options.output / f"{options.profile}-{uuid4().hex[:12]}"
    target.mkdir(parents=True, exist_ok=False)
    manifest = options.model_dump(exclude={"endpoint", "config", "output"}) | {
        "profile_config": profile.model_dump(), "started_utc": started_utc, "client_platform": platform.platform(),
        "client_python": platform.python_version(), "request_generator": "synthetic-catalogue-v1",
        "config_sha256": sha256(profile.model_dump_json().encode()).hexdigest(),
        "input_sha256": input_fingerprint(profile, options.cold),
        "usage_source": "OpenAI-compatible streaming usage", "unavailable_values": "null (not_measured)",
    }
    for name, data in (("manifest", manifest), ("summary", summary),
                       ("telemetry", {"server": server, "gpu": gpu})):
        (target / f"{name}.json").write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    write_csv(target / "requests.csv", [row.model_dump() for row in records], list(RequestRecord.model_fields))
    write_csv(target / "gpu.csv", gpu, ["offset_seconds", "gpu_index", "gpu", "driver",
                                      "utilization_pct", "memory_used_mib", "memory_total_mib"])
    return target


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--endpoint", default="http://vllm:8000")
    parser.add_argument("--engine", choices=["vllm", "ollama"], default="vllm")
    parser.add_argument("--model", default="qwen2.5-0.5b-a1")
    parser.add_argument("--profile", required=True)
    parser.add_argument("--config", type=Path, default=CONFIG)
    parser.add_argument("--output", type=Path, default=Path("results/serving"))
    parser.add_argument("--git-sha")
    parser.add_argument("--image-digest")
    parser.add_argument("--model-revision")
    parser.add_argument("--server-max-seqs", type=int, help="Declared server scheduler cap for the manifest")
    parser.add_argument("--cold", action="store_true", help="Measure one request before warmup; start with fresh runtime")
    try:
        options = Options.model_validate(vars(parser.parse_args(argv)))
        profile = Profile.model_validate(json.loads(options.config.read_text(encoding="utf-8"))[options.profile])
    except (OSError, KeyError, ValueError, ValidationError):
        print(json.dumps({"status": "failed", "error": "invalid_configuration"}))
        return 2
    started_utc = datetime.now(timezone.utc).isoformat()
    result, records, gpu, server = asyncio.run(run(options, profile))
    try:
        target = save_run(options, profile, result, records, gpu, server, started_utc)
    except OSError:
        print(json.dumps({"status": "failed", "error": "artifact_write_failed"}))
        return 2
    print(json.dumps({"status": result["status"], "directory": target.name,
                      **({"error": result["error"]} if "error" in result else {})}))
    return 0 if result["status"] == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
