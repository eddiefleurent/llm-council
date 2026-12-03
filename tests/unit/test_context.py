"""Unit tests for context formatting helpers."""

from types import SimpleNamespace

import pytest

from backend.context import (
    DEFAULT_CONTEXT_BUDGET,
    MAX_CONTEXT_BUDGET,
    MAX_SUMMARY_CHARS,
    RESERVED_OUTPUT_AND_FRAMING_TOKENS,
    STAGE1_CANDIDATE_TOKENS,
    STAGE2_REVIEW_TOKENS,
    STAGE3_SYNTHESIS_TOKENS,
    ContextBudgetError,
    build_context_messages,
    compute_context_budget,
    estimate_tokens,
    format_user_message,
    summarize_older_messages,
)


@pytest.mark.asyncio
async def test_build_context_messages_includes_attachment_content():
    history = [
        {
            "role": "user",
            "content": "Please review this file",
            "attachment": {
                "filename": "notes.txt",
                "content_type": "text/plain",
                "size_bytes": 12,
                "extracted_text": "Important context",
            },
        }
    ]
    messages = await build_context_messages(history, "Follow-up question")
    assert "Attached file: notes.txt" in messages[0]["content"]
    assert "Important context" in messages[0]["content"]
    assert messages[-1]["content"] == "Follow-up question"


def test_format_user_message_skips_invalid_attachment_payload():
    message = {
        "role": "user",
        "content": "hello",
        "attachment": {"filename": "x.txt"},
    }
    assert format_user_message(message) == "hello"


@pytest.mark.asyncio
async def test_summarize_older_messages_preserves_every_chunk(monkeypatch):
    prompts = []

    async def query(_model, messages, **kwargs):
        prompts.append(messages[0]["content"])
        return {"content": "memory"}

    monkeypatch.setattr("backend.context.query_model", query)
    content = "EARLY CONSTRAINT " + "A" * MAX_SUMMARY_CHARS + " LATEST FACT"
    summary = await summarize_older_messages([{"role": "user", "content": content}])
    assert summary == "memory\nmemory"
    assert "EARLY CONSTRAINT" in prompts[0]
    assert "LATEST FACT" in prompts[-1]
    assert all("Preserve explicit" in prompt for prompt in prompts)


@pytest.mark.asyncio
async def test_context_budget_compacts_even_short_history(monkeypatch):
    async def summarize(messages):
        assert "budget=200" in messages[0]["content"]
        return "budget=200"

    monkeypatch.setattr("backend.context.summarize_older_messages", summarize)
    history = [{"role": "user", "content": "budget=200 " + "x" * 2000}]
    messages = await build_context_messages(
        history, "follow-up", max_context_tokens=200
    )
    assert "budget=200" in messages[0]["content"]
    assert messages[-1]["content"] == "follow-up"


@pytest.mark.asyncio
async def test_context_budget_does_not_silently_drop_failed_summary(monkeypatch):
    async def summarize(messages):
        return messages[0]["content"]

    monkeypatch.setattr("backend.context.summarize_older_messages", summarize)
    with pytest.raises(ValueError, match="context budget"):
        await build_context_messages(
            [{"role": "user", "content": "x" * 2000}], "q", max_context_tokens=200
        )


async def test_over_budget_current_input_skips_history_summarization(monkeypatch):
    async def summarize(_messages):
        pytest.fail("Summarizing history cannot make the current input fit")

    monkeypatch.setattr("backend.context.summarize_older_messages", summarize)
    with pytest.raises(
        ContextBudgetError, match="Current input exceeds context budget"
    ):
        await build_context_messages(
            [{"role": "user", "content": "history"}],
            "x" * 400,
            max_context_tokens=100,
        )


def test_estimate_tokens_is_utf8_aware():
    ascii_tokens = estimate_tokens("abcd" * 100)
    assert 100 <= ascii_tokens <= 150
    multibyte_tokens = estimate_tokens("é" * 70)
    assert multibyte_tokens > estimate_tokens("e" * 70)


@pytest.mark.asyncio
async def test_summarize_older_messages_parallelizes_chunks_and_uses_summary_model(
    monkeypatch,
):
    import asyncio

    active = 0
    max_active = 0
    models_used = []

    async def query(model, messages, **kwargs):
        nonlocal active, max_active
        models_used.append(model)
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0.02)
        active -= 1
        return {"content": "chunk-summary"}

    monkeypatch.setattr("backend.context.query_model", query)
    content = "A" * (MAX_SUMMARY_CHARS + 50)
    summary = await summarize_older_messages(
        [{"role": "user", "content": content}], summary_model="custom/chair:online"
    )
    assert summary == "chunk-summary\nchunk-summary"
    assert max_active == 2
    assert models_used == ["custom/chair", "custom/chair"]


@pytest.mark.asyncio
async def test_build_context_messages_forwards_summary_model(monkeypatch):
    seen_models = []

    async def summarize(messages, summary_model=None):
        seen_models.append(summary_model)
        return "compact memory"

    monkeypatch.setattr("backend.context.summarize_older_messages", summarize)
    history = [{"role": "user", "content": "x" * 2000}]
    messages = await build_context_messages(
        history, "follow-up", max_context_tokens=200, summary_model="my/chairman"
    )
    assert seen_models == ["my/chairman"]
    assert "compact memory" in messages[0]["content"]


def test_compute_context_budget_scales_and_caps():
    assert compute_context_budget(["a"], catalog=None) == DEFAULT_CONTEXT_BUDGET
    large_catalog = {
        "a": SimpleNamespace(context_length=400_000),
        "b": SimpleNamespace(context_length=250_000),
    }
    assert (
        compute_context_budget(["a:online", "b"], large_catalog) == MAX_CONTEXT_BUDGET
    )
    medium_catalog = {
        "a": SimpleNamespace(context_length=64_000),
        "b": SimpleNamespace(context_length=128_000),
    }
    assert compute_context_budget(["a", "b"], medium_catalog) == 64_000 - 16_384


def test_compute_context_budget_reserves_for_council_amplification():
    catalog_128k = {f"m{i}": SimpleNamespace(context_length=128_000) for i in range(4)}
    catalog_128k["chair"] = SimpleNamespace(context_length=128_000)
    budget = compute_context_budget(
        ["m0", "m1", "m2", "m3", "chair"],
        catalog_128k,
        council_size=4,
    )
    expected = (
        128_000
        - RESERVED_OUTPUT_AND_FRAMING_TOKENS
        - (
            4 * STAGE1_CANDIDATE_TOKENS
            + 4 * STAGE2_REVIEW_TOKENS
            + STAGE3_SYNTHESIS_TOKENS
        )
    )
    assert budget == expected
    assert (
        budget
        + 4 * STAGE1_CANDIDATE_TOKENS
        + 4 * STAGE2_REVIEW_TOKENS
        + STAGE3_SYNTHESIS_TOKENS
        + RESERVED_OUTPUT_AND_FRAMING_TOKENS
        <= 128_000
    )

    catalog_64k = {f"m{i}": SimpleNamespace(context_length=64_000) for i in range(4)}
    small_budget = compute_context_budget(
        ["m0", "m1", "m2", "m3"],
        catalog_64k,
        council_size=4,
    )
    assert small_budget == 64_000 // 5


def test_compute_context_budget_does_not_shrink_as_model_window_grows():
    windows = [65_535, 65_536, 65_537, 70_000, 76_800, 76_801]
    budgets = [
        compute_context_budget(
            ["model"],
            {"model": SimpleNamespace(context_length=window)},
            council_size=4,
        )
        for window in windows
    ]

    assert budgets == sorted(budgets)
    assert budgets[0] == budgets[1]


@pytest.mark.asyncio
async def test_summarize_older_messages_bounds_concurrency_to_three(monkeypatch):
    import asyncio

    active = 0
    max_active = 0

    async def query(_model, _messages, **kwargs):
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0.02)
        active -= 1
        return {"content": "chunk-summary"}

    monkeypatch.setattr("backend.context.query_model", query)
    content = "A" * (MAX_SUMMARY_CHARS * 6 + 10)
    summary = await summarize_older_messages([{"role": "user", "content": content}])
    assert summary.count("chunk-summary") == 7
    assert max_active == 3


@pytest.mark.asyncio
async def test_build_context_messages_maps_summary_timeout_to_context_budget_error(
    monkeypatch,
):
    async def slow_summarize(_messages, summary_model=None):
        raise TimeoutError("timed out")

    monkeypatch.setattr("backend.context.summarize_older_messages", slow_summarize)
    with pytest.raises(ContextBudgetError, match="timed out"):
        await build_context_messages(
            [{"role": "user", "content": "x" * 2000}], "q", max_context_tokens=200
        )
