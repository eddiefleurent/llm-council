"""Mock transport tests; never use paid model calls."""

import json

import httpx
import pytest

from backend import openrouter


def _sse_response(*frames: dict, done: bool = True) -> httpx.Response:
    """Build an SSE body from chunk dicts, terminated by [DONE]."""
    payload = "".join(f"data: {json.dumps(frame)}\n\n" for frame in frames)
    if done:
        payload += "data: [DONE]\n\n"
    return httpx.Response(200, content=payload.encode("utf-8"))


@pytest.mark.parametrize("content", [None, "", "   "])
async def test_empty_provider_answer_is_error(monkeypatch, content):
    monkeypatch.setattr(openrouter, "_RETRY_WAIT", [0, 0, 0])
    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(
        lambda request: _sse_response(
            {"choices": [{"delta": {"content": content}, "finish_reason": "stop"}]}
        )
    )
    monkeypatch.setattr(
        openrouter.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=transport, **kwargs),
    )
    response = await openrouter.query_model("model", [{"role": "user", "content": "q"}])
    assert response.error_type == "empty_response"


async def test_empty_response_retries_then_succeeds(monkeypatch):
    real_client = httpx.AsyncClient
    calls = 0
    monkeypatch.setattr(openrouter, "_RETRY_WAIT", [0, 0, 0])

    def respond(request):
        nonlocal calls
        calls += 1
        content = " " if calls == 1 else "ok"
        return _sse_response(
            {"choices": [{"delta": {"content": content}, "finish_reason": "stop"}]}
        )

    monkeypatch.setattr(
        openrouter.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(respond), **kwargs),
    )
    events = []

    async def delta(chunk):
        events.append(chunk)

    async def reset():
        events.append("reset")

    result = await openrouter.query_model(
        "model", [{"role": "user", "content": "q"}], on_delta=delta, on_reset=reset
    )
    assert result["content"] == "ok"
    assert result["attempts"] == calls == 2
    assert events == [" ", "reset", "ok"]


@pytest.mark.parametrize("succeed", [True, False])
async def test_transport_error_retries_after_partial_stream(monkeypatch, succeed):
    real_client = httpx.AsyncClient
    calls = 0
    monkeypatch.setattr(openrouter, "_RETRY_WAIT", [0, 0, 0])

    class BrokenStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'data: {"choices":[{"delta":{"content":"partial"}}]}\n\n'
            raise httpx.RemoteProtocolError("connection lost")

    def respond(request):
        nonlocal calls
        calls += 1
        if succeed and calls == 2:
            return _sse_response(
                {"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}
            )
        return httpx.Response(200, stream=BrokenStream())

    monkeypatch.setattr(
        openrouter.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(respond), **kwargs),
    )
    events = []

    async def delta(chunk):
        events.append(chunk)

    async def reset():
        events.append("reset")

    result = await openrouter.query_model(
        "model", [{"role": "user", "content": "q"}], on_delta=delta, on_reset=reset
    )
    if succeed:
        assert result["content"] == "ok"
        assert calls == 2
        assert events == ["partial", "reset", "ok"]
    else:
        assert result.error_type == "network"
        assert result.message == "Network error while contacting OpenRouter."
        assert calls == openrouter._MAX_ATTEMPTS
        assert events == ["partial", "reset"] * (calls - 1) + ["partial"]


async def test_preserve_usage_citations_and_truncation(monkeypatch):
    real_client = httpx.AsyncClient

    def respond(request):
        body = json.loads(request.content)
        assert body["max_tokens"] == 128
        assert body["provider"]["require_parameters"] is True
        assert body["stream"] is True
        return _sse_response(
            {
                "id": "generation",
                "choices": [
                    {
                        "delta": {
                            "content": "answer",
                            "annotations": [{"url": "https://example.com"}],
                        },
                        "finish_reason": "length",
                    }
                ],
            },
            {"choices": [], "usage": {"cost": 0.01, "prompt_tokens": 12}},
        )

    monkeypatch.setattr(
        openrouter.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(respond), **kwargs),
    )
    result = await openrouter.query_model(
        "model",
        [{"role": "user", "content": "q"}],
        max_tokens=128,
        response_format={"type": "json_object"},
    )
    assert result["usage"]["cost"] == 0.01
    assert result["annotations"] == [{"url": "https://example.com"}]
    assert result["truncated"] is True
    assert result["attempts"] == 1
    assert result["generation_id"] == "generation"


async def test_stream_error_frame_retries_then_succeeds(monkeypatch):
    real_client = httpx.AsyncClient
    calls = []

    def respond(request):
        calls.append(request)
        if len(calls) == 1:
            return _sse_response(
                {"error": {"code": 503, "message": "provider overloaded"}}
            )
        return _sse_response(
            {"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}
        )

    monkeypatch.setattr(
        openrouter.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(respond), **kwargs),
    )
    result = await openrouter.query_model("model", [{"role": "user", "content": "q"}])
    assert result["content"] == "ok"
    assert result["attempts"] == 2
    assert len(calls) == 2


async def test_stream_skips_keepalives_and_malformed_frames(monkeypatch):
    real_client = httpx.AsyncClient
    body = (
        b": OPENROUTER PROCESSING\n\n"
        b"data: {not valid json\n\n"
        b'data: {"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}\n\n'
        b"data: [DONE]\n\n"
    )
    monkeypatch.setattr(
        openrouter.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(200, content=body)
            ),
            **kwargs,
        ),
    )
    result = await openrouter.query_model("model", [{"role": "user", "content": "q"}])
    assert result["content"] == "ok"


async def test_stream_ignores_secondary_choice_indices(monkeypatch):
    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(
        lambda request: _sse_response(
            {
                "choices": [
                    {"index": 0, "delta": {"content": "primary"}},
                    {"index": 1, "delta": {"content": "secondary"}},
                ]
            },
            {
                "choices": [
                    {
                        "index": 0,
                        "delta": {"content": " answer"},
                        "finish_reason": "stop",
                    },
                    {
                        "index": 1,
                        "delta": {"content": " ignored"},
                        "finish_reason": "stop",
                    },
                ]
            },
        )
    )
    monkeypatch.setattr(
        openrouter.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=transport, **kwargs),
    )
    result = await openrouter.query_model("model", [{"role": "user", "content": "q"}])
    assert result["content"] == "primary answer"


async def test_reasoning_details_merged_across_deltas(monkeypatch):
    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(
        lambda request: _sse_response(
            {
                "choices": [
                    {
                        "delta": {
                            "reasoning_details": [
                                {"type": "reasoning.text", "index": 0, "text": "part "}
                            ]
                        }
                    }
                ]
            },
            {
                "choices": [
                    {
                        "delta": {
                            "reasoning_details": [
                                {
                                    "type": "reasoning.text",
                                    "index": 0,
                                    "text": "two",
                                    "signature": "sig-1",
                                }
                            ],
                            "content": "done",
                        },
                        "finish_reason": "stop",
                    }
                ]
            },
        )
    )
    monkeypatch.setattr(
        openrouter.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=transport, **kwargs),
    )
    result = await openrouter.query_model("model", [{"role": "user", "content": "q"}])
    assert result["reasoning_details"][0]["text"] == "part two"
    assert result["reasoning_details"][0]["signature"] == "sig-1"


async def test_plain_json_error_body_retries_then_succeeds(monkeypatch):
    real_client = httpx.AsyncClient
    calls = []

    def respond(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(
                200,
                json={"error": {"code": 503, "message": "provider overloaded"}},
            )
        return _sse_response(
            {"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}
        )

    monkeypatch.setattr(
        openrouter.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(respond), **kwargs),
    )
    result = await openrouter.query_model("model", [{"role": "user", "content": "q"}])
    assert result["content"] == "ok"
    assert result["attempts"] == 2
    assert len(calls) == 2


async def test_plain_json_error_body_terminal_preserves_message(monkeypatch):
    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        openrouter.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(
                    200, json={"error": {"code": 404, "message": "model retired"}}
                )
            ),
            **kwargs,
        ),
    )
    result = await openrouter.query_model("model", [{"role": "user", "content": "q"}])
    assert result.error_type == "not_found"
    assert "model retired" in result.message


async def test_plain_json_completion_accepted(monkeypatch):
    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            200,
            json={
                "id": "generation",
                "usage": {"prompt_tokens": 3},
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": "classic answer"},
                    }
                ],
            },
        )
    )
    monkeypatch.setattr(
        openrouter.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=transport, **kwargs),
    )
    result = await openrouter.query_model("model", [{"role": "user", "content": "q"}])
    assert result["content"] == "classic answer"
    assert result["generation_id"] == "generation"


async def test_large_multiline_plain_json_completion(monkeypatch):
    real_client = httpx.AsyncClient
    content = "x" * 20000
    body = json.dumps(
        {"choices": [{"finish_reason": "stop", "message": {"content": content}}]},
        indent=2,
    )
    monkeypatch.setattr(
        openrouter.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(200, content=body)
            ),
            **kwargs,
        ),
    )
    result = await openrouter.query_model("model", [{"role": "user", "content": "q"}])
    assert result["content"] == content


@pytest.mark.parametrize("separator", [b"", b"\r\n"])
async def test_oversized_plain_json_is_rejected_before_reading_entire_body(
    monkeypatch, separator
):
    real_client = httpx.AsyncClient
    monkeypatch.setattr(openrouter, "_MAX_RAW_BODY_BYTES", 64)
    calls = 0

    class OversizedStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'{"first":"' + b"x" * 22 + b'",' + separator
            yield b'"second":"' + b"y" * 22 + b'",' + separator
            raise AssertionError("The client continued reading after the size limit")

    def respond(_request):
        nonlocal calls
        calls += 1
        return httpx.Response(200, stream=OversizedStream())

    monkeypatch.setattr(
        openrouter.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(respond), **kwargs),
    )
    result = await openrouter.query_model("model", [{"role": "user", "content": "q"}])
    assert result.error_type == "response_too_large"
    assert calls == 1


async def test_partial_stream_resets_before_retry_backoff(monkeypatch):
    real_client = httpx.AsyncClient
    events = []
    responses = iter(
        [
            _sse_response({"choices": [{"delta": {"content": "partial"}}]}, done=False),
            _sse_response({"choices": [{"delta": {"content": "answer"}}]}),
        ]
    )

    async def delta(chunk):
        events.append(chunk)

    async def reset():
        events.append("reset")

    async def retry_sleep(_delay):
        assert events == ["partial", "reset"]

    monkeypatch.setattr(openrouter.asyncio, "sleep", retry_sleep)
    monkeypatch.setattr(
        openrouter.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(
            transport=httpx.MockTransport(lambda _request: next(responses)),
            **kwargs,
        ),
    )
    result = await openrouter.query_model(
        "model", [{"role": "user", "content": "q"}], on_delta=delta, on_reset=reset
    )
    assert result["content"] == "answer"
    assert events == ["partial", "reset", "answer"]


async def test_incomplete_stream_retries_then_succeeds(monkeypatch):
    real_client = httpx.AsyncClient
    calls = []

    def respond(request):
        calls.append(request)
        if len(calls) == 1:
            # Stream cut mid-generation: deltas but no finish_reason/[DONE].
            return _sse_response(
                {"choices": [{"delta": {"content": "partial"}}]}, done=False
            )
        return _sse_response(
            {"choices": [{"delta": {"content": "full"}, "finish_reason": "stop"}]}
        )

    monkeypatch.setattr(
        openrouter.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(respond), **kwargs),
    )
    result = await openrouter.query_model("model", [{"role": "user", "content": "q"}])
    assert result["content"] == "full"
    assert result["attempts"] == 2


async def test_incomplete_stream_terminal_after_retries(monkeypatch):
    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        openrouter.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(
            transport=httpx.MockTransport(
                lambda request: _sse_response(
                    {"choices": [{"delta": {"content": "partial"}}]}, done=False
                )
            ),
            **kwargs,
        ),
    )
    result = await openrouter.query_model("model", [{"role": "user", "content": "q"}])
    assert result.error_type == "incomplete_stream"


async def test_context_limit_fails_before_network():
    result = await openrouter.query_model(
        "model", [{"role": "user", "content": "large input"}], context_limit=1
    )
    assert result.error_type == "context_limit"


async def test_total_deadline_bounds_retries(monkeypatch):
    import asyncio

    calls = []
    real_client = httpx.AsyncClient

    async def respond(request):
        calls.append(request)
        return httpx.Response(429)

    monkeypatch.setattr(
        openrouter.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(respond), **kwargs),
    )
    result = await openrouter.query_model(
        "model", [{"role": "user", "content": "q"}], timeout=0.02
    )
    assert result.error_type == "timeout"
    assert len(calls) == 1
    assert result.latency_seconds < 1
    await asyncio.sleep(0)


async def test_on_delta_streams_primary_nonempty_chunks_and_ignores_secondary(
    monkeypatch,
):
    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(
        lambda request: _sse_response(
            {
                "choices": [
                    {"index": 0, "delta": {"content": ""}},
                    {"index": 1, "delta": {"content": "ignored"}},
                ]
            },
            {
                "choices": [
                    {"index": 0, "delta": {"content": "Hello"}},
                    {"index": 1, "delta": {"content": " nope"}},
                ]
            },
            {"choices": [{"index": 0, "delta": {"content": None}}]},
            {
                "choices": [
                    {
                        "index": 0,
                        "delta": {"content": " world"},
                        "finish_reason": "stop",
                    }
                ]
            },
        )
    )
    monkeypatch.setattr(
        openrouter.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=transport, **kwargs),
    )
    deltas: list[str] = []

    async def collect(chunk: str) -> None:
        deltas.append(chunk)

    result = await openrouter.query_model(
        "model", [{"role": "user", "content": "q"}], on_delta=collect
    )
    assert result["content"] == "Hello world"
    assert deltas == ["Hello", " world"]


async def test_on_delta_fires_once_for_plain_json_fallback(monkeypatch):
    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            200,
            json={
                "id": "gen-json",
                "choices": [
                    {"finish_reason": "stop", "message": {"content": "fallback text"}}
                ],
            },
        )
    )
    monkeypatch.setattr(
        openrouter.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=transport, **kwargs),
    )
    deltas: list[str] = []

    async def collect(chunk: str) -> None:
        deltas.append(chunk)

    result = await openrouter.query_model(
        "model", [{"role": "user", "content": "q"}], on_delta=collect
    )
    assert result["content"] == "fallback text"
    assert deltas == ["fallback text"]


async def test_on_delta_retry_on_error_frame_returns_clean_content(monkeypatch):
    real_client = httpx.AsyncClient
    calls = []

    def respond(request):
        calls.append(request)
        if len(calls) == 1:
            return _sse_response({"error": {"code": 503, "message": "busy"}})
        return _sse_response(
            {"choices": [{"delta": {"content": "clean"}, "finish_reason": "stop"}]}
        )

    monkeypatch.setattr(
        openrouter.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(respond), **kwargs),
    )
    deltas: list[str] = []

    async def collect(chunk: str) -> None:
        deltas.append(chunk)

    result = await openrouter.query_model(
        "model", [{"role": "user", "content": "q"}], on_delta=collect
    )
    assert result["content"] == "clean"
    assert result["attempts"] == 2
    assert deltas == ["clean"]


async def test_partial_deltas_before_retry_triggers_on_reset(monkeypatch):
    real_client = httpx.AsyncClient
    calls = []
    monkeypatch.setattr(openrouter, "_RETRY_WAIT", [0, 0, 0])

    def respond(request):
        calls.append(request)
        if len(calls) == 1:
            return _sse_response(
                {"choices": [{"delta": {"content": "partial-1 "}}]},
                done=False,
            )
        return _sse_response(
            {"choices": [{"delta": {"content": "clean-2"}, "finish_reason": "stop"}]}
        )

    monkeypatch.setattr(
        openrouter.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(respond), **kwargs),
    )
    events: list[str] = []

    async def on_delta(chunk: str) -> None:
        events.append(f"delta:{chunk}")

    async def on_reset() -> None:
        events.append("reset")

    result = await openrouter.query_model(
        "model",
        [{"role": "user", "content": "q"}],
        on_delta=on_delta,
        on_reset=on_reset,
    )
    assert result["content"] == "clean-2"
    assert result["attempts"] == 2
    assert events == ["delta:partial-1 ", "reset", "delta:clean-2"]


async def test_on_delta_and_on_reset_exceptions_do_not_cause_model_query_error(
    monkeypatch,
):
    real_client = httpx.AsyncClient
    calls = []
    monkeypatch.setattr(openrouter, "_RETRY_WAIT", [0, 0, 0])

    def respond(request):
        calls.append(request)
        if len(calls) == 1:
            return _sse_response(
                {"choices": [{"delta": {"content": "broken"}}]},
                done=False,
            )
        return _sse_response(
            {"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}
        )

    monkeypatch.setattr(
        openrouter.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(respond), **kwargs),
    )

    async def bad_delta(_chunk: str) -> None:
        raise RuntimeError("sink write failed")

    async def bad_reset() -> None:
        raise RuntimeError("reset sink failed")

    result = await openrouter.query_model(
        "model",
        [{"role": "user", "content": "q"}],
        on_delta=bad_delta,
        on_reset=bad_reset,
    )
    assert isinstance(result, dict)
    assert result["content"] == "ok"


async def test_empty_response_length_retries_once_adaptively_then_fails_fast(
    monkeypatch,
):
    real_client = httpx.AsyncClient
    payloads: list[dict] = []
    monkeypatch.setattr(openrouter, "_RETRY_WAIT", [0, 0, 0])

    def respond(request):
        payloads.append(json.loads(request.content.decode("utf-8")))
        return _sse_response(
            {
                "choices": [
                    {"delta": {"reasoning": "deep thought"}, "finish_reason": "length"}
                ]
            }
        )

    monkeypatch.setattr(
        openrouter.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(respond), **kwargs),
    )

    result = await openrouter.query_model(
        "anthropic/claude-opus",
        [{"role": "user", "content": "q"}],
        max_tokens=8192,
        context_limit=100_000,
        reasoning={"effort": "medium"},
    )
    assert isinstance(result, openrouter.ModelQueryError)
    assert result.error_type == "empty_response"
    assert "exhausted max_tokens (16384)" in result.message
    # At most 2 attempts (initial + 1 adaptive retry), never 4 identical loops.
    assert len(payloads) == 2
    assert payloads[0]["max_tokens"] == 8192
    assert payloads[0]["reasoning"] == {"effort": "medium"}
    assert payloads[1]["max_tokens"] == 16384
    assert payloads[1]["reasoning"] == {"effort": "low"}


async def test_empty_response_length_recovers_on_adaptive_retry(monkeypatch):
    real_client = httpx.AsyncClient
    payloads: list[dict] = []
    monkeypatch.setattr(openrouter, "_RETRY_WAIT", [0, 0, 0])

    def respond(request):
        payloads.append(json.loads(request.content.decode("utf-8")))
        if len(payloads) == 1:
            return _sse_response(
                {
                    "choices": [
                        {"delta": {"reasoning": "thinking"}, "finish_reason": "length"}
                    ]
                }
            )
        return _sse_response(
            {"choices": [{"delta": {"content": "recovered"}, "finish_reason": "stop"}]}
        )

    monkeypatch.setattr(
        openrouter.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(respond), **kwargs),
    )

    result = await openrouter.query_model(
        "anthropic/claude-opus",
        [{"role": "user", "content": "q"}],
        max_tokens=8192,
        context_limit=100_000,
        reasoning={"effort": "medium"},
    )
    assert isinstance(result, dict)
    assert result["content"] == "recovered"
    assert result["attempts"] == 2
    assert payloads[1]["reasoning"] == {"effort": "low"}
    assert payloads[1]["max_tokens"] == 16384


async def test_http_400_with_reasoning_falls_back_without_reasoning(monkeypatch):
    real_client = httpx.AsyncClient
    payloads: list[dict] = []

    def respond(request):
        body = json.loads(request.content.decode("utf-8"))
        payloads.append(body)
        if "reasoning" in body:
            return httpx.Response(400, json={"error": {"message": "unsupported"}})
        return _sse_response(
            {"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}
        )

    monkeypatch.setattr(
        openrouter.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(respond), **kwargs),
    )

    result = await openrouter.query_model(
        "x-ai/grok",
        [{"role": "user", "content": "q"}],
        reasoning={"effort": "medium"},
    )
    assert isinstance(result, dict)
    assert result["content"] == "ok"
    assert len(payloads) == 2
    assert payloads[0]["reasoning"] == {"effort": "medium"}
    assert "reasoning" not in payloads[1]


async def test_deadline_timeout_reports_streaming_reasoning_and_last_failure(
    monkeypatch,
):
    import asyncio

    real_client = httpx.AsyncClient

    class ReasoningOnlyStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield (
                b'data: {"choices": [{"delta": {"reasoning": "still thinking"}}]}\n\n'
            )
            await asyncio.sleep(5)

    monkeypatch.setattr(
        openrouter.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(200, stream=ReasoningOnlyStream())
            ),
            **kwargs,
        ),
    )
    result = await openrouter.query_model(
        "x-ai/grok", [{"role": "user", "content": "q"}], timeout=0.05
    )
    assert isinstance(result, openrouter.ModelQueryError)
    assert result.error_type == "timeout"
    assert "while streaming reasoning" in result.message

    # Also verify deadline expiration after a retriable failure reports last_failure.
    monkeypatch.setattr(
        openrouter.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(
            transport=httpx.MockTransport(lambda request: httpx.Response(429)),
            **kwargs,
        ),
    )
    result2 = await openrouter.query_model(
        "x-ai/grok", [{"role": "user", "content": "q"}], timeout=0.05
    )
    assert isinstance(result2, openrouter.ModelQueryError)
    assert result2.error_type == "timeout"
    assert "Rate limit exceeded" in result2.message


async def test_adaptive_length_retry_respects_provider_max_completion_tokens(
    monkeypatch,
):
    real_client = httpx.AsyncClient
    monkeypatch.setattr(openrouter, "_RETRY_WAIT", [0, 0, 0])

    # Case 1: max_tokens is already at provider max_completion_tokens (8000),
    # so adaptive retry lowers effort to "low" without exceeding 8000.
    payloads: list[dict] = []

    def respond_effort_only(request):
        body = json.loads(request.content.decode("utf-8"))
        payloads.append(body)
        if len(payloads) == 1:
            return _sse_response(
                {
                    "choices": [
                        {"delta": {"reasoning": "thinking"}, "finish_reason": "length"}
                    ]
                }
            )
        return _sse_response(
            {"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}
        )

    monkeypatch.setattr(
        openrouter.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(
            transport=httpx.MockTransport(respond_effort_only), **kwargs
        ),
    )

    result = await openrouter.query_model(
        "anthropic/claude-opus",
        [{"role": "user", "content": "q"}],
        max_tokens=8000,
        context_limit=100_000,
        max_completion_tokens=8000,
        reasoning={"effort": "medium"},
    )
    assert isinstance(result, dict)
    assert result["content"] == "ok"
    assert len(payloads) == 2
    assert payloads[1]["max_tokens"] == 8000
    assert payloads[1]["reasoning"] == {"effort": "low"}

    # Case 2: already at max_completion_tokens AND effort="low" -> fail fast in 1 call.
    payloads2: list[dict] = []

    def respond_always_length(request):
        payloads2.append(json.loads(request.content.decode("utf-8")))
        return _sse_response(
            {
                "choices": [
                    {"delta": {"reasoning": "thinking"}, "finish_reason": "length"}
                ]
            }
        )

    monkeypatch.setattr(
        openrouter.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(
            transport=httpx.MockTransport(respond_always_length), **kwargs
        ),
    )

    result2 = await openrouter.query_model(
        "anthropic/claude-opus",
        [{"role": "user", "content": "q"}],
        max_tokens=8000,
        context_limit=100_000,
        max_completion_tokens=8000,
        reasoning={"effort": "low"},
    )
    assert isinstance(result2, openrouter.ModelQueryError)
    assert result2.error_type == "empty_response"
    assert len(payloads2) == 1


async def test_keepalive_only_stream_times_out_and_retries_to_success(monkeypatch):
    import asyncio

    real_client = httpx.AsyncClient
    monkeypatch.setattr(openrouter, "_RETRY_WAIT", [0, 0, 0])
    attempts = 0

    class KeepaliveOnlyStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            for _ in range(50):
                yield b": OPENROUTER PROCESSING\n\n"
                await asyncio.sleep(0.015)

    def respond(request):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(200, stream=KeepaliveOnlyStream())
        return _sse_response(
            {"choices": [{"delta": {"content": "recovered"}, "finish_reason": "stop"}]}
        )

    monkeypatch.setattr(
        openrouter.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(respond), **kwargs),
    )

    result = await openrouter.query_model(
        "~x-ai/grok-latest",
        [{"role": "user", "content": "q"}],
        timeout=2.0,
        stall_timeout=5.0,
        first_token_timeout=0.05,
    )
    assert isinstance(result, dict)
    assert result["content"] == "recovered"
    assert result["attempts"] == 2
    assert result["latency_seconds"] < 1.0


async def test_configured_first_token_timeout_shorter_than_stall_timeout_is_honored(
    monkeypatch,
):
    import asyncio

    real_client = httpx.AsyncClient
    monkeypatch.setattr(openrouter, "_RETRY_WAIT", [0, 0, 0])
    monkeypatch.setattr(openrouter, "OPENROUTER_FIRST_TOKEN_TIMEOUT", 0.05)
    attempts = 0

    class KeepaliveOnlyStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            for _ in range(50):
                yield b": OPENROUTER PROCESSING\n\n"
                await asyncio.sleep(0.015)

    def respond(request):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(200, stream=KeepaliveOnlyStream())
        return _sse_response(
            {"choices": [{"delta": {"content": "fast-retry"}, "finish_reason": "stop"}]}
        )

    monkeypatch.setattr(
        openrouter.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(respond), **kwargs),
    )

    result = await openrouter.query_model(
        "~x-ai/grok-latest",
        [{"role": "user", "content": "q"}],
        timeout=2.0,
        stall_timeout=5.0,
    )
    assert isinstance(result, dict)
    assert result["content"] == "fast-retry"
    assert result["attempts"] == 2
    assert result["latency_seconds"] < 1.0


async def test_midstream_keepalive_stall_triggers_on_reset_and_retries(monkeypatch):
    import asyncio

    real_client = httpx.AsyncClient
    monkeypatch.setattr(openrouter, "_RETRY_WAIT", [0, 0, 0])
    attempts = 0

    class MidstreamStallStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'data: {"choices": [{"delta": {"content": "partial"}}]}\n\n'
            for _ in range(50):
                yield b": OPENROUTER PROCESSING\n\n"
                await asyncio.sleep(0.015)

    def respond(request):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(200, stream=MidstreamStallStream())
        return _sse_response(
            {"choices": [{"delta": {"content": "fresh"}, "finish_reason": "stop"}]}
        )

    monkeypatch.setattr(
        openrouter.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(respond), **kwargs),
    )

    events: list[str] = []

    async def on_delta(chunk: str) -> None:
        events.append(f"delta:{chunk}")

    async def on_reset() -> None:
        events.append("reset")

    result = await openrouter.query_model(
        "~x-ai/grok-latest",
        [{"role": "user", "content": "q"}],
        timeout=2.0,
        stall_timeout=0.05,
        on_delta=on_delta,
        on_reset=on_reset,
    )
    assert isinstance(result, dict)
    assert result["content"] == "fresh"
    assert events == ["delta:partial", "reset", "delta:fresh"]


async def test_slow_progressing_reasoning_stream_survives_past_stall_timeout(
    monkeypatch,
):
    import asyncio

    real_client = httpx.AsyncClient

    class SlowProgressStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            for idx in range(5):
                yield (
                    f'data: {{"choices": [{{"delta": {{"reasoning": "step {idx}"}}}}]}}\n\n'
                ).encode()
                await asyncio.sleep(0.02)
            yield b'data: {"choices": [{"delta": {"content": "done"}, "finish_reason": "stop"}]}\n\n'
            yield b"data: [DONE]\n\n"

    monkeypatch.setattr(
        openrouter.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(200, stream=SlowProgressStream())
            ),
            **kwargs,
        ),
    )

    result = await openrouter.query_model(
        "~x-ai/grok-latest",
        [{"role": "user", "content": "q"}],
        timeout=2.0,
        stall_timeout=0.06,
    )
    assert isinstance(result, dict)
    assert result["content"] == "done"
    assert result["attempts"] == 1
