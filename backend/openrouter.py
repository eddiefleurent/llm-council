"""OpenRouter API client for making LLM requests."""

import asyncio
import json
import logging
import math
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import httpx

from .config import (
    OPENROUTER_API_KEY,
    OPENROUTER_API_URL,
    OPENROUTER_CALL_TIMEOUT,
    OPENROUTER_FIRST_TOKEN_TIMEOUT,
    OPENROUTER_STALL_TIMEOUT,
)

logger = logging.getLogger(__name__)

# Retry config for transient provider and transport failures.
_MAX_ATTEMPTS = 4  # 1 initial + 3 retries
_RETRY_WAIT = [1, 2, 4]  # seconds between attempts
_RETRIABLE_STATUS_CODES = {429, 500, 502, 503, 504}
_MAX_RAW_BODY_BYTES = 2 * 1024 * 1024
_MAX_ADAPTIVE_MAX_TOKENS = 32768
_LINE_BREAK = re.compile(rb"[\r\n]")


class _ResponseTooLargeError(ValueError):
    pass


async def _iter_response_lines(response: httpx.Response) -> AsyncIterator[bytes]:
    """Frame SSE or JSON incrementally, limiting an unterminated line as it arrives."""
    pending = bytearray()
    async for chunk in response.aiter_bytes():
        start = 0
        for separator in _LINE_BREAK.finditer(chunk):
            end = separator.start()
            if len(pending) + end - start > _MAX_RAW_BODY_BYTES:
                raise _ResponseTooLargeError
            pending.extend(memoryview(chunk)[start:end])
            yield bytes(pending)
            pending.clear()
            start = separator.end()
        if len(pending) + len(chunk) - start > _MAX_RAW_BODY_BYTES:
            raise _ResponseTooLargeError
        pending.extend(memoryview(chunk)[start:])
    if pending:
        yield bytes(pending)


@dataclass
class ModelQueryError:
    """Structured error information from a failed model query."""

    error_type: str
    message: str
    status_code: int | None = None
    model: str | None = None
    latency_seconds: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "error_type": self.error_type,
            "message": self.message,
            "status_code": self.status_code,
            "model": self.model,
            "latency_seconds": self.latency_seconds,
        }


def _classify_provider_error(err: Any) -> tuple[str, int, str]:
    """Map a provider error object to (error_type, code, message)."""
    if not isinstance(err, dict):
        err = {"message": str(err)}
    try:
        err_code = int(err.get("code", 500))
    except TypeError, ValueError:
        err_code = 500
    err_msg = err.get("message", "Unknown provider error")
    if err_code == 401:
        error_type = "auth"
    elif err_code == 402:
        error_type = "payment"
    elif err_code == 404:
        error_type = "not_found"
    elif err_code == 429:
        error_type = "rate_limit"
    else:
        error_type = "server"
    return error_type, err_code, err_msg


async def _query_model(
    model: str,
    messages: list[dict[str, str]],
    timeout: float = OPENROUTER_CALL_TIMEOUT,
    *,
    stall_timeout: float = OPENROUTER_STALL_TIMEOUT,
    first_token_timeout: float | None = None,
    max_tokens: int = 4096,
    response_format: dict | None = None,
    context_limit: int = 32000,
    max_completion_tokens: int | None = None,
    reasoning: dict[str, Any] | None = None,
    on_delta: Callable[[str], Awaitable[None]] | None = None,
    on_reset: Callable[[], Awaitable[None]] | None = None,
    _tracker: dict[str, Any] | None = None,
) -> dict[str, Any] | ModelQueryError:
    """
    Query a single model via OpenRouter API.

    The response is streamed so that a slow-but-progressing generation is
    distinguished from a stalled connection: ``stall_timeout`` bounds how long
    one attempt may receive no data at all (provider keep-alive frames count as
    data), while ``timeout`` bounds the whole call across retries.

    Args:
        model: OpenRouter model identifier (e.g., "openai/gpt-4o")
        messages: List of message dicts with 'role' and 'content'
        timeout: Total call deadline in seconds across all attempts
        stall_timeout: Per-attempt idle limit in seconds
        on_delta: Optional async callback invoked with non-empty primary-choice
            content chunks as they arrive
        on_reset: Optional async callback invoked before retrying after a delta

    Returns:
        Response dict with 'content' and optional 'reasoning_details',
        or ModelQueryError if the request failed
    """
    started = time.monotonic()
    # UTF-8-aware token estimate aligned with context budgeting.
    estimated_tokens = sum(
        max(1, math.ceil(len(m["content"].encode("utf-8")) / 3.5)) + 8 for m in messages
    )
    if estimated_tokens + max_tokens > context_limit:
        return ModelQueryError(
            "context_limit", "Input exceeds the configured context budget.", model=model
        )
    headers = {
        "Authorization": f"Bearer {OPENROUTER_API_KEY}",
        "Content-Type": "application/json",
    }

    tracker = (
        _tracker
        if _tracker is not None
        else {
            "attempt": 0,
            "last_failure": None,
            "saw_reasoning": False,
            "saw_content": False,
            "saw_keepalive": False,
        }
    )
    first_progress_limit = (
        first_token_timeout
        if first_token_timeout is not None
        else (
            max(stall_timeout, OPENROUTER_FIRST_TOKEN_TIMEOUT)
            if stall_timeout >= OPENROUTER_STALL_TIMEOUT
            else stall_timeout
        )
    )

    async def _safe_on_delta(chunk: str) -> None:
        if on_delta is None:
            return
        try:
            await on_delta(chunk)
        except Exception:
            logger.exception("[%s] on_delta callback failed", model)

    async def _safe_on_reset() -> None:
        if on_reset is None:
            return
        try:
            await on_reset()
        except Exception:
            logger.exception("[%s] on_reset callback failed", model)

    emitted_delta = False
    current_max_tokens = max_tokens
    current_reasoning = dict(reasoning) if reasoning is not None else None
    length_retry_used = False
    reasoning_fallback_used = False

    async def _wait_before_retry(attempt: int) -> None:
        nonlocal emitted_delta
        if emitted_delta:
            emitted_delta = False
            await _safe_on_reset()
        await asyncio.sleep(_RETRY_WAIT[attempt])

    for attempt in range(_MAX_ATTEMPTS):
        tracker["attempt"] = attempt + 1
        tracker["saw_reasoning"] = False
        tracker["saw_content"] = False
        tracker["saw_keepalive"] = False
        remaining = timeout - (time.monotonic() - started)
        if remaining <= 0:
            raise TimeoutError
        stall = min(stall_timeout, max(0.1, remaining))
        request_timeout = httpx.Timeout(
            connect=min(15.0, stall),
            read=stall,
            write=min(30.0, stall),
            pool=stall,
        )
        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "max_tokens": current_max_tokens,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if response_format is not None:
            payload["response_format"] = response_format
            payload["provider"] = {"require_parameters": True}
        if current_reasoning is not None:
            payload["reasoning"] = current_reasoning

        try:
            async with (
                httpx.AsyncClient(timeout=request_timeout) as client,
                client.stream(
                    "POST", OPENROUTER_API_URL, headers=headers, json=payload
                ) as response,
            ):
                # Defensive fallback if an endpoint rejects the unified reasoning param.
                if (
                    response.status_code == 400
                    and current_reasoning is not None
                    and not reasoning_fallback_used
                    and attempt < _MAX_ATTEMPTS - 1
                ):
                    logger.warning(
                        "[%s] HTTP 400 with reasoning=%s; retrying without reasoning parameter",
                        model,
                        current_reasoning,
                    )
                    current_reasoning = None
                    reasoning_fallback_used = True
                    continue
                # Non-retriable errors — return immediately
                if response.status_code == 401:
                    return ModelQueryError(
                        error_type="auth",
                        message="Invalid API key. Please check your OPENROUTER_API_KEY.",
                        status_code=401,
                        model=model,
                    )
                if response.status_code == 402:
                    return ModelQueryError(
                        error_type="payment",
                        message="Payment required. Please add credits to your OpenRouter account.",
                        status_code=402,
                        model=model,
                    )
                if response.status_code == 404:
                    return ModelQueryError(
                        error_type="not_found",
                        message=f'Model "{model}" not found on OpenRouter.',
                        status_code=404,
                        model=model,
                    )

                # Retriable errors (429, 5xx)
                if response.status_code in _RETRIABLE_STATUS_CODES:
                    error_type = (
                        "rate_limit" if response.status_code == 429 else "server"
                    )
                    message_text = (
                        "Rate limit exceeded."
                        if response.status_code == 429
                        else f"OpenRouter server error (HTTP {response.status_code})."
                    )
                    if attempt < _MAX_ATTEMPTS - 1:
                        tracker["last_failure"] = message_text.rstrip(".")
                        wait = _RETRY_WAIT[attempt]
                        logger.warning(
                            "[%s] %s (attempt %d/%d), retrying in %ds...",
                            model,
                            message_text,
                            attempt + 1,
                            _MAX_ATTEMPTS,
                            wait,
                        )
                        await asyncio.sleep(wait)
                        continue
                    return ModelQueryError(
                        error_type=error_type,
                        message=f"{message_text} All {_MAX_ATTEMPTS} attempts failed.",
                        status_code=response.status_code,
                        model=model,
                    )

                response.raise_for_status()

                content_parts: list[str] = []
                reasoning_parts: list[str] = []
                reasoning_details: dict[Any, dict[str, Any]] = {}
                annotations: list[Any] = []
                finish_reason: str | None = None
                usage: dict[str, Any] = {}
                generation_id: str | None = None
                provider_error: Any = None
                saw_data = False
                saw_done = False
                saw_progress = False
                saw_keepalive = False
                last_progress = time.monotonic()
                # Upstream failures can arrive as a plain JSON body instead of
                # SSE frames; keep non-data lines for classification.
                raw_body = bytearray()

                line_iter = _iter_response_lines(response)
                while True:
                    progress_limit = (
                        stall_timeout if saw_progress else first_progress_limit
                    )
                    progress_remaining = progress_limit - (
                        time.monotonic() - last_progress
                    )
                    if progress_remaining <= 0:
                        raise httpx.ReadTimeout(
                            "no model output received (keep-alives only)"
                            if saw_keepalive and not saw_progress
                            else "stream stalled without model progress"
                        )
                    try:
                        async with asyncio.timeout(progress_remaining):
                            line = await anext(line_iter)
                    except StopAsyncIteration:
                        break
                    except TimeoutError as exc:
                        raise httpx.ReadTimeout(
                            "no model output received (keep-alives only)"
                            if saw_keepalive and not saw_progress
                            else "stream stalled without model progress"
                        ) from exc

                    line = line.strip()
                    # Blank separators and SSE comments (e.g.
                    # ": OPENROUTER PROCESSING" keep-alives) carry no model
                    # output and must not reset the progress timer.
                    if not line:
                        continue
                    if line.startswith(b":"):
                        saw_keepalive = True
                        tracker["saw_keepalive"] = True
                        continue
                    if not line.startswith(b"data:"):
                        if not saw_data and not line.startswith(
                            (b"event:", b"id:", b"retry:")
                        ):
                            if (
                                len(raw_body) + bool(raw_body) + len(line)
                                > _MAX_RAW_BODY_BYTES
                            ):
                                raise _ResponseTooLargeError
                            if raw_body:
                                raw_body.extend(b"\n")
                            raw_body.extend(line)
                            saw_progress = True
                            last_progress = time.monotonic()
                        continue
                    saw_data = True
                    data_str = line.removeprefix(b"data:").strip()
                    if data_str == b"[DONE]":
                        saw_progress = True
                        last_progress = time.monotonic()
                        saw_done = True
                        break
                    try:
                        chunk = json.loads(data_str)
                    except json.JSONDecodeError, UnicodeDecodeError:
                        logger.warning("[%s] Skipping unparseable stream chunk", model)
                        continue
                    if not isinstance(chunk, dict):
                        continue
                    # OpenRouter can emit an error frame mid-stream when the
                    # underlying provider fails.
                    if "error" in chunk:
                        saw_progress = True
                        last_progress = time.monotonic()
                        provider_error = chunk["error"]
                        break
                    generation_id = chunk.get("id") or generation_id
                    if chunk.get("usage"):
                        usage.update(chunk["usage"])
                    for choice in chunk.get("choices") or []:
                        if choice.get("index", 0) != 0:
                            continue
                        delta = choice.get("delta") or {}
                        chunk_content = delta.get("content")
                        if chunk_content:
                            saw_progress = True
                            last_progress = time.monotonic()
                            tracker["saw_content"] = True
                            content_parts.append(chunk_content)
                            if on_delta is not None:
                                emitted_delta = True
                                await _safe_on_delta(chunk_content)
                        if delta.get("reasoning"):
                            saw_progress = True
                            last_progress = time.monotonic()
                            tracker["saw_reasoning"] = True
                            reasoning_parts.append(delta["reasoning"])
                        for detail in delta.get("reasoning_details") or []:
                            saw_progress = True
                            last_progress = time.monotonic()
                            tracker["saw_reasoning"] = True
                            idx = detail.get("index", len(reasoning_details))
                            if idx in reasoning_details:
                                merged = reasoning_details[idx]
                                for key, value in detail.items():
                                    if key == "text":
                                        merged["text"] = (merged.get("text") or "") + (
                                            value or ""
                                        )
                                    else:
                                        merged[key] = value
                            else:
                                reasoning_details[idx] = dict(detail)
                        if delta.get("annotations"):
                            saw_progress = True
                            last_progress = time.monotonic()
                            annotations.extend(delta["annotations"])
                        if choice.get("finish_reason"):
                            saw_progress = True
                            last_progress = time.monotonic()
                            finish_reason = choice["finish_reason"]

                if provider_error is None and not saw_data and raw_body:
                    # The whole body was a classic JSON response rather than
                    # SSE frames.
                    try:
                        parsed = json.loads(raw_body)
                    except json.JSONDecodeError, UnicodeDecodeError:
                        parsed = None
                    if isinstance(parsed, dict) and "error" in parsed:
                        provider_error = parsed["error"]
                    elif isinstance(parsed, dict) and parsed.get("choices"):
                        # Provider ignored streaming and returned a complete
                        # JSON completion; use its message as the payload.
                        message = parsed["choices"][0].get("message") or {}
                        msg_content = message.get("content")
                        if msg_content:
                            content_parts.append(msg_content)
                            if on_delta is not None and msg_content.strip():
                                emitted_delta = True
                                await _safe_on_delta(msg_content)
                        if message.get("reasoning"):
                            reasoning_parts.append(message["reasoning"])
                        for detail in message.get("reasoning_details") or []:
                            reasoning_details.setdefault(
                                detail.get("index", len(reasoning_details)),
                                dict(detail),
                            )
                        annotations.extend(message.get("annotations") or [])
                        finish_reason = parsed["choices"][0].get("finish_reason")
                        generation_id = parsed.get("id") or generation_id
                        if parsed.get("usage"):
                            usage.update(parsed["usage"])

                if provider_error is not None:
                    error_type, err_code, err_msg = _classify_provider_error(
                        provider_error
                    )
                    # Retry on retriable codes
                    if (
                        err_code in _RETRIABLE_STATUS_CODES
                        and attempt < _MAX_ATTEMPTS - 1
                    ):
                        tracker["last_failure"] = (
                            f"provider error {err_code}: {err_msg}"
                        )
                        wait = _RETRY_WAIT[attempt]
                        logger.warning(
                            "[%s] Provider error %s: %s (attempt %d/%d), retrying in %ds...",
                            model,
                            err_code,
                            err_msg,
                            attempt + 1,
                            _MAX_ATTEMPTS,
                            wait,
                        )
                        await _wait_before_retry(attempt)
                        continue
                    return ModelQueryError(
                        error_type=error_type,
                        message=f"Provider error: {err_msg}",
                        status_code=err_code,
                        model=model,
                    )

                if finish_reason is None and not saw_done:
                    # The stream ended without a completion signal (no
                    # finish_reason, no [DONE]) — accumulated content may be
                    # truncated mid-generation and must not be accepted.
                    if attempt < _MAX_ATTEMPTS - 1:
                        tracker["last_failure"] = "stream ended before completion"
                        wait = _RETRY_WAIT[attempt]
                        logger.warning(
                            "[%s] Stream ended before completion (attempt %d/%d), retrying in %ds...",
                            model,
                            attempt + 1,
                            _MAX_ATTEMPTS,
                            wait,
                        )
                        await _wait_before_retry(attempt)
                        continue
                    return ModelQueryError(
                        error_type="incomplete_stream",
                        message=f"Stream ended before the response completed. All {_MAX_ATTEMPTS} attempts failed.",
                        model=model,
                    )

                content = "".join(content_parts)
                if not content.strip():
                    if finish_reason == "length":
                        tracker["last_failure"] = (
                            "empty response with finish_reason=length "
                            f"at max_tokens={current_max_tokens}"
                        )
                        # Token-budget exhaustion (typically reasoning consuming all
                        # max_tokens). Never blindly repeat the same call; allow at
                        # most one adaptive retry with lower reasoning effort and/or
                        # higher max_tokens when headroom exists.
                        if not length_retry_used and attempt < _MAX_ATTEMPTS - 1:
                            next_reasoning = current_reasoning
                            if current_reasoning is not None and current_reasoning.get(
                                "effort"
                            ) not in (None, "low"):
                                next_reasoning = {**current_reasoning, "effort": "low"}
                            headroom = max(0, context_limit - estimated_tokens)
                            ceiling = min(headroom, _MAX_ADAPTIVE_MAX_TOKENS)
                            if (
                                isinstance(max_completion_tokens, int)
                                and max_completion_tokens > 0
                            ):
                                ceiling = min(ceiling, max_completion_tokens)
                            bumped_max = min(current_max_tokens * 2, ceiling)
                            changed = (
                                next_reasoning != current_reasoning
                                or bumped_max > current_max_tokens
                            )
                            if changed:
                                length_retry_used = True
                                current_reasoning = next_reasoning
                                if bumped_max > current_max_tokens:
                                    current_max_tokens = bumped_max
                                logger.warning(
                                    "[%s] Empty response with finish_reason=length "
                                    "(attempt %d/%d); retrying once with "
                                    "max_tokens=%d, reasoning=%s",
                                    model,
                                    attempt + 1,
                                    _MAX_ATTEMPTS,
                                    current_max_tokens,
                                    current_reasoning,
                                )
                                await _wait_before_retry(attempt)
                                continue
                        return ModelQueryError(
                            "empty_response",
                            f"Model exhausted max_tokens ({current_max_tokens}) "
                            "before producing usable text.",
                            model=model,
                        )
                    tracker["last_failure"] = (
                        f"empty response (finish_reason={finish_reason})"
                    )
                    if attempt < _MAX_ATTEMPTS - 1:
                        wait = _RETRY_WAIT[attempt]
                        logger.warning(
                            "[%s] Empty response (finish_reason=%s, attempt %d/%d), retrying in %ds...",
                            model,
                            finish_reason,
                            attempt + 1,
                            _MAX_ATTEMPTS,
                            wait,
                        )
                        await _wait_before_retry(attempt)
                        continue
                    return ModelQueryError(
                        "empty_response",
                        "Provider returned no usable text.",
                        model=model,
                    )
                return {
                    "content": content,
                    "reasoning": "".join(reasoning_parts) or None,
                    "reasoning_details": list(reasoning_details.values()) or None,
                    "annotations": annotations,
                    "usage": usage,
                    "generation_id": generation_id,
                    "finish_reason": finish_reason,
                    "truncated": finish_reason == "length",
                    "latency_seconds": round(time.monotonic() - started, 3),
                    "attempts": attempt + 1,
                }

        except httpx.TimeoutException as exc:
            detail = str(exc).strip() or "stream stall/timeout"
            if attempt < _MAX_ATTEMPTS - 1:
                tracker["last_failure"] = detail
                wait = _RETRY_WAIT[attempt]
                logger.warning(
                    "[%s] Timeout (%s, attempt %d/%d), retrying in %ds...",
                    model,
                    detail,
                    attempt + 1,
                    _MAX_ATTEMPTS,
                    wait,
                )
                await _wait_before_retry(attempt)
                continue
            return ModelQueryError(
                error_type="timeout",
                message=f"Request timed out on all {_MAX_ATTEMPTS} attempts ({detail}).",
                model=model,
            )
        except httpx.TransportError as e:
            if attempt < _MAX_ATTEMPTS - 1:
                tracker["last_failure"] = f"network error ({type(e).__name__})"
                wait = _RETRY_WAIT[attempt]
                logger.warning(
                    "[%s] Network error: %s (attempt %d/%d), retrying in %ds...",
                    model,
                    e,
                    attempt + 1,
                    _MAX_ATTEMPTS,
                    wait,
                )
                await _wait_before_retry(attempt)
                continue
            logger.warning(
                "[%s] Network attempts exhausted (%s)", model, type(e).__name__
            )
            return ModelQueryError(
                "network", "Network error while contacting OpenRouter.", model=model
            )
        except _ResponseTooLargeError:
            return ModelQueryError(
                "response_too_large",
                "Provider response exceeded the size limit.",
                model=model,
            )
        except httpx.HTTPStatusError as e:
            return ModelQueryError(
                error_type="unknown",
                message=f"HTTP error: {e}",
                status_code=e.response.status_code if e.response else None,
                model=model,
            )
        except Exception as e:
            logger.exception("Error querying model %s", model)
            return ModelQueryError(error_type="unknown", message=str(e), model=model)

    # Should never reach here
    return ModelQueryError(
        error_type="unknown", message="Unexpected retry loop exit.", model=model
    )


async def query_model(
    model: str,
    messages: list[dict[str, str]],
    timeout: float = OPENROUTER_CALL_TIMEOUT,
    *,
    max_completion_tokens: int | None = None,
    reasoning: dict[str, Any] | None = None,
    on_delta: Callable[[str], Awaitable[None]] | None = None,
    on_reset: Callable[[], Awaitable[None]] | None = None,
    **kwargs: Any,
) -> dict[str, Any] | ModelQueryError:
    """Bound all attempts and retry waits by one total call deadline."""
    started = time.monotonic()
    tracker: dict[str, Any] = {
        "attempt": 0,
        "last_failure": None,
        "saw_reasoning": False,
        "saw_content": False,
        "saw_keepalive": False,
    }
    try:
        async with asyncio.timeout(timeout):
            result = await _query_model(
                model,
                messages,
                timeout,
                max_completion_tokens=max_completion_tokens,
                reasoning=reasoning,
                on_delta=on_delta,
                on_reset=on_reset,
                _tracker=tracker,
                **kwargs,
            )
    except TimeoutError:
        if tracker["last_failure"]:
            message = (
                f"Model call deadline exceeded ({tracker['last_failure']}; "
                f"attempt {tracker['attempt']}/{_MAX_ATTEMPTS})"
            )
        elif tracker["saw_reasoning"] and not tracker["saw_content"]:
            message = "Model call deadline exceeded while streaming reasoning"
        elif tracker["saw_keepalive"] and not tracker["saw_content"]:
            message = "Model call deadline exceeded (no model output; keep-alives only)"
        else:
            message = "Model call deadline exceeded"
        result = ModelQueryError("timeout", message, model=model)
    if isinstance(result, ModelQueryError):
        result.latency_seconds = round(time.monotonic() - started, 3)
    return result


async def query_models_parallel(
    models: list[str], messages: list[dict[str, str]], **kwargs: Any
) -> dict[str, dict[str, Any] | ModelQueryError]:
    """
    Query multiple models in parallel.

    Args:
        models: List of OpenRouter model identifiers
        messages: List of message dicts to send to each model

    Returns:
        Dict mapping model identifier to response dict or ModelQueryError
    """
    import asyncio

    # Create tasks for all models
    tasks = [query_model(model, messages, **kwargs) for model in models]

    # Wait for all to complete
    responses = await asyncio.gather(*tasks)

    # Map models to their responses
    return dict(zip(models, responses, strict=False))


def is_error(response: dict[str, Any] | ModelQueryError | None) -> bool:
    """Check if a response is an error."""
    return isinstance(response, ModelQueryError) or response is None
