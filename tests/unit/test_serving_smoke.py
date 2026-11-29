import json
import subprocess

import httpx
import pytest

from evaluation import serving_smoke as smoke


def test_vllm_smoke_checks_health_model_structured_completion_and_metrics():
    requests = []

    def respond(request):
        path = request.url.path
        requests.append(path)
        if path == "/version":
            return httpx.Response(200, json={"version": "0.8.5"})
        if path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": smoke.MODEL_ID}]})
        if path == "/v1/chat/completions":
            body = json.loads(request.content)
            assert body["messages"] == smoke.MESSAGES
            assert body["max_tokens"] == 64 and body["seed"] == 42
            assert body["response_format"] == {"type": "json_object"}
            return httpx.Response(200, json={
                "choices": [{"finish_reason": "stop", "message": {"content": '{"status":"ready"}'}}],
                "usage": {"prompt_tokens": 50, "completion_tokens": 7},
            })
        return httpx.Response(200)

    with httpx.Client(base_url="http://localhost", transport=httpx.MockTransport(respond)) as client:
        result = smoke.probe(smoke.Options(engine="vllm"), client)

    assert result["status"] == "ready" and result["metrics_http"] == 200
    assert result["input_tokens"] == 50 and result["output_tokens"] == 7
    assert requests == ["/health", "/version", "/v1/models", "/v1/chat/completions", "/health", "/metrics"]


def test_ollama_smoke_blocks_remote_model_alias_before_generating():
    def respond(request):
        if request.url.path == "/api/version":
            return httpx.Response(200, json={"version": "0.0.0"})
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "remote-alias"}]})
        assert request.url.path == "/api/show"
        return httpx.Response(200, json={"remote_host": "configured-remotely"})

    with httpx.Client(base_url="http://localhost", transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(smoke.SmokeError) as error:
            smoke.probe(smoke.Options(engine="ollama", ollama_model="remote-alias"), client)
    assert error.value.code == "cloud_model_blocked"


@pytest.mark.parametrize(("oom_killed", "log", "code"), [
    ("true", "", "container_oom"),
    ("false", "CUDA out of memory", "runtime_memory_exhausted"),
    ("false", "engine initialization failed", "runtime_not_ready"),
])
def test_startup_failure_classifies_without_emitting_server_logs(monkeypatch, tmp_path, oom_killed, log, code):
    outputs = iter(("container-id", oom_killed, log))

    def run(command, root, timeout):
        return subprocess.CompletedProcess(command, 0, stdout=next(outputs), stderr="")

    monkeypatch.setattr(smoke, "docker_call", run)
    assert smoke.startup_failure(["compose"], ["docker"], tmp_path, "") == code
