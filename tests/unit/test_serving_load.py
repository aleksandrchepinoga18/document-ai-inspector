import asyncio
import json

import httpx
import pytest
from pydantic import ValidationError

from evaluation.serving_load import CONFIG, Options, Profile, make_messages, measure_request, run_phase, summarize
from evaluation.serving_telemetry import parse_gpu, parse_metrics, server_summary


def config(tmp_path, **overrides):
    options = Options(endpoint="http://vllm:8000", engine="vllm", model="qwen-a2",
                      profile="unit", config=CONFIG, output=tmp_path)
    values = dict(requests=4, concurrency=2, warmup=0, prompt_rows=8, max_output_tokens=2, prefix="shared")
    return options, Profile(**(values | overrides))


def event(payload):
    return "data: " + json.dumps(payload) + "\n\n"


def stream(done=True, usage=True):
    body = event({"choices": [{"delta": {"role": "assistant"}}]})
    for text in ("amber", " sample"):
        body += event({"choices": [{"delta": {"content": text}}]})
    body += event({"choices": [{"delta": {}, "finish_reason": "length"}]})
    if usage:
        body += event({"choices": [], "usage": {"prompt_tokens": 15, "completion_tokens": 2}})
    return body + ("data: [DONE]\n\n" if done else "")


@pytest.mark.parametrize("done,usage,status", [(True, True, "ok"), (True, False, "ok"), (False, True, "error")])
def test_sse_stream_keeps_actual_token_usage_and_requires_completion(tmp_path, done, usage, status):
    options, profile = config(tmp_path)

    def response(request):
        body = json.loads(request.content)
        assert body["stream_options"] == {"include_usage": True}
        assert body["seed"] == 42 and body["temperature"] == 0
        return httpx.Response(200, text=stream(done, usage))

    async def check():
        async with httpx.AsyncClient(base_url=options.endpoint, transport=httpx.MockTransport(response)) as client:
            return await measure_request(client, options, profile, "measured", 0)

    row = asyncio.run(check())
    assert row.status == status and row.content_events == 2
    assert row.ttft_seconds is not None and row.ttft_seconds <= row.e2e_seconds
    assert row.prompt_tokens == (15 if usage else None)
    assert (row.tpot_seconds is not None) == (done and usage)
    if not done:
        assert row.error == "incomplete_stream"
    if done and not usage:
        assert summarize([row], 1, 1, 1)["output_tokens_per_second"] is None


def test_closed_loop_concurrency_and_oom_stops_new_requests(tmp_path):
    options, profile = config(tmp_path)

    async def check():
        both_started = asyncio.Event()
        active = 0
        calls = 0

        async def response(request):
            nonlocal active, calls
            calls += 1
            index = calls
            active += 1
            if active == 2:
                both_started.set()
            await asyncio.wait_for(both_started.wait(), 1)
            active -= 1
            if index == 1:
                return httpx.Response(503, text="CUDA out of memory")
            await asyncio.sleep(0.01)
            return httpx.Response(200, text=stream())

        async with httpx.AsyncClient(base_url=options.endpoint, transport=httpx.MockTransport(response)) as client:
            rows, elapsed, peak = await run_phase(client, options, profile, "measured", 4)
        return calls, summarize(rows, elapsed, peak, 4)

    calls, result = asyncio.run(check())
    assert calls == 2 and result["max_in_flight"] == 2
    assert result["successful"] == 1 and result["not_started"] == 2
    assert result["errors"] == {"oom": 1}


def test_deadline_covers_the_stream_body(tmp_path):
    options, profile = config(tmp_path, timeout_seconds=0.1)

    class DelayedStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            await asyncio.sleep(1)
            yield b"data: [DONE]\n\n"

    async def check():
        transport = httpx.MockTransport(lambda r: httpx.Response(200, stream=DelayedStream()))
        async with httpx.AsyncClient(base_url=options.endpoint, transport=transport) as client:
            return await measure_request(client, options, profile, "measured", 0)

    row = asyncio.run(check())
    assert row.http_status == 200 and row.error == "timeout" and row.ttft_seconds is None


def test_prompt_prefix_modes_and_loopback_scope(tmp_path):
    options, shared = config(tmp_path)
    _, unique = config(tmp_path, prefix="unique")
    assert make_messages(shared, 0)[1]["content"].splitlines()[0] == make_messages(shared, 1)[1]["content"].splitlines()[0]
    assert make_messages(unique, 0) == make_messages(unique, 0)
    assert make_messages(unique, 0)[1]["content"].splitlines()[0] != make_messages(unique, 1)[1]["content"].splitlines()[0]
    with pytest.raises(ValidationError):
        Options.model_validate(options.model_dump() | {"endpoint": "http://example.org:8000"})


def test_server_histogram_delta_and_gpu_missing_values():
    before = parse_metrics('vllm:request_queue_time_seconds_sum{model_name="qwen"} 1\n'
                           'vllm:request_queue_time_seconds_count{model_name="qwen"} 3\n'
                           'vllm:prefix_cache_queries_total{model_name="qwen"} 8')
    after = parse_metrics('vllm:request_queue_time_seconds_sum{model_name="qwen"} 3\n'
                          'vllm:request_queue_time_seconds_count{model_name="qwen"} 7\n'
                          'vllm:prefix_cache_queries_total{model_name="qwen"} 2')
    result = server_summary(before, after, [{"num_requests_running": 1}, {"num_requests_running": 4}])
    assert result["histograms"]["queue"] == {"observations": 4, "mean_seconds": 0.5}
    assert result["counter_deltas"]["prefix_cache_queries_total"] is None
    assert result["sampled_gauge_peaks"]["num_requests_running"] == 4
    assert parse_gpu("0, NVIDIA RTX, 566.07, [N/A], 2084, 4096")[0]["utilization_pct"] is None
