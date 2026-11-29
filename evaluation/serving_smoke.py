"""Run a single synthetic local serving request and emit bounded JSON evidence."""

import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import time
from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict, ValidationError


MODEL_ID = "qwen2.5-0.5b-a1"
MODEL_HASH = "fdf756fa7fcbe7404d5c60e26bff1a0c8b8aa1f72ced49e7dd0210fe288fb7fe"
CONTEXT = 2048
OUTPUT_LIMIT = 64
SEED = 42
MESSAGES = [
    {"role": "system", "content": 'Output only a JSON object with the key "status".'},
    {"role": "user", "content": 'The system is ready. Return {"status":"ready"}.'},
]


class Options(BaseModel):
    engine: Literal["vllm", "ollama"]
    ollama_model: str | None = None
    docker_context: str | None = None
    probe: bool = False


class ExpectedReply(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: Literal["ready"]


class SmokeError(Exception):
    def __init__(self, stage: str, code: str, *, http_status: int | None = None):
        self.stage = stage
        self.code = code
        self.http_status = http_status


def get_json(client, path, stage):
    response = client.get(path)
    if response.is_error:
        raise SmokeError(stage, "http_error", http_status=response.status_code)
    return response.json()


def probe(options: Options, client: httpx.Client) -> dict:
    vllm = options.engine == "vllm"
    model = MODEL_ID if vllm else options.ollama_model
    stage = "health"
    try:
        path = "/health" if vllm else "/api/version"
        health = client.get(path)
        if health.status_code != 200:
            raise SmokeError(stage, "http_error", http_status=health.status_code)
        stage = "version"
        version = (get_json(client, "/version", stage) if vllm else health.json())["version"]
        if vllm and version != "0.8.5":
            raise SmokeError(stage, "unexpected_runtime_version")
        stage = "models"
        models = get_json(client, "/v1/models", stage)["data"]
        if model not in {item["id"] for item in models}:
            raise SmokeError(stage, "model_not_available")
        if not vllm:
            stage = "local_model"
            show = client.post("/api/show", json={"model": model})
            if show.status_code != 200:
                raise SmokeError(stage, "http_error", http_status=show.status_code)
            info = show.json()
            if info.get("remote_host") or info.get("remote_model"):
                raise SmokeError(stage, "cloud_model_blocked")
        stage = "completion"
        request = dict(model=model, messages=MESSAGES, stream=False)
        if vllm:
            request.update(temperature=0, top_p=1, seed=SEED, max_tokens=OUTPUT_LIMIT,
                           response_format={"type": "json_object"})
        else:
            request.update(format="json", keep_alive=0, options=dict(temperature=0, top_p=1, seed=SEED,
                           num_ctx=CONTEXT, num_predict=OUTPUT_LIMIT))
        started = time.monotonic()
        response = client.post("/v1/chat/completions" if vllm else "/api/chat", json=request)
        elapsed = time.monotonic() - started
        if response.status_code != 200:
            raise SmokeError(stage, "http_error", http_status=response.status_code)
        payload = response.json()
        choice = payload["choices"][0] if vllm else payload
        if (choice.get("finish_reason" if vllm else "done_reason") != "stop"
                or (not vllm and choice.get("done") is not True)
                or choice["message"].get("tool_calls") or choice["message"].get("refusal")):
            raise SmokeError(stage, "incomplete_response")
        result = ExpectedReply.model_validate_json(choice["message"]["content"])
        usage = payload.get("usage", {}) if vllm else payload
        input_tokens = usage.get("prompt_tokens" if vllm else "prompt_eval_count")
        output_tokens = usage.get("completion_tokens" if vllm else "eval_count")
        if output_tokens is not None and not 1 <= output_tokens <= OUTPUT_LIMIT:
            raise SmokeError(stage, "invalid_output_token_count")
        stage = "health_after"
        health_after = client.get(path)
        if health_after.status_code != 200:
            raise SmokeError(stage, "http_error", http_status=health_after.status_code)
        metrics_status = None
        if vllm:
            stage = "metrics"
            with client.stream("GET", "/metrics") as metrics:
                metrics_status = metrics.status_code
                if metrics_status not in {200, 404}:
                    raise SmokeError(stage, "http_error", http_status=metrics_status)
        return {"runtime_version": version, "model": model, "status": result.status,
                "health_http": health.status_code, "health_after_http": health_after.status_code,
                "models_http": 200, "completion_http": response.status_code, "metrics_http": metrics_status,
                "input_tokens": input_tokens, "output_tokens": output_tokens,
                "context_limit": CONTEXT, "output_limit": OUTPUT_LIMIT, "seed": SEED,
                "client_seconds": round(elapsed, 4)}
    except httpx.TimeoutException as exc:
        raise SmokeError(stage, "http_timeout") from exc
    except httpx.RequestError as exc:
        raise SmokeError(stage, "runtime_unreachable") from exc
    except ValidationError as exc:
        raise SmokeError(stage, "invalid_structured_response") from exc
    except (KeyError, IndexError, TypeError, ValueError, AttributeError) as exc:
        raise SmokeError(stage, "invalid_response_contract") from exc


def docker_call(command, root, timeout, *, stdin=None):
    try:
        return subprocess.run(command, cwd=root, input=stdin, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SmokeError("docker", "command_unavailable_or_timed_out") from exc


def startup_failure(compose, docker, root, output):
    container = docker_call([*compose, "ps", "-a", "-q", "vllm"], root, 15).stdout.strip()
    if container:
        state = docker_call([*docker, "inspect", "--format", "{{.State.OOMKilled}}", container], root, 15)
        if state.stdout.strip() == "true":
            return "container_oom"
        logs = docker_call([*compose, "logs", "--no-color", "--tail", "100", "vllm"], root, 15)
        output += logs.stdout + logs.stderr
    output = output.casefold()
    if any(message in output for message in (
        "out of memory", "no available memory for the cache blocks", "less than desired gpu memory utilization",
        "larger than the maximum number of tokens that can be stored in kv cache",
    )):
        return "runtime_memory_exhausted"
    if "cannot find the file specified" in output or "cannot connect to the docker daemon" in output:
        return "docker_unreachable"
    if "no such image" in output or "image not found" in output:
        return "image_not_available"
    return "runtime_not_ready"


def run_vllm(options: Options) -> dict:
    source = Path(__file__).resolve()
    root = source.parents[1]
    model = root / "models" / "a1-qwen2.5-0.5b-instruct"
    required = ("config.json", "tokenizer.json", "tokenizer_config.json", "model.safetensors")
    if any(not (model / name).is_file() for name in required):
        raise SmokeError("preflight", "model_files_missing")
    try:
        with (model / "model.safetensors").open("rb") as weights:
            if hashlib.file_digest(weights, "sha256").hexdigest() != MODEL_HASH:
                raise SmokeError("preflight", "model_checksum_mismatch")
    except OSError as exc:
        raise SmokeError("preflight", "model_files_unreadable") from exc
    docker = ["docker"]
    if options.docker_context:
        docker.extend(["--context", options.docker_context])
    compose = [*docker, "compose", "-f", "docker-compose.yml", "-f", "docker-compose.serving.yml",
               "--profile", "serving"]
    started = time.monotonic()
    startup = docker_call([*compose, "up", "-d", "--wait", "--wait-timeout", "180", "--no-deps", "vllm"],
                          root, 210)
    if startup.returncode:
        raise SmokeError("startup", startup_failure(compose, docker, root, startup.stdout + startup.stderr))
    readiness_seconds = round(time.monotonic() - started, 4)
    result = docker_call([*compose, "exec", "-T", "vllm", "python3", "-", "--probe"],
                         root, 90, stdin=source.read_text(encoding="utf-8"))
    try:
        report = json.loads(result.stdout)
    except ValueError as exc:
        raise SmokeError("probe", "probe_result_unavailable") from exc
    if result.returncode:
        raise SmokeError(report["stage"], report["code"], http_status=report.get("http_status"))
    return report | {"readiness_seconds": readiness_seconds}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engine", choices=("vllm", "ollama"), default="vllm")
    parser.add_argument("--ollama-model", help="Name of an already installed local model")
    parser.add_argument("--docker-context")
    parser.add_argument("--probe", action="store_true", help=argparse.SUPPRESS)
    options = Options.model_validate(vars(parser.parse_args(argv)))
    if options.engine == "ollama" and (not options.ollama_model
            or options.ollama_model.lower().endswith((":cloud", "-cloud"))):
        parser.error("Ollama requires an installed, non-cloud --ollama-model")
    try:
        if options.engine == "vllm" and not options.probe:
            report = run_vllm(options)
        else:
            url = "http://127.0.0.1:8000" if options.engine == "vllm" else "http://127.0.0.1:11434"
            with httpx.Client(base_url=url, timeout=httpx.Timeout(60, connect=3), trust_env=False) as client:
                report = probe(options, client)
        print(json.dumps({"engine": options.engine, "ok": True, **report}))
        return 0
    except SmokeError as exc:
        print(json.dumps({"engine": options.engine, "ok": False, "stage": exc.stage,
                          "code": exc.code, "http_status": exc.http_status}))
        return 1


if __name__ == "__main__":
    sys.exit(main())
