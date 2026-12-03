"""3-stage (+ optional debate rebuttal) LLM Council deliberation engine."""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import sys
import time
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable
from typing import Any

from ..config import (
    COUNCIL_DEADLINE_SECONDS,
    DEFAULT_CHAIRMAN_MODEL,
    OPENROUTER_CALL_TIMEOUT,
    OPENROUTER_REASONING_EFFORT,
    get_council_config,
    get_effective_models,
)
from ..context import estimate_tokens
from ..models import (
    ModelInfo,
    get_available_models,
    get_cached_catalog,
    model_supports_reasoning,
)
from ..openrouter import ModelQueryError, query_model
from ..reviews import (
    PROMPT_VERSION,
    REBUTTAL_POLICY,
    REVIEW_POLICY,
    STAGE1_POLICY,
    SYNTHESIS_POLICY,
    candidate_payload,
    parse_review,
    review_schema,
)

logger = logging.getLogger(__name__)

STAGE2_RUBRIC = """- Correctness/Factuality (weight 40%): Is the response accurate and free of clear errors?
- Completeness (weight 25%): Does it cover key parts of the question and constraints?
- Reasoning quality (weight 20%): Is the logic coherent, non-contradictory, and well-justified?
- Practical usefulness (weight 10%): Is it actionable and specific enough for the user?
- Safety/uncertainty handling (weight 5%): Does it avoid overclaiming and call out uncertainty when needed?"""

STAGE1_MAX_TOKENS = 8192
STAGE1_REASONING_MAX_TOKENS = 16384
STAGE2_MAX_TOKENS = 8192
STAGE3_MAX_TOKENS = 12288
STAGE3_REASONING_MAX_TOKENS = 16384
REBUTTAL_MAX_TOKENS = 2048
REBUTTAL_REASONING_MAX_TOKENS = 4096


def _resolve_max_tokens(
    default_max: int,
    messages: list[dict[str, str]],
    context_limit: int,
    *,
    max_completion_tokens: int | None = None,
) -> int:
    """Adapt max_tokens when a model's context or provider completion limit is tight."""
    cap = default_max
    if isinstance(max_completion_tokens, int) and max_completion_tokens > 0:
        cap = min(cap, max_completion_tokens)
    if context_limit <= 0:
        return cap
    estimated_input = sum(estimate_tokens(m.get("content", "")) for m in messages)
    available = context_limit - estimated_input
    if available <= 0:
        return cap
    return min(cap, available)


def _reasoning_config(
    info: ModelInfo | None, *, stage_effort: str | None = None
) -> dict[str, Any] | None:
    """Return OpenRouter reasoning payload for reasoning-capable models, or None."""
    if OPENROUTER_REASONING_EFFORT == "off" or not model_supports_reasoning(info):
        return None
    return {"effort": stage_effort or OPENROUTER_REASONING_EFFORT}


def _combine_token_caps(*caps: int | None) -> int | None:
    """Return the tightest positive integer cap, or None if none apply."""
    positive = [c for c in caps if isinstance(c, int) and c > 0]
    return min(positive) if positive else None


def _downstream_stage_output_cap(
    downstream_min_ctx: int,
    messages: list[dict[str, str]],
    *,
    num_candidates: int,
    num_reviewers: int,
) -> int:
    """Bound per-candidate/per-review output so downstream reviews and synthesis fit."""
    conv_tokens = sum(estimate_tokens(m.get("content", "")) for m in messages)
    framing_and_synthesis = 2048 + min(STAGE3_MAX_TOKENS, downstream_min_ctx // 4)
    available = max(0, downstream_min_ctx - conv_tokens - framing_and_synthesis)
    slots = max(1, num_candidates + num_reviewers)
    return max(1024, available // slots)


def _normalize_council_models(council_models: list[str] | None) -> list[str]:
    """Resolve council models from input or configured defaults."""
    if council_models is None:
        council_models = get_council_config().get("council_models", [])
    if not isinstance(council_models, list):
        return list(get_council_config().get("council_models", []))
    return [
        model for model in council_models if isinstance(model, str) and model.strip()
    ]


def _normalize_chairman_model(chairman_model: str | None) -> str:
    """Resolve chairman model from input or configuration."""
    if chairman_model is None:
        chairman_model = get_council_config().get("chairman_model")
    if isinstance(chairman_model, str) and chairman_model.strip():
        return chairman_model
    return DEFAULT_CHAIRMAN_MODEL


def _index_to_alpha_label(index: int) -> str:
    """Convert zero-based index to spreadsheet-style alpha labels (A..Z, AA..)."""
    if index < 0:
        raise ValueError("index must be non-negative")

    label = []
    current = index
    while True:
        current, remainder = divmod(current, 26)
        label.append(chr(65 + remainder))
        if current == 0:
            break
        current -= 1
    return "".join(reversed(label))


async def _get_model_catalog() -> dict[str, ModelInfo]:
    try:
        return (await _resolve_dep("get_available_models")()).models_by_id
    except Exception:
        return {}


async def model_context_limit(
    model: str, *, catalog: dict[str, ModelInfo] | None = None
) -> int:
    resolved_catalog = (
        catalog if catalog is not None else await _resolve_dep("_get_model_catalog")()
    )
    info = resolved_catalog.get(model.removesuffix(":online"))
    return info.context_length if info and info.context_length > 0 else 32000


async def stage1_collect_responses(
    messages: list[dict[str, str]],
    council_models: list[str] | None = None,
    *,
    catalog: dict[str, ModelInfo] | None = None,
    on_event: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    max_output_tokens: int | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """
    Stage 1: Collect individual responses from all council models.

    Args:
        messages: Full message history including current query
        council_models: Optional list of model IDs to use (defaults to configured council)
        catalog: Optional pre-fetched model catalog
        on_event: Optional async callback for per-model completion/error events

    Returns:
        Tuple of (successful responses list, errors list) in deterministic model order
    """
    council_models = _normalize_council_models(council_models)

    print(
        f"[Stage 1] Querying {len(council_models)} council models: {', '.join(council_models)}"
    )

    resolved_catalog = (
        catalog if catalog is not None else await _resolve_dep("_get_model_catalog")()
    )

    stage1_messages = (
        messages
        if messages and messages[0].get("role") == "system"
        else [{"role": "system", "content": STAGE1_POLICY}, *messages]
    )

    query_fn = _resolve_dep("query_model")

    async def collect(
        idx: int, model: str
    ) -> tuple[int, str, dict[str, Any] | ModelQueryError]:
        info = resolved_catalog.get(model.removesuffix(":online"))
        is_reasoning = model_supports_reasoning(info)
        limit = await model_context_limit(model, catalog=resolved_catalog)
        default_max = STAGE1_REASONING_MAX_TOKENS if is_reasoning else STAGE1_MAX_TOKENS
        effective_cap = _combine_token_caps(
            getattr(info, "max_completion_tokens", None), max_output_tokens
        )
        max_tokens = _resolve_max_tokens(
            default_max,
            stage1_messages,
            limit,
            max_completion_tokens=effective_cap,
        )
        query_kwargs: dict[str, Any] = {
            "max_tokens": max_tokens,
            "context_limit": limit,
        }
        if effective_cap is not None:
            query_kwargs["max_completion_tokens"] = effective_cap
        reasoning = _reasoning_config(info)
        if reasoning is not None:
            query_kwargs["reasoning"] = reasoning
        response = await query_fn(
            model,
            stage1_messages,
            **query_kwargs,
        )
        return idx, model, response

    ordered_results: list[dict[str, Any] | None] = [None] * len(council_models)
    ordered_errors: list[dict[str, Any] | None] = [None] * len(council_models)

    tasks = [
        asyncio.create_task(collect(idx, model))
        for idx, model in enumerate(council_models)
    ]
    try:
        for completed in asyncio.as_completed(tasks):
            idx, model, response = await completed
            if isinstance(response, ModelQueryError):
                error_dict = response.to_dict()
                ordered_errors[idx] = error_dict
                if on_event is not None:
                    await on_event({"type": "stage1_model_error", "error": error_dict})
            elif isinstance(response, dict):
                result_dict = {
                    **response,
                    "model": model,
                    "response": response.get("content", ""),
                }
                ordered_results[idx] = result_dict
                if on_event is not None:
                    await on_event(
                        {"type": "stage1_model_complete", "data": result_dict}
                    )
            else:
                error_dict = {
                    "error_type": "unknown",
                    "message": "Unknown error occurred",
                    "model": model,
                }
                ordered_errors[idx] = error_dict
                if on_event is not None:
                    await on_event({"type": "stage1_model_error", "error": error_dict})
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    stage1_results = [r for r in ordered_results if r is not None]
    stage1_errors = [e for e in ordered_errors if e is not None]

    print(
        f"[Stage 1] Results: {len(stage1_results)} successful, {len(stage1_errors)} failed"
    )
    if stage1_errors:
        for error in stage1_errors:
            print(
                f"  ✗ {error.get('model', 'unknown')}: {error.get('error_type', 'unknown')} - {error.get('message', '')}"
            )

    return stage1_results, stage1_errors


async def stage2_collect_rankings(
    user_query: str,
    stage1_results: list[dict[str, Any]],
    council_models: list[str] | None = None,
    *,
    context: list[dict[str, str]] | None = None,
    catalog: dict[str, ModelInfo] | None = None,
    review_timeout: float | None = None,
    on_event: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    max_output_tokens: int | None = None,
) -> tuple[list[dict[str, Any]], dict[str, str], list[dict[str, Any]]]:
    """Collect readable evaluations and complete, required rankings."""
    models = _normalize_council_models(council_models)
    labels = [
        f"Response {_index_to_alpha_label(i)}" for i in range(len(stage1_results))
    ]
    mapping = dict(zip(labels, [r["model"] for r in stage1_results], strict=True))
    schema = review_schema(labels)
    prompt = (
        "Candidate answers:\n"
        + candidate_payload(stage1_results, labels)
        + "\nAllowed labels: "
        + json.dumps(labels)
        + "\nOutput schema: "
        + json.dumps(schema["json_schema"]["schema"])
    )
    messages = [
        {"role": "system", "content": REVIEW_POLICY},
        *(context or [{"role": "user", "content": user_query}]),
        {"role": "user", "content": prompt},
    ]
    resolved_catalog = (
        catalog if catalog is not None else await _resolve_dep("_get_model_catalog")()
    )

    label_set = set(labels)
    retry_messages = [
        *messages,
        {
            "role": "user",
            "content": (
                "Your previous response was not a single valid JSON object matching "
                "the required schema. Return ONLY one JSON object with 'evaluation' "
                "(nonblank string) and 'final_ranking' (every allowed label exactly "
                "once), with no duplicate objects, placeholders, or extra text."
            ),
        },
    ]

    budget = (
        _resolve_dep("OPENROUTER_CALL_TIMEOUT")
        if review_timeout is None
        else review_timeout
    )
    query_fn = _resolve_dep("query_model")

    async def review(
        idx: int, model: str
    ) -> tuple[int, dict[str, Any] | None, dict[str, Any] | None]:
        info = resolved_catalog.get(model.removesuffix(":online"))
        supported = (
            info is not None and "structured_outputs" in info.supported_parameters
        )
        limit = await model_context_limit(model, catalog=resolved_catalog)
        effective_cap = _combine_token_caps(
            getattr(info, "max_completion_tokens", None), max_output_tokens
        )
        max_tokens = _resolve_max_tokens(
            STAGE2_MAX_TOKENS,
            messages,
            limit,
            max_completion_tokens=effective_cap,
        )
        reasoning = _reasoning_config(info, stage_effort="low")
        deadline = time.monotonic() + budget
        query_kwargs: dict[str, Any] = {
            "timeout": budget,
            "max_tokens": max_tokens,
            "response_format": schema if supported else None,
            "context_limit": limit,
        }
        if effective_cap is not None:
            query_kwargs["max_completion_tokens"] = effective_cap
        if reasoning is not None:
            query_kwargs["reasoning"] = reasoning
        response = await query_fn(
            model,
            messages,
            **query_kwargs,
        )
        if isinstance(response, ModelQueryError):
            return idx, None, response.to_dict()

        for attempt_idx in range(2):
            try:
                parsed = parse_review(response["content"], label_set)
                return (
                    idx,
                    {
                        **response,
                        "model": model,
                        "ranking": response["content"],
                        "parsed_ranking": parsed.final_ranking,
                        "review": parsed.model_dump(),
                    },
                    None,
                )
            except ValueError, TypeError, KeyError:
                if attempt_idx == 1:
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                retry_max_tokens = _resolve_max_tokens(
                    STAGE2_MAX_TOKENS,
                    retry_messages,
                    limit,
                    max_completion_tokens=effective_cap,
                )
                retry_kwargs: dict[str, Any] = {
                    "timeout": remaining,
                    "max_tokens": retry_max_tokens,
                    "response_format": None,
                    "context_limit": limit,
                }
                if effective_cap is not None:
                    retry_kwargs["max_completion_tokens"] = effective_cap
                if reasoning is not None:
                    retry_kwargs["reasoning"] = reasoning
                try:
                    async with asyncio.timeout(remaining):
                        retry_response = await query_fn(
                            model,
                            retry_messages,
                            **retry_kwargs,
                        )
                except TimeoutError:
                    break
                if isinstance(retry_response, ModelQueryError):
                    break
                response = retry_response

        return (
            idx,
            None,
            {
                "error_type": "parse_failure",
                "model": model,
                "message": "Invalid structured review",
                "raw_text": response.get("content"),
                "usage": response.get("usage", {}),
                "latency_seconds": response.get("latency_seconds"),
            },
        )

    ordered_results: list[dict[str, Any] | None] = [None] * len(models)
    ordered_errors: list[dict[str, Any] | None] = [None] * len(models)

    tasks = [asyncio.create_task(review(idx, m)) for idx, m in enumerate(models)]
    try:
        for completed in asyncio.as_completed(tasks):
            idx, result, error = await completed
            if result is not None:
                ordered_results[idx] = result
                if on_event is not None:
                    await on_event({"type": "stage2_model_complete", "data": result})
            elif error is not None:
                ordered_errors[idx] = error
                if on_event is not None:
                    await on_event({"type": "stage2_model_error", "error": error})
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    results = [r for r in ordered_results if r is not None]
    errors = [e for e in ordered_errors if e is not None]
    return results, mapping, errors


async def stage2_rebuttal(
    user_query: str,
    stage1_results: list[dict[str, Any]],
    stage2_results: list[dict[str, Any]],
    label_to_model: dict[str, str],
    candidate_labels: list[str],
    *,
    context: list[dict[str, str]] | None = None,
    catalog: dict[str, ModelInfo] | None = None,
    rebuttal_timeout: float | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Run one bounded rebuttal pass for top disagreeing candidates."""
    resolved_catalog = (
        catalog if catalog is not None else await _resolve_dep("_get_model_catalog")()
    )

    model_to_result = {r["model"]: r for r in stage1_results}
    anonymized_reviews = [
        {
            "reviewer": f"Reviewer {idx + 1}",
            "evaluation": r.get("review", {}).get("evaluation", ""),
            "final_ranking": r.get("parsed_ranking", []),
        }
        for idx, r in enumerate(stage2_results)
    ]

    budget = (
        _resolve_dep("OPENROUTER_CALL_TIMEOUT")
        if rebuttal_timeout is None
        else rebuttal_timeout
    )
    query_fn = _resolve_dep("query_model")

    async def rebut(
        label: str,
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        raw_model = label_to_model[label]
        base_model = raw_model.removesuffix(":online")
        candidate = model_to_result.get(raw_model) or model_to_result.get(base_model)
        original_answer = candidate.get("response", "") if candidate else ""
        prompt = (
            f"Your original answer ({label}):\n"
            + original_answer
            + "\n\nAnonymized peer reviews:\n"
            + json.dumps(anonymized_reviews, ensure_ascii=False)
            + "\n\nProvide a concise rebuttal addressing material criticisms, "
            "correcting any verified errors, or conceding valid points."
        )
        messages = [
            {"role": "system", "content": REBUTTAL_POLICY},
            *(context or [{"role": "user", "content": user_query}]),
            {"role": "user", "content": prompt},
        ]
        info = resolved_catalog.get(base_model)
        is_reasoning = model_supports_reasoning(info)
        limit = await model_context_limit(base_model, catalog=resolved_catalog)
        default_max = (
            REBUTTAL_REASONING_MAX_TOKENS if is_reasoning else REBUTTAL_MAX_TOKENS
        )
        provider_cap = _combine_token_caps(getattr(info, "max_completion_tokens", None))
        max_tokens = _resolve_max_tokens(
            default_max,
            messages,
            limit,
            max_completion_tokens=provider_cap,
        )
        rebut_kwargs: dict[str, Any] = {
            "timeout": budget,
            "max_tokens": max_tokens,
            "context_limit": limit,
        }
        if provider_cap is not None:
            rebut_kwargs["max_completion_tokens"] = provider_cap
        reasoning = _reasoning_config(info, stage_effort="low")
        if reasoning is not None:
            rebut_kwargs["reasoning"] = reasoning
        response = await query_fn(
            base_model,
            messages,
            **rebut_kwargs,
        )
        if isinstance(response, ModelQueryError):
            return None, response.to_dict()
        if not isinstance(response, dict):
            return None, {
                "error_type": "unknown",
                "message": "Unknown error occurred",
                "model": base_model,
            }
        return (
            {
                **response,
                "label": label,
                "model": base_model,
                "rebuttal": response.get("content", ""),
            },
            None,
        )

    outcomes = await asyncio.gather(*(rebut(label) for label in candidate_labels))
    rebuttals: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for item, err in outcomes:
        if item is not None:
            rebuttals.append(item)
        elif err is not None:
            errors.append(err)
    return rebuttals, errors


def _format_anonymous_ranking_summary(
    aggregate_rankings: list[dict[str, Any]],
    tournament_rankings: list[dict[str, Any]],
    label_to_model: dict[str, str],
) -> str:
    """Format quantitative ranking signals using anonymous candidate labels."""
    if not aggregate_rankings and not tournament_rankings:
        return ""
    model_to_label = {model: label for label, model in label_to_model.items()}
    parts = [
        "\nRanking consensus signals (by anonymous label; weigh by evidence, not vote count):"
    ]
    if aggregate_rankings:
        agg_items = []
        for idx, item in enumerate(aggregate_rankings, start=1):
            label = model_to_label.get(item.get("model", ""), item.get("model", ""))
            agg_items.append(
                f"{idx}. {label} (avg_rank={item['average_rank']}, votes={item['rankings_count']})"
            )
        parts.append("Aggregate rankings: " + "; ".join(agg_items))
    if tournament_rankings:
        tourn_items = []
        for idx, item in enumerate(tournament_rankings, start=1):
            label = model_to_label.get(item.get("model", ""), item.get("model", ""))
            tourn_items.append(
                f"{idx}. {label} (win_pct={item['win_percentage']}, "
                f"wins={item['wins']}, losses={item['losses']}, ties={item['ties']})"
            )
        parts.append("Tournament rankings: " + "; ".join(tourn_items))
    return "\n".join(parts)


async def stage3_synthesize_final(
    user_query: str,
    stage1_results: list[dict[str, Any]],
    stage2_results: list[dict[str, Any]],
    label_to_model: dict[str, str],
    aggregate_rankings: list[dict[str, Any]],
    tournament_rankings: list[dict[str, Any]],
    chairman_model: str | None = None,
    *,
    context: list[dict[str, str]] | None = None,
    catalog: dict[str, ModelInfo] | None = None,
    rebuttals: list[dict[str, Any]] | None = None,
    on_event: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Synthesize from anonymous candidates, reviews, ranking signals, and rebuttals."""
    chairman_model = _normalize_chairman_model(chairman_model)
    labels = list(label_to_model)
    reviews = [
        r.get("review", {"final_ranking": r.get("parsed_ranking", [])})
        for r in stage2_results
    ]
    ranking_summary = _format_anonymous_ranking_summary(
        aggregate_rankings, tournament_rankings, label_to_model
    )
    prompt = (
        "Candidate answers:\n"
        + candidate_payload(stage1_results, labels)
        + "\nIndependent reviews (may be incomplete):\n"
        + json.dumps(reviews, ensure_ascii=False)
        + ranking_summary
    )
    if rebuttals:
        anonymized_rebuttals = [
            {"label": r["label"], "rebuttal": r["rebuttal"]} for r in rebuttals
        ]
        prompt += "\nCandidate rebuttals:\n" + json.dumps(
            anonymized_rebuttals, ensure_ascii=False
        )

    messages = [
        {"role": "system", "content": SYNTHESIS_POLICY},
        *(context or [{"role": "user", "content": user_query}]),
        {"role": "user", "content": prompt},
    ]

    resolved_catalog = (
        catalog if catalog is not None else await _resolve_dep("_get_model_catalog")()
    )
    info = resolved_catalog.get(chairman_model.removesuffix(":online"))
    is_reasoning = model_supports_reasoning(info)
    limit = await model_context_limit(chairman_model, catalog=resolved_catalog)
    default_max = STAGE3_REASONING_MAX_TOKENS if is_reasoning else STAGE3_MAX_TOKENS
    provider_cap = _combine_token_caps(getattr(info, "max_completion_tokens", None))
    max_tokens = _resolve_max_tokens(
        default_max,
        messages,
        limit,
        max_completion_tokens=provider_cap,
    )
    query_fn = _resolve_dep("query_model")

    query_kwargs: dict[str, Any] = {
        "max_tokens": max_tokens,
        "context_limit": limit,
    }
    if provider_cap is not None:
        query_kwargs["max_completion_tokens"] = provider_cap
    reasoning = _reasoning_config(info)
    if reasoning is not None:
        query_kwargs["reasoning"] = reasoning

    async def _query_with_deltas(
        emit: Callable[[dict[str, Any]], Awaitable[None]],
    ) -> dict[str, Any] | ModelQueryError:
        delta_buffer: list[str] = []
        buffer_chars = 0
        last_flush: float | None = None
        loop = asyncio.get_running_loop()
        emit_lock = asyncio.Lock()
        flush_task: asyncio.Task[None] | None = None

        async def _emit(event: dict[str, Any]) -> None:
            try:
                await emit(event)
            except Exception:
                logger.exception(
                    "Failed to emit %s for %s", event["type"], chairman_model
                )

        def _cancel_timer() -> None:
            nonlocal flush_task
            if flush_task is not None:
                flush_task.cancel()
                flush_task = None

        async def _flush() -> None:
            nonlocal buffer_chars, last_flush
            if not delta_buffer:
                return
            joined = "".join(delta_buffer)
            delta_buffer.clear()
            buffer_chars = 0
            last_flush = loop.time()
            await _emit({"type": "stage3_delta", "delta": joined})

        async def _flush_after(delay: float) -> None:
            await asyncio.sleep(delay)
            async with emit_lock:
                await _flush()

        async def _on_delta(chunk: str) -> None:
            nonlocal buffer_chars, flush_task
            async with emit_lock:
                delta_buffer.append(chunk)
                buffer_chars += len(chunk)
                delay = 0 if last_flush is None else last_flush + 0.1 - loop.time()
                if buffer_chars >= 256 or delay <= 0:
                    _cancel_timer()
                    await _flush()
                elif flush_task is None or flush_task.done():
                    flush_task = asyncio.create_task(_flush_after(delay))

        async def _on_reset() -> None:
            nonlocal buffer_chars, last_flush
            async with emit_lock:
                _cancel_timer()
                delta_buffer.clear()
                buffer_chars = 0
                if last_flush is not None:
                    last_flush = None
                    await _emit({"type": "stage3_reset"})

        try:
            result = await query_fn(
                chairman_model,
                messages,
                on_delta=_on_delta,
                on_reset=_on_reset,
                **query_kwargs,
            )
            if isinstance(result, ModelQueryError):
                await _on_reset()
            else:
                async with emit_lock:
                    _cancel_timer()
                    await _flush()
            return result
        finally:
            if flush_task is not None:
                flush_task.cancel()
                await asyncio.gather(flush_task, return_exceptions=True)

    response = (
        await _query_with_deltas(on_event)
        if on_event is not None
        else await query_fn(chairman_model, messages, **query_kwargs)
    )
    if isinstance(response, ModelQueryError):
        error = response.to_dict()
        return {
            "model": chairman_model,
            "response": "Error: " + error["message"],
            "error": error,
        }, [error]
    return {**response, "model": chairman_model, "response": response["content"]}, []


def parse_ranking_from_text(
    ranking_text: str, expected_labels: set[str] | None = None
) -> list[str]:
    """
    Parse strict JSON ranking output from a model response.

    Args:
        ranking_text: The full text response from the model (JSON object string)
        expected_labels: Optional set of labels that must appear exactly once

    Returns:
        List of response labels in ranked order
    """
    try:
        payload = json.loads(ranking_text)
    except json.JSONDecodeError:
        payload = None
        search_start = 0
        while True:
            start = ranking_text.find("{", search_start)
            if start == -1:
                break
            pos = start
            while True:
                end = ranking_text.find("}", pos)
                if end == -1:
                    break
                try:
                    payload = json.loads(ranking_text[start : end + 1])
                    if isinstance(payload, dict) and "final_ranking" in payload:
                        break
                    payload = None
                    pos = end + 1
                except json.JSONDecodeError:
                    pos = end + 1
            if payload is not None:
                break
            search_start = start + 1
        if payload is None:
            return []

    if not isinstance(payload, dict):
        return []

    numbered = payload.get("final_ranking")
    if not isinstance(numbered, list):
        return []
    if not all(isinstance(label, str) for label in numbered):
        return []
    if len(numbered) != len(set(numbered)):
        return []

    if expected_labels is not None:
        if len(numbered) != len(expected_labels):
            return []
        if set(numbered) != expected_labels:
            return []

    return numbered


def calculate_aggregate_rankings(
    stage2_results: list[dict[str, Any]], label_to_model: dict[str, str]
) -> list[dict[str, Any]]:
    """Calculate aggregate rankings across all models."""
    model_positions = defaultdict(list)
    expected_labels = set(label_to_model.keys())

    for ranking in stage2_results:
        parsed_ranking = ranking.get("parsed_ranking")
        if not parsed_ranking:
            ranking_text = ranking.get("ranking", "")
            parsed_ranking = (
                parse_ranking_from_text(ranking_text, expected_labels=expected_labels)
                if ranking_text
                else []
            )
        if not parsed_ranking:
            continue

        for position, label in enumerate(parsed_ranking, start=1):
            if label in label_to_model:
                model_name = label_to_model[label]
                model_positions[model_name].append(position)

    aggregate = []
    for model, positions in model_positions.items():
        if positions:
            avg_rank = sum(positions) / len(positions)
            aggregate.append(
                {
                    "model": model,
                    "average_rank": round(avg_rank, 2),
                    "rankings_count": len(positions),
                }
            )

    aggregate.sort(key=lambda x: x["average_rank"])
    return aggregate


def calculate_tournament_rankings(
    stage2_results: list[dict[str, Any]], label_to_model: dict[str, str]
) -> list[dict[str, Any]]:
    """Calculate rankings using tournament-style pairwise comparison."""
    models = sorted(set(label_to_model.values()))

    if len(models) < 2:
        return [
            {
                "model": m,
                "wins": 0,
                "losses": 0,
                "ties": 0,
                "win_percentage": 0.0,
                "total_matchups": 0,
            }
            for m in models
        ]

    pairwise_wins = defaultdict(int)
    expected_labels = set(label_to_model.keys())

    for ranking in stage2_results:
        parsed_ranking = ranking.get("parsed_ranking")
        if not parsed_ranking:
            ranking_text = ranking.get("ranking", "")
            parsed_ranking = (
                parse_ranking_from_text(ranking_text, expected_labels=expected_labels)
                if ranking_text
                else []
            )

        if not parsed_ranking:
            continue

        model_positions = {}
        for position, label in enumerate(parsed_ranking):
            if label in label_to_model:
                model_name = label_to_model[label]
                model_positions[model_name] = position

        ranked_models = list(model_positions.keys())
        for i in range(len(ranked_models)):
            for j in range(i + 1, len(ranked_models)):
                model_a = ranked_models[i]
                model_b = ranked_models[j]
                pos_a = model_positions[model_a]
                pos_b = model_positions[model_b]

                if model_a > model_b:
                    model_a, model_b = model_b, model_a
                    pos_a, pos_b = pos_b, pos_a

                if pos_a < pos_b:
                    pairwise_wins[(model_a, model_b, "a")] += 1
                elif pos_b < pos_a:
                    pairwise_wins[(model_a, model_b, "b")] += 1

    model_stats = {model: {"wins": 0.0, "losses": 0.0, "ties": 0.0} for model in models}

    processed_pairs = set()
    for i in range(len(models)):
        for j in range(i + 1, len(models)):
            model_a, model_b = models[i], models[j]
            if model_a > model_b:
                model_a, model_b = model_b, model_a

            pair_key = (model_a, model_b)
            if pair_key in processed_pairs:
                continue
            processed_pairs.add(pair_key)

            a_wins = pairwise_wins.get((model_a, model_b, "a"), 0)
            b_wins = pairwise_wins.get((model_a, model_b, "b"), 0)

            if a_wins > b_wins:
                model_stats[model_a]["wins"] += 1
                model_stats[model_b]["losses"] += 1
            elif b_wins > a_wins:
                model_stats[model_b]["wins"] += 1
                model_stats[model_a]["losses"] += 1
            elif a_wins == b_wins and (a_wins > 0 or b_wins > 0):
                model_stats[model_a]["ties"] += 1
                model_stats[model_b]["ties"] += 1

    results = []
    for model in models:
        stats = model_stats[model]
        total_matchups = stats["wins"] + stats["losses"] + stats["ties"]
        if total_matchups > 0:
            win_pct = (stats["wins"] + 0.5 * stats["ties"]) / total_matchups
        else:
            win_pct = 0.0

        results.append(
            {
                "model": model,
                "wins": stats["wins"],
                "losses": stats["losses"],
                "ties": stats["ties"],
                "win_percentage": round(win_pct, 3),
                "total_matchups": int(total_matchups),
            }
        )

    results.sort(key=lambda x: (-x["win_percentage"], x["losses"], x["model"]))
    return results


def _format_ranker_preferences(
    stage2_results: list[dict[str, Any]], label_to_model: dict[str, str]
) -> str:
    """Format parsed per-ranker preferences for Stage 3 synthesis."""
    if not stage2_results:
        return "- No ranking data available."

    expected_labels = set(label_to_model.keys())
    lines = []
    for result in stage2_results:
        parsed = result.get("parsed_ranking") or parse_ranking_from_text(
            result.get("ranking", ""), expected_labels=expected_labels
        )
        if not parsed:
            continue
        mapped = [
            f"{label}->{label_to_model.get(label, 'unknown')}" for label in parsed
        ]
        lines.append(f"- {result['model']}: {', '.join(mapped)}")

    return "\n".join(lines) if lines else "- No parseable rankings available."


def _format_aggregate_rankings(aggregate_rankings: list[dict[str, Any]]) -> str:
    """Format aggregate ranking metrics for Stage 3 synthesis."""
    if not aggregate_rankings:
        return "- No aggregate ranking data available."

    lines = []
    for idx, item in enumerate(aggregate_rankings, start=1):
        lines.append(
            f"{idx}. {item['model']} (avg_rank={item['average_rank']}, "
            f"votes={item['rankings_count']})"
        )
    return "\n".join(lines)


def _format_tournament_rankings(tournament_rankings: list[dict[str, Any]]) -> str:
    """Format tournament ranking metrics for Stage 3 synthesis."""
    if not tournament_rankings:
        return "- No tournament ranking data available."

    lines = []
    for idx, item in enumerate(tournament_rankings, start=1):
        lines.append(
            f"{idx}. {item['model']} (win_pct={item['win_percentage']}, "
            f"wins={item['wins']}, losses={item['losses']}, ties={item['ties']})"
        )
    return "\n".join(lines)


async def chairman_direct_response(
    messages: list[dict[str, str]],
    chairman_model: str | None = None,
    web_search_enabled: bool | None = None,
    *,
    on_delta: Callable[[str], Awaitable[None]] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """
    Query the chairman model directly without the full council process.
    """
    chairman_model = _normalize_chairman_model(chairman_model)

    effective = get_effective_models(
        chairman_model=chairman_model, web_search_enabled=web_search_enabled
    )
    effective_chairman = effective["chairman_model"]
    chairman_model = (
        _normalize_chairman_model(effective_chairman)
        if isinstance(effective_chairman, str)
        else _normalize_chairman_model(None)
    )

    print(f"[Chairman Direct] Model: {chairman_model}")

    query_fn = _resolve_dep("query_model")
    resolved_catalog = await _resolve_dep("_get_model_catalog")()
    info = resolved_catalog.get(chairman_model.removesuffix(":online"))
    is_reasoning = model_supports_reasoning(info)
    limit = await model_context_limit(chairman_model, catalog=resolved_catalog)
    default_max = STAGE3_REASONING_MAX_TOKENS if is_reasoning else STAGE3_MAX_TOKENS
    provider_cap = _combine_token_caps(getattr(info, "max_completion_tokens", None))
    query_kwargs: dict[str, Any] = {
        "max_tokens": _resolve_max_tokens(
            default_max,
            messages,
            limit,
            max_completion_tokens=provider_cap,
        ),
        "context_limit": limit,
    }
    if provider_cap is not None:
        query_kwargs["max_completion_tokens"] = provider_cap
    reasoning = _reasoning_config(info)
    if reasoning is not None:
        query_kwargs["reasoning"] = reasoning
    if on_delta is not None:
        query_kwargs["on_delta"] = on_delta

    response = await query_fn(chairman_model, messages, **query_kwargs)

    errors = []
    if isinstance(response, ModelQueryError):
        error_info = response.to_dict()
        errors.append(error_info)
        print(
            f"[Chairman Direct] ✗ Failed: {error_info.get('error_type', 'unknown')} - {error_info.get('message', '')}"
        )
        return {
            "model": chairman_model,
            "response": f"Error: {error_info['message']}",
            "error": error_info,
        }, errors
    if not isinstance(response, dict):
        errors.append(
            {
                "error_type": "unknown",
                "message": "Unknown error occurred",
                "model": chairman_model,
            }
        )
        print("[Chairman Direct] ✗ Failed: unknown error")
        return {
            "model": chairman_model,
            "response": "Error: Unable to generate response.",
        }, errors

    print("[Chairman Direct] ✓ Response complete")
    return {
        **response,
        "model": chairman_model,
        "response": response.get("content", ""),
    }, errors


async def generate_conversation_title(
    user_query: str, chairman_model: str | None = None
) -> str:
    """Generate a short title for a conversation based on the first user message."""
    chairman_model = _normalize_chairman_model(chairman_model)

    title_prompt = f"""Generate a very short title (3-5 words maximum) that summarizes the following question.
The title should be concise and descriptive. Do not use quotes or punctuation in the title.

Question: {user_query}

Title:"""

    messages = [{"role": "user", "content": title_prompt}]
    query_fn = _resolve_dep("query_model")
    cached_catalog = get_cached_catalog()
    info = (
        cached_catalog.get(chairman_model.removesuffix(":online"))
        if cached_catalog
        else None
    )
    is_reasoning = model_supports_reasoning(info)
    title_kwargs: dict[str, Any] = {
        "timeout": 30.0,
        "max_tokens": 512 if is_reasoning else 128,
    }
    reasoning = _reasoning_config(info, stage_effort="low")
    if reasoning is not None:
        title_kwargs["reasoning"] = reasoning
    response = await query_fn(chairman_model, messages, **title_kwargs)

    if isinstance(response, ModelQueryError) or not isinstance(response, dict):
        return "New Conversation"

    title = response.get("content", "New Conversation").strip().strip("\"'")
    if len(title) > 50:
        title = title[:47] + "..."
    return title


def _select_debate_candidates(
    stage1_results: list[dict[str, Any]],
    stage2_results: list[dict[str, Any]],
    aggregate_rankings: list[dict[str, Any]],
    tournament_rankings: list[dict[str, Any]],
    label_to_model: dict[str, str],
) -> tuple[bool, list[str], str | None]:
    """Decide whether debate rebuttal runs and return top 2 distinct labels."""
    if len(stage1_results) < 2:
        return False, [], "insufficient_candidates"

    top_picks = [
        r["parsed_ranking"][0]
        for r in stage2_results
        if isinstance(r.get("parsed_ranking"), list) and r["parsed_ranking"]
    ]
    if not top_picks:
        return False, [], "no_rankings"

    if len(set(top_picks)) <= 1:
        return False, [], "consensus"

    top_pick_counts = Counter(top_picks)
    tournament_by_model = {
        item["model"]: (-float(item["win_percentage"]), float(item["losses"]))
        for item in tournament_rankings
        if "model" in item
    }
    aggregate_by_model = {
        item["model"]: float(item["average_rank"])
        for item in aggregate_rankings
        if "model" in item
    }
    label_order = {lbl: idx for idx, lbl in enumerate(label_to_model)}

    ordered_labels = sorted(
        label_to_model.keys(),
        key=lambda lbl: (
            0 if top_pick_counts.get(lbl, 0) > 0 else 1,
            tournament_by_model.get(label_to_model[lbl], (0.0, float("inf"))),
            aggregate_by_model.get(label_to_model[lbl], float("inf")),
            -top_pick_counts.get(lbl, 0),
            label_order[lbl],
        ),
    )

    return True, ordered_labels[:2], None


async def run_full_council(
    messages: list[dict[str, str]],
    council_models: list[str] | None = None,
    chairman_model: str | None = None,
    web_search_enabled: bool | None = None,
    *,
    review_mode: str = "peer",
    deadline_seconds: float = COUNCIL_DEADLINE_SECONDS,
    checkpoint: dict | None = None,
    save_checkpoint: Callable[[dict], None] | None = None,
    on_event: Callable[[dict], Awaitable[None]] | None = None,
) -> tuple[list, list, dict, dict]:
    """One bounded, checkpointed pipeline for HTTP, SSE and resumed runs."""
    if not messages:
        raise ValueError("No messages provided")
    if review_mode not in ("peer", "analyst", "debate"):
        raise ValueError("Unknown review mode")

    started = time.monotonic()
    state = (
        copy.deepcopy(checkpoint)
        if checkpoint
        else {
            "messages": messages,
            "config": get_effective_models(
                council_models, chairman_model, web_search_enabled
            ),
            "review_mode": review_mode,
            "prompt_version": PROMPT_VERSION,
            "errors": {"stage1": [], "stage2": [], "stage3": []},
        }
    )
    if state["prompt_version"] != PROMPT_VERSION:
        raise ValueError("Checkpoint prompt version is no longer supported")

    messages = state["messages"]
    config = state["config"]
    stage1_models = list(config["council_models"])
    base_council_models = [m.removesuffix(":online") for m in stage1_models]
    base_chairman = str(config["chairman_model"]).removesuffix(":online")
    current = messages[-1]["content"]
    active_stage = "stage1"
    catalog: dict[str, ModelInfo] | None = None

    async def catalog_for_run() -> dict[str, ModelInfo]:
        nonlocal catalog
        resolved = catalog
        if resolved is None:
            resolved = await _resolve_dep("_get_model_catalog")()
            catalog = resolved
        return resolved

    def persist() -> None:
        if save_checkpoint:
            save_checkpoint(copy.deepcopy(state))

    async def emit(event: dict[str, Any]) -> None:
        if on_event:
            await on_event(event)

    stage1_fn = _resolve_dep("stage1_collect_responses")
    stage2_fn = _resolve_dep("stage2_collect_rankings")
    rebuttal_fn = _resolve_dep("stage2_rebuttal")
    stage3_fn = _resolve_dep("stage3_synthesize_final")

    state["status"] = "running"
    persist()
    try:
        async with asyncio.timeout(deadline_seconds):
            reviewers = (
                [base_chairman]
                if state["review_mode"] == "analyst"
                else base_council_models
            )
            downstream_cap_cache: int | None = None

            async def downstream_cap_for_run() -> int | None:
                nonlocal downstream_cap_cache
                if downstream_cap_cache is not None:
                    return downstream_cap_cache
                run_catalog = await catalog_for_run()
                downstream_models = [base_chairman, *reviewers]
                if not downstream_models:
                    return None
                downstream_limits = [
                    await model_context_limit(m, catalog=run_catalog)
                    for m in downstream_models
                ]
                downstream_cap_cache = _downstream_stage_output_cap(
                    min(downstream_limits),
                    messages,
                    num_candidates=len(stage1_models),
                    num_reviewers=len(reviewers),
                )
                return downstream_cap_cache

            if not state.get("stage1"):
                await emit({"type": "stage1_start"})
                stage1_kwargs: dict[str, Any] = {
                    "catalog": await catalog_for_run(),
                    "on_event": emit,
                }
                if stage1_fn is stage1_collect_responses:
                    cap = await downstream_cap_for_run()
                    if cap is not None:
                        stage1_kwargs["max_output_tokens"] = cap
                (
                    state["stage1"],
                    state["errors"]["stage1"],
                ) = await stage1_fn(
                    messages,
                    stage1_models,
                    **stage1_kwargs,
                )
                persist()
            await emit(
                {
                    "type": "stage1_complete",
                    "data": state["stage1"],
                    "errors": state["errors"]["stage1"],
                }
            )
            if not state["stage1"]:
                state["stage3"] = {
                    "model": base_chairman,
                    "response": "All models failed to respond.",
                    "error": True,
                }
            else:
                active_stage = "stage2"
                if "stage2" not in state:
                    await emit({"type": "stage2_start"})
                    stage2_kwargs: dict[str, Any] = {
                        "context": messages,
                        "catalog": await catalog_for_run(),
                        "on_event": emit,
                    }
                    if stage2_fn is stage2_collect_rankings:
                        cap = await downstream_cap_for_run()
                        if cap is not None:
                            stage2_kwargs["max_output_tokens"] = cap
                    (
                        state["stage2"],
                        state["label_to_model"],
                        state["errors"]["stage2"],
                    ) = await stage2_fn(
                        current,
                        state["stage1"],
                        reviewers,
                        **stage2_kwargs,
                    )
                    persist()
                mapping = state["label_to_model"]
                aggregate = calculate_aggregate_rankings(state["stage2"], mapping)
                tournament = calculate_tournament_rankings(state["stage2"], mapping)
                await emit(
                    {
                        "type": "stage2_complete",
                        "data": state["stage2"],
                        "errors": state["errors"]["stage2"],
                        "metadata": {
                            "label_to_model": mapping,
                            "aggregate_rankings": aggregate,
                            "tournament_rankings": tournament,
                        },
                    }
                )

                if state["review_mode"] == "debate":
                    active_stage = "rebuttal"
                    if (
                        "rebuttals" not in state
                        and "rebuttal_skipped_reason" not in state
                    ):
                        should_rebut, top_labels, skip_reason = (
                            _select_debate_candidates(
                                state["stage1"],
                                state["stage2"],
                                aggregate,
                                tournament,
                                mapping,
                            )
                        )
                        if should_rebut:
                            remaining = deadline_seconds - (time.monotonic() - started)
                            call_timeout = _resolve_dep("OPENROUTER_CALL_TIMEOUT")
                            stage3_reserve = min(call_timeout, deadline_seconds / 3)
                            rebuttal_budget = remaining - stage3_reserve
                            min_rebuttal = min(5.0, deadline_seconds / 10)
                            if rebuttal_budget <= 0 or rebuttal_budget < min_rebuttal:
                                state["rebuttals"] = []
                                state["rebuttal_skipped_reason"] = "time_budget"
                                persist()
                                await emit(
                                    {
                                        "type": "rebuttal_skipped",
                                        "reason": "time_budget",
                                    }
                                )
                            else:
                                loop = asyncio.get_running_loop()
                                rebuttal_deadline = loop.time() + rebuttal_budget
                                await emit(
                                    {
                                        "type": "rebuttal_start",
                                        "candidates": top_labels,
                                    }
                                )
                                try:
                                    async with asyncio.timeout_at(rebuttal_deadline):
                                        rebuttals, rebuttal_errors = await rebuttal_fn(
                                            current,
                                            state["stage1"],
                                            state["stage2"],
                                            mapping,
                                            top_labels,
                                            context=messages,
                                            catalog=await catalog_for_run(),
                                            rebuttal_timeout=min(
                                                call_timeout,
                                                max(0, rebuttal_deadline - loop.time()),
                                            ),
                                        )
                                except TimeoutError:
                                    rebuttals = []
                                    rebuttal_errors = [
                                        {
                                            "error_type": "timeout",
                                            "message": "Rebuttal time budget exceeded.",
                                        }
                                    ]
                                state["rebuttals"] = rebuttals
                                state["errors"]["rebuttal"] = rebuttal_errors
                                persist()
                                await emit(
                                    {
                                        "type": "rebuttal_complete",
                                        "data": rebuttals,
                                        "errors": rebuttal_errors,
                                    }
                                )
                        else:
                            state["rebuttals"] = []
                            state["rebuttal_skipped_reason"] = skip_reason
                            persist()
                            await emit(
                                {
                                    "type": "rebuttal_skipped",
                                    "reason": skip_reason,
                                }
                            )

                active_stage = "stage3"
                if not state.get("stage3") or state["stage3"].get("error"):
                    await emit({"type": "stage3_start"})
                    (
                        state["stage3"],
                        state["errors"]["stage3"],
                    ) = await stage3_fn(
                        current,
                        state["stage1"],
                        state["stage2"],
                        mapping,
                        aggregate,
                        tournament,
                        base_chairman,
                        context=messages,
                        catalog=await catalog_for_run(),
                        rebuttals=state.get("rebuttals"),
                        on_event=emit,
                    )
                    persist()
    except TimeoutError:
        error = {
            "error_type": "deadline",
            "message": "Council deadline exceeded; completed stages can be resumed.",
            "stage": active_stage,
        }
        state["errors"][active_stage] = [error]
        state["stage3"] = {
            "model": base_chairman,
            "response": error["message"],
            "error": error,
        }

    state["status"] = "failed" if state["stage3"].get("error") else "complete"
    state["latency_seconds"] = round(time.monotonic() - started, 3)
    persist()
    mapping = state.get("label_to_model", {})
    metadata: dict[str, Any] = {
        **config,
        "prompt_version": PROMPT_VERSION,
        "review_mode": state["review_mode"],
        "label_to_model": mapping,
        "errors": state["errors"],
        "status": state["status"],
        "aggregate_rankings": calculate_aggregate_rankings(
            state.get("stage2", []), mapping
        ),
        "tournament_rankings": calculate_tournament_rankings(
            state.get("stage2", []), mapping
        ),
        "latency_seconds": state["latency_seconds"],
    }
    if state["review_mode"] == "debate":
        metadata["rebuttals"] = state.get("rebuttals", [])
        if state.get("rebuttal_skipped_reason"):
            metadata["rebuttal_skipped_reason"] = state["rebuttal_skipped_reason"]

    await emit(
        {
            "type": "stage3_complete",
            "data": state["stage3"],
            "errors": state["errors"]["stage3"],
            "metadata": metadata,
        }
    )
    return state.get("stage1", []), state.get("stage2", []), state["stage3"], metadata


def _summarize_errors(errors: list[dict[str, Any]]) -> str:
    """Create a human-readable summary of errors."""
    if not errors:
        return "Please try again."

    by_type: dict[str, list[dict[str, Any]]] = {}
    for error in errors:
        error_type = error.get("error_type", "unknown")
        by_type.setdefault(error_type, []).append(error)

    summaries = []
    if "auth" in by_type:
        summaries.append("API key issue - please check your OPENROUTER_API_KEY")
    if "payment" in by_type:
        summaries.append("Payment required - please add credits to OpenRouter")
    if "rate_limit" in by_type:
        summaries.append(f"{len(by_type['rate_limit'])} model(s) rate limited")
    if "not_found" in by_type:
        models = [e.get("model", "unknown") for e in by_type["not_found"]]
        summaries.append(f"Model(s) not found: {', '.join(models)}")
    if "timeout" in by_type:
        summaries.append(f"{len(by_type['timeout'])} model(s) timed out")
    if "server" in by_type:
        summaries.append("OpenRouter server error")
    if "network" in by_type:
        summaries.append(
            f"{len(by_type['network'])} model(s) encountered a network error"
        )

    return "; ".join(summaries) if summaries else "Please try again."


_ORIGINALS: dict[str, Any] = {
    "OPENROUTER_CALL_TIMEOUT": OPENROUTER_CALL_TIMEOUT,
    "get_available_models": get_available_models,
    "query_model": query_model,
    "_get_model_catalog": _get_model_catalog,
    "stage1_collect_responses": stage1_collect_responses,
    "stage2_collect_rankings": stage2_collect_rankings,
    "stage2_rebuttal": stage2_rebuttal,
    "stage3_synthesize_final": stage3_synthesize_final,
}


def _resolve_dep(name: str) -> Any:
    local_val = globals()[name]
    facade = sys.modules.get("backend.council")
    if facade is not None and hasattr(facade, name):
        facade_val = getattr(facade, name)
        if facade_val is not _ORIGINALS.get(name):
            return facade_val
    return local_val
