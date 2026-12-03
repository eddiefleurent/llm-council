"""Behavioral coverage for context, required reviews, and resumable orchestration."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from backend import council, storage
from backend.openrouter import ModelQueryError
from backend.reviews import candidate_payload, parse_review, review_schema


@pytest.fixture
def fake_models(monkeypatch):
    async def catalog(*args, **kwargs):
        return SimpleNamespace(
            models_by_id={
                "a": SimpleNamespace(
                    context_length=100000, supported_parameters=["structured_outputs"]
                ),
                "b": SimpleNamespace(context_length=100000, supported_parameters=[]),
            }
        )

    monkeypatch.setattr(council, "get_available_models", catalog)


@pytest.mark.parametrize(
    "ranking",
    [
        [],
        ["Response A"],
        ["Response A", "Response A"],
        ["Response A", "Response Z"],
        ["Response A", "Response B", "Response B"],
        ["Response A", 2],
        "Response A, Response B",
        None,
    ],
)
def test_review_requires_complete_unique_ranking(ranking):
    base = {"evaluation": "A is more accurate than B.", "final_ranking": ranking}
    with pytest.raises(ValueError):
        parse_review(json.dumps(base), {"Response A", "Response B"})


@pytest.mark.parametrize("evaluation", ["", " \n\t", None, [], 42])
def test_review_requires_nonblank_text(evaluation):
    with pytest.raises(ValueError):
        parse_review(
            json.dumps({"evaluation": evaluation, "final_ranking": ["Response A"]}),
            {"Response A"},
        )


@pytest.mark.parametrize("missing_field", ["evaluation", "final_ranking"])
def test_review_requires_both_fields(missing_field):
    review = {"evaluation": "A is accurate.", "final_ranking": ["Response A"]}
    del review[missing_field]
    with pytest.raises(ValueError):
        parse_review(json.dumps(review), {"Response A"})


def test_review_rejects_extra_fields():
    with pytest.raises(ValueError):
        parse_review(
            json.dumps(
                {
                    "evaluation": "A is accurate.",
                    "final_ranking": ["Response A"],
                    "findings": [],
                }
            ),
            {"Response A"},
        )


def test_review_preserves_freeform_markdown_and_citations():
    evaluation = (
        "### Close call\nResponse B preserves the budget constraint.\n\n"
        "Response A has a useful minority insight; [source](https://example.com)."
    )
    review = parse_review(
        json.dumps(
            {"evaluation": evaluation, "final_ranking": ["Response B", "Response A"]}
        ),
        {"Response A", "Response B"},
    )
    assert review.evaluation == evaluation
    assert review.final_ranking == ["Response B", "Response A"]


@pytest.mark.parametrize("label_count", [1, 3, 28])
def test_schema_limits_rankings_to_current_candidates(label_count):
    labels = [f"Response {_index}" for _index in range(label_count)]
    response_format = review_schema(labels)
    assert response_format["json_schema"]["strict"] is True
    schema = response_format["json_schema"]["schema"]
    assert set(schema["required"]) == {"evaluation", "final_ranking"}
    assert schema["properties"]["final_ranking"]["items"]["enum"] == labels
    assert schema["properties"]["final_ranking"]["minItems"] == label_count
    assert schema["properties"]["final_ranking"]["maxItems"] == label_count
    # Building a smaller council's schema must not mutate an earlier one.
    review_schema(["Response A"])
    assert schema["properties"]["final_ranking"]["items"]["enum"] == labels


async def test_reviews_and_synthesis_keep_context_and_hide_model_ids(
    monkeypatch, fake_models
):
    calls = []

    async def query(model, messages, **kwargs):
        calls.append((model, messages, kwargs))
        return {
            "content": json.dumps(
                {
                    "evaluation": "Response A matches X=12.",
                    "final_ranking": ["Response A"],
                }
            ),
            "annotations": [{"url": "https://example.com"}],
            "usage": {"cost": 0.1},
        }

    monkeypatch.setattr(council, "query_model", query)
    context = [
        {"role": "user", "content": "Budget is 200. Attached source: X=12."},
        {"role": "assistant", "content": "Understood"},
        {"role": "user", "content": "Compare options"},
    ]
    candidates = [
        {
            "model": "secret/model-a",
            "response": "X=12",
            "annotations": [{"url": "https://example.com"}],
        }
    ]
    candidates[0]["annotations"] = [{"url": "https://cited.example.com"}]
    reviews, labels, errors = await council.stage2_collect_rankings(
        "Compare options", candidates, ["a", "b"], context=context
    )
    assert not errors
    assert calls[0][2]["response_format"]["type"] == "json_schema"
    assert calls[0][2]["response_format"] == review_schema(["Response A"])
    assert calls[1][2]["response_format"] is None
    result, errors = await council.stage3_synthesize_final(
        "Compare options", candidates, reviews, labels, [], [], "a", context=context
    )
    expected_payload = candidate_payload(candidates, list(labels))
    for _, messages, _ in calls:
        assert messages[0]["role"] == "system"
        assert messages[1:4] == context
        assert "secret/model-a" not in json.dumps(messages)
        assert expected_payload in messages[-1]["content"]
    assert result["usage"]["cost"] == 0.1
    assert reviews[0]["review"]["evaluation"] == "Response A matches X=12."
    assert (
        '"citations": [{"url": "https://cited.example.com"}]'
        in calls[-1][1][-1]["content"]
    )
    assert "unexpected" not in calls[-1][1][-1]["content"]
    assert '"evaluation": "Response A matches X=12."' in calls[-1][1][-1]["content"]
    assert '"final_ranking": ["Response A"]' in calls[-1][1][-1]["content"]


async def test_invalid_ranking_is_reported_without_losing_other_reviewers(monkeypatch):
    # "online" must resolve the base model's capability for structured output.
    async def catalog():
        info = SimpleNamespace(
            context_length=100000, supported_parameters=["structured_outputs"]
        )
        return SimpleNamespace(models_by_id={"a": info})

    monkeypatch.setattr(council, "get_available_models", catalog)

    calls = []

    async def query(model, messages, **kwargs):
        calls.append((model, kwargs["response_format"]))
        ranking = (
            ["Response B", "Response A"] if model == "a:online" else ["Response A"]
        )
        return {
            "content": json.dumps(
                {"evaluation": "Response B cites the source.", "final_ranking": ranking}
            )
        }

    monkeypatch.setattr(council, "query_model", query)
    candidates = [
        {"model": "a", "response": "A"},
        {"model": "b", "response": "B"},
    ]
    reviews, labels, errors = await council.stage2_collect_rankings(
        "Compare", candidates, ["a:online", "a"]
    )
    expected_schema = review_schema(["Response A", "Response B"])
    assert ("a:online", expected_schema) in calls
    # Failed reviewer gets one initial structured attempt + one bounded retry without response_format.
    assert [fmt for m, fmt in calls if m == "a"] == [expected_schema, None]
    assert [review["model"] for review in reviews] == ["a:online"]
    assert errors[0]["model"] == "a"
    assert errors[0]["error_type"] == "parse_failure"
    assert '"final_ranking": ["Response A"]' in errors[0]["raw_text"]
    assert council.calculate_aggregate_rankings(reviews, labels) == [
        {"model": "b", "average_rank": 1.0, "rankings_count": 1},
        {"model": "a", "average_rank": 2.0, "rankings_count": 1},
    ]


# Regression sample from Nov. 17 run (f1f6260a-e3f6-4dd4-aa71-321b79b77224):
# provider emitted two schema-valid placeholder objects before the actual review.
CONCATENATED_PLACEHOLDER_REVIEW = (
    '{"evaluation":"placeholder","final_ranking":["Response A","Response B","Response C"]}'
    '{"evaluation":"placeholder","final_ranking":["Response A","Response B","Response C"]}'
    '{"evaluation":"[actual review text]","final_ranking":["Response C","Response B","Response A"]}'
)


def test_review_rejects_concatenated_placeholder_objects():
    with pytest.raises(ValueError):
        parse_review(
            CONCATENATED_PLACEHOLDER_REVIEW,
            {"Response A", "Response B", "Response C"},
        )


async def test_stage2_retries_once_on_concatenated_placeholder_review_and_succeeds(
    monkeypatch,
):
    async def catalog():
        info = SimpleNamespace(
            context_length=100000, supported_parameters=["structured_outputs"]
        )
        return SimpleNamespace(models_by_id={"x-ai/grok-latest": info})

    monkeypatch.setattr(council, "get_available_models", catalog)

    calls = []

    async def query(model, messages, **kwargs):
        calls.append((model, messages, kwargs["response_format"]))
        if len(calls) == 1:
            return {
                "content": CONCATENATED_PLACEHOLDER_REVIEW,
                "latency_seconds": 169.902,
            }
        return {
            "content": json.dumps(
                {
                    "evaluation": "[actual review text]",
                    "final_ranking": ["Response C", "Response B", "Response A"],
                }
            ),
            "latency_seconds": 4.2,
        }

    monkeypatch.setattr(council, "query_model", query)
    candidates = [
        {"model": "m1", "response": "A"},
        {"model": "m2", "response": "B"},
        {"model": "m3", "response": "C"},
    ]
    reviews, _labels, errors = await council.stage2_collect_rankings(
        "Compare", candidates, ["x-ai/grok-latest:online"]
    )
    assert not errors
    assert len(calls) == 2
    assert calls[0][2] == review_schema(["Response A", "Response B", "Response C"])
    assert calls[1][2] is None
    assert "single valid JSON object" in calls[1][1][-1]["content"]
    assert len(reviews) == 1
    assert reviews[0]["parsed_ranking"] == ["Response C", "Response B", "Response A"]
    assert reviews[0]["review"]["evaluation"] == "[actual review text]"


@pytest.mark.parametrize("retry_fails_with_error", [False, True])
async def test_stage2_concatenated_review_preserves_other_reviewers_on_retry_failure(
    monkeypatch, retry_fails_with_error
):
    async def catalog():
        info = SimpleNamespace(
            context_length=100000, supported_parameters=["structured_outputs"]
        )
        return SimpleNamespace(
            models_by_id={
                "x-ai/grok-latest": info,
                "openai/gpt": info,
                "anthropic/claude": info,
            }
        )

    monkeypatch.setattr(council, "get_available_models", catalog)

    grok_calls = []

    async def query(model, messages, **kwargs):
        if model == "x-ai/grok-latest:online":
            grok_calls.append(kwargs["response_format"])
            if len(grok_calls) == 2 and retry_fails_with_error:
                return ModelQueryError(
                    "timeout", "Model call deadline exceeded", model=model
                )
            return {
                "content": CONCATENATED_PLACEHOLDER_REVIEW,
                "latency_seconds": 169.902,
            }
        return {
            "content": json.dumps(
                {
                    "evaluation": "Response C is strongest.",
                    "final_ranking": ["Response C", "Response B", "Response A"],
                }
            )
        }

    monkeypatch.setattr(council, "query_model", query)
    candidates = [
        {"model": "m1", "response": "A"},
        {"model": "m2", "response": "B"},
        {"model": "m3", "response": "C"},
    ]
    reviews, _labels, errors = await council.stage2_collect_rankings(
        "Compare",
        candidates,
        ["x-ai/grok-latest:online", "openai/gpt", "anthropic/claude"],
    )
    assert grok_calls == [
        review_schema(["Response A", "Response B", "Response C"]),
        None,
    ]
    assert [r["model"] for r in reviews] == ["openai/gpt", "anthropic/claude"]
    assert len(errors) == 1
    assert errors[0]["model"] == "x-ai/grok-latest:online"
    assert errors[0]["error_type"] == "parse_failure"
    assert errors[0]["message"] == "Invalid structured review"
    assert errors[0]["raw_text"] == CONCATENATED_PLACEHOLDER_REVIEW


async def test_stage2_skips_retry_when_reviewer_budget_exhausted(
    monkeypatch, fake_models
):
    calls = []

    async def query(model, messages, **kwargs):
        calls.append(kwargs["timeout"])
        await asyncio.sleep(0.03)
        return {"content": CONCATENATED_PLACEHOLDER_REVIEW}

    monkeypatch.setattr(council, "query_model", query)
    candidates = [
        {"model": "m1", "response": "A"},
        {"model": "m2", "response": "B"},
        {"model": "m3", "response": "C"},
    ]
    reviews, _labels, errors = await council.stage2_collect_rankings(
        "Compare", candidates, ["a"], review_timeout=0.02
    )
    assert calls == [0.02]
    assert reviews == []
    assert len(errors) == 1
    assert errors[0]["error_type"] == "parse_failure"
    assert errors[0]["raw_text"] == CONCATENATED_PLACEHOLDER_REVIEW


async def test_run_full_council_slow_review_retry_does_not_starve_synthesis(
    monkeypatch, fake_models
):
    monkeypatch.setattr(council, "OPENROUTER_CALL_TIMEOUT", 0.06)
    review_timeouts = []

    async def query(model, messages, **kwargs):
        system = messages[0]["content"]
        if system == council.REVIEW_POLICY:
            if model == "a":
                review_timeouts.append(kwargs["timeout"])
                if len(review_timeouts) == 1:
                    await asyncio.sleep(0.03)
                    return {"content": CONCATENATED_PLACEHOLDER_REVIEW}
                # Slow retry would exceed both the remaining reviewer budget
                # and the full council deadline if not bounded to remaining time.
                await asyncio.sleep(0.25)
                return {
                    "content": json.dumps(
                        {
                            "evaluation": "Too late.",
                            "final_ranking": ["Response A", "Response B"],
                        }
                    )
                }
            return {
                "content": json.dumps(
                    {
                        "evaluation": "Response B is better.",
                        "final_ranking": ["Response B", "Response A"],
                    }
                )
            }
        if system == council.SYNTHESIS_POLICY:
            await asyncio.sleep(0.03)
            return {"content": "synthesized final answer"}
        return {"content": f"answer from {model}"}

    monkeypatch.setattr(council, "query_model", query)
    result = await council.run_full_council(
        [{"role": "user", "content": "Compare"}],
        ["a", "b"],
        "b",
        False,
        deadline_seconds=0.18,
    )
    assert len(review_timeouts) == 2
    assert review_timeouts[0] == 0.06
    assert 0 < review_timeouts[1] < 0.06
    assert [r["model"] for r in result[1]] == ["b"]
    assert result[2]["response"] == "synthesized final answer"
    assert result[3]["status"] == "complete"
    assert result[3]["errors"]["stage2"][0]["model"] == "a"
    assert result[3]["errors"]["stage2"][0]["error_type"] == "parse_failure"
    assert result[3]["errors"]["stage3"] == []


async def test_failed_synthesis_resume_reuses_completed_stages(
    monkeypatch, fake_models
):
    calls = []
    fail = True

    async def query(model, messages, **kwargs):
        calls.append(model)
        if model == "a":
            return {"content": "candidate answer"}
        if messages[0]["content"] == council.REVIEW_POLICY:
            return {
                "content": '{"evaluation": "Response A is accurate.", "final_ranking": ["Response A"]}'
            }
        if fail:
            return ModelQueryError("server", "unavailable", model=model)
        return {"content": "final answer"}

    monkeypatch.setattr(council, "query_model", query)
    snapshots = []
    inputs = [{"role": "user", "content": "question with attached source"}]
    result = await council.run_full_council(
        inputs,
        ["a"],
        "b",
        False,
        review_mode="analyst",
        save_checkpoint=snapshots.append,
    )
    assert result[3]["status"] == "failed"
    assert calls == ["a", "b", "b"]
    fail = False
    result = await council.run_full_council(
        inputs, checkpoint=snapshots[-1], save_checkpoint=snapshots.append
    )
    assert calls == ["a", "b", "b", "b"]
    assert result[2]["response"] == "final answer"
    assert result[3]["errors"]["stage3"] == []
    # Repeated resume is idempotent after success.
    await council.run_full_council(inputs, checkpoint=snapshots[-1])
    assert len(calls) == 4


async def test_deadline_cancels_work_and_preserves_completed_panel(
    monkeypatch, fake_models
):
    cancelled = asyncio.Event()

    async def stage1(*args, **kwargs):
        return [{"model": "a", "response": "answer"}], []

    async def stage2(*args, **kwargs):
        try:
            await asyncio.sleep(10)
        finally:
            cancelled.set()

    monkeypatch.setattr(council, "stage1_collect_responses", stage1)
    monkeypatch.setattr(council, "stage2_collect_rankings", stage2)
    snapshots = []
    result = await council.run_full_council(
        [{"role": "user", "content": "q"}],
        ["a"],
        "b",
        False,
        deadline_seconds=0.02,
        save_checkpoint=snapshots.append,
    )
    assert cancelled.is_set()
    assert snapshots[-1]["stage1"][0]["response"] == "answer"
    assert "stage2" not in snapshots[-1]
    assert result[3]["errors"]["stage2"][0]["error_type"] == "deadline"


def test_finish_resume_replaces_failed_message_and_new_turn_invalidates_checkpoint(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(storage, "DATA_DIR", str(tmp_path))
    storage.create_conversation("test")
    storage.add_user_message("test", "question")
    storage.save_council_checkpoint("test", {"status": "failed"})
    storage.finish_council_run("test", [], [], {"response": "failed"}, {"errors": {}})
    storage.finish_council_run("test", [], [], {"response": "success"}, {"errors": {}})
    conversation = storage.get_conversation("test")
    assert len(conversation["messages"]) == 2
    assert conversation["messages"][-1]["stage3"]["response"] == "success"
    storage.add_user_message("test", "new question")
    assert "council_run" not in storage.get_conversation("test")


@pytest.mark.parametrize("discovery_fails", [False, True])
async def test_run_shares_discovery_across_stages_and_refreshes_next_run(
    monkeypatch, discovery_fails
):
    from backend import models

    discovery_calls = []
    completions = []

    async def fetch():
        discovery_calls.append(True)
        if discovery_fails:
            raise TimeoutError("Catalog unavailable")
        return [
            models.ModelInfo(
                id=model,
                name=model,
                provider="test",
                context_length=100000,
                pricing_prompt=0,
                pricing_completion=0,
                supported_parameters=["structured_outputs"],
            )
            for model in ["a", "b", "c", "d", "e", "f", "g", "chairman"]
        ]

    async def query(model, messages, **kwargs):
        completions.append((model, kwargs))
        assert kwargs["context_limit"] == (32000 if discovery_fails else 100000)
        if messages[0]["content"] == council.REVIEW_POLICY:
            assert bool(kwargs["response_format"]) is not discovery_fails
            return {
                "content": json.dumps(
                    {
                        "evaluation": "All candidates answer the question.",
                        "final_ranking": [f"Response {label}" for label in "ABCDEFG"],
                    }
                )
            }
        return {"content": "answer"}

    monkeypatch.setattr(models, "_cache", models.ModelsCache())
    monkeypatch.setattr(models, "fetch_models_from_openrouter", fetch)
    monkeypatch.setattr(council, "query_model", query)
    inputs = [{"role": "user", "content": "question"}]
    snapshots = []
    for run in range(2):
        # Expire successful discovery too, to check that each run resolves afresh.
        models._cache.last_updated = None
        result = await council.run_full_council(
            inputs,
            ["a", "b", "c", "d", "e", "f", "g"],
            "chairman",
            False,
            save_checkpoint=snapshots.append,
        )
        assert result[3]["status"] == "complete"
        assert result[3]["errors"]["stage2"] == []
        assert len(discovery_calls) == run + 1
        assert len(completions) == (run + 1) * 15

    models._cache.last_updated = None
    await council.run_full_council(inputs, checkpoint=snapshots[-1])
    assert len(discovery_calls) == 2
    assert len(completions) == 30


async def test_web_search_applies_online_only_to_stage1_and_chairman_direct(
    monkeypatch, fake_models
):
    recorded: list[tuple[str, str]] = []

    async def query(model, messages, **kwargs):
        system = messages[0]["content"] if messages else ""
        if system == council.STAGE1_POLICY:
            recorded.append(("stage1", model))
            return {"content": f"answer from {model}"}
        if system == council.REVIEW_POLICY:
            recorded.append(("stage2", model))
            return {
                "content": json.dumps(
                    {
                        "evaluation": "Response A is supported.",
                        "final_ranking": ["Response A", "Response B"],
                    }
                )
            }
        if system == council.SYNTHESIS_POLICY:
            recorded.append(("stage3", model))
            return {"content": "synthesized"}
        recorded.append(("direct", model))
        return {"content": "direct"}

    monkeypatch.setattr(council, "query_model", query)
    await council.run_full_council(
        [{"role": "user", "content": "q"}],
        ["a", "b"],
        "a",
        web_search_enabled=True,
    )
    assert ("stage1", "a:online") in recorded
    assert ("stage1", "b:online") in recorded
    assert ("stage2", "a") in recorded
    assert ("stage2", "b") in recorded
    assert ("stage3", "a") in recorded
    assert ("stage2", "a:online") not in recorded
    assert ("stage3", "a:online") not in recorded

    await council.chairman_direct_response(
        [{"role": "user", "content": "q"}],
        chairman_model="a",
        web_search_enabled=True,
    )
    assert ("direct", "a:online") in recorded


async def test_stage1_policy_skipped_if_system_prompt_already_present(
    monkeypatch, fake_models
):
    seen_messages = []

    async def query(model, messages, **kwargs):
        seen_messages.append(messages)
        return {"content": "ok"}

    monkeypatch.setattr(council, "query_model", query)
    await council.stage1_collect_responses(
        [
            {"role": "system", "content": "custom system"},
            {"role": "user", "content": "q"},
        ],
        ["a"],
    )
    assert seen_messages[0][0] == {"role": "system", "content": "custom system"}
    assert len(seen_messages[0]) == 2


async def test_per_model_events_stage3_delta_and_anonymous_ranking_signals(
    monkeypatch, fake_models
):
    events: list[dict] = []

    async def on_event(event: dict) -> None:
        events.append(event)

    stage3_prompts: list[str] = []

    async def query(model, messages, **kwargs):
        system = messages[0]["content"]
        if system == council.STAGE1_POLICY:
            if model == "a":
                await asyncio.sleep(0.02)
                return {"content": "slow answer a"}
            return {"content": "fast answer b"}
        if system == council.REVIEW_POLICY:
            return {
                "content": json.dumps(
                    {
                        "evaluation": "Response B is stronger.",
                        "final_ranking": ["Response B", "Response A"],
                    }
                )
            }
        if system == council.SYNTHESIS_POLICY:
            stage3_prompts.append(messages[-1]["content"])
            on_delta = kwargs.get("on_delta")
            assert on_delta is not None
            await on_delta("chunk-1 ")
            await on_delta("chunk-2")
            return {"content": "chunk-1 chunk-2"}
        return {"content": "fallback"}

    monkeypatch.setattr(council, "query_model", query)
    stage1, _stage2, stage3, _meta = await council.run_full_council(
        [{"role": "user", "content": "Compare"}],
        ["a", "b"],
        "a",
        False,
        on_event=on_event,
    )
    # Deterministic input order preserved despite b finishing first.
    assert [r["model"] for r in stage1] == ["a", "b"]
    # Fast model emitted stage1_model_complete first.
    s1_model_events = [e for e in events if e["type"] == "stage1_model_complete"]
    assert [e["data"]["model"] for e in s1_model_events] == ["b", "a"]
    assert any(e["type"] == "stage2_model_complete" for e in events)
    deltas = [e["delta"] for e in events if e["type"] == "stage3_delta"]
    assert deltas == ["chunk-1 ", "chunk-2"]
    assert stage3["response"] == "chunk-1 chunk-2"
    # Stage 3 prompt includes ranking signals using anonymous labels without leaking model IDs.
    assert "Aggregate rankings:" in stage3_prompts[0]
    assert "Tournament rankings:" in stage3_prompts[0]
    assert "Response B" in stage3_prompts[0]


@pytest.mark.parametrize("disagree", [True, False])
async def test_debate_mode_rebuttal_on_disagreement_and_skip_on_consensus(
    monkeypatch, fake_models, disagree
):
    events: list[dict] = []
    stage3_prompts: list[str] = []

    async def on_event(event: dict) -> None:
        events.append(event)

    async def query(model, messages, **kwargs):
        system = messages[0]["content"]
        if system == council.STAGE1_POLICY:
            return {"content": f"candidate {model}"}
        if system == council.REVIEW_POLICY:
            if disagree and model == "b":
                ranking = ["Response B", "Response A"]
            else:
                ranking = ["Response A", "Response B"]
            return {
                "content": json.dumps(
                    {
                        "evaluation": f"Review by {model}",
                        "final_ranking": ranking,
                    }
                )
            }
        if system == council.REBUTTAL_POLICY:
            return {"content": f"rebuttal from {model}"}
        if system == council.SYNTHESIS_POLICY:
            stage3_prompts.append(messages[-1]["content"])
            return {"content": "synthesized debate"}
        return {"content": "other"}

    monkeypatch.setattr(council, "query_model", query)
    _s1, _s2, _s3, metadata = await council.run_full_council(
        [{"role": "user", "content": "Debate this"}],
        ["a", "b"],
        "a",
        web_search_enabled=True,
        review_mode="debate",
        on_event=on_event,
    )
    event_types = [e["type"] for e in events]
    if disagree:
        assert "rebuttal_start" in event_types
        assert "rebuttal_complete" in event_types
        assert len(metadata["rebuttals"]) == 2
        assert {r["model"] for r in metadata["rebuttals"]} == {"a", "b"}
        assert "Candidate rebuttals:" in stage3_prompts[0]
        assert "rebuttal from a" in stage3_prompts[0]
        assert "rebuttal_skipped_reason" not in metadata
    else:
        assert "rebuttal_start" not in event_types
        assert "rebuttal_complete" not in event_types
        assert {"type": "rebuttal_skipped", "reason": "consensus"} in events
        assert metadata["rebuttals"] == []
        assert metadata["rebuttal_skipped_reason"] == "consensus"
        assert "Candidate rebuttals:" not in stage3_prompts[0]


async def test_debate_rebuttal_skips_for_stage3_time_budget_and_emits_event(
    monkeypatch, fake_models
):
    events: list[dict] = []
    rebuttal_called = False

    async def on_event(event: dict) -> None:
        events.append(event)

    async def query(model, messages, **kwargs):
        system = messages[0]["content"]
        if system == council.STAGE1_POLICY:
            await asyncio.sleep(0.25)
            return {"content": f"candidate {model}"}
        if system == council.REVIEW_POLICY:
            await asyncio.sleep(0.25)
            ranking = (
                ["Response B", "Response A"]
                if model == "b"
                else ["Response A", "Response B"]
            )
            return {
                "content": json.dumps(
                    {
                        "evaluation": "Review",
                        "final_ranking": ranking,
                    }
                )
            }
        if system == council.REBUTTAL_POLICY:
            nonlocal rebuttal_called
            rebuttal_called = True
            return {"content": "should not run"}
        if system == council.SYNTHESIS_POLICY:
            return {"content": "synthesized"}
        return {"content": "other"}

    monkeypatch.setattr(council, "query_model", query)
    _s1, _s2, stage3, metadata = await council.run_full_council(
        [{"role": "user", "content": "Debate under tight deadline"}],
        ["a", "b"],
        "a",
        review_mode="debate",
        deadline_seconds=0.8,
        on_event=on_event,
    )
    assert not rebuttal_called
    assert stage3["response"] == "synthesized"
    assert metadata["rebuttals"] == []
    assert metadata["rebuttal_skipped_reason"] == "time_budget"
    assert {"type": "rebuttal_skipped", "reason": "time_budget"} in events


async def test_debate_resume_from_checkpoint_with_rebuttal_skipped_reason(
    monkeypatch, fake_models
):
    rebuttal_called = False
    stage3_called = False

    async def query(model, messages, **kwargs):
        nonlocal rebuttal_called, stage3_called
        system = messages[0]["content"]
        if system == council.REBUTTAL_POLICY:
            rebuttal_called = True
            return {"content": "unexpected rebuttal"}
        if system == council.SYNTHESIS_POLICY:
            stage3_called = True
            return {"content": "resumed synthesis"}
        raise AssertionError(f"Unexpected query stage: {system}")

    monkeypatch.setattr(council, "query_model", query)
    checkpoint = {
        "messages": [{"role": "user", "content": "Question"}],
        "config": {
            "council_models": ["a", "b"],
            "chairman_model": "a",
            "web_search_enabled": False,
        },
        "review_mode": "debate",
        "prompt_version": council.PROMPT_VERSION,
        "errors": {"stage1": [], "stage2": [], "stage3": []},
        "stage1": [
            {"model": "a", "response": "answer a"},
            {"model": "b", "response": "answer b"},
        ],
        "stage2": [
            {
                "model": "a",
                "ranking": '{"evaluation":"ok","final_ranking":["Response A","Response B"]}',
                "parsed_ranking": ["Response A", "Response B"],
                "review": {
                    "evaluation": "ok",
                    "final_ranking": ["Response A", "Response B"],
                },
            },
            {
                "model": "b",
                "ranking": '{"evaluation":"ok","final_ranking":["Response B","Response A"]}',
                "parsed_ranking": ["Response B", "Response A"],
                "review": {
                    "evaluation": "ok",
                    "final_ranking": ["Response B", "Response A"],
                },
            },
        ],
        "label_to_model": {"Response A": "a", "Response B": "b"},
        "rebuttal_skipped_reason": "time_budget",
    }
    _s1, _s2, stage3, metadata = await council.run_full_council(
        checkpoint["messages"],
        checkpoint=checkpoint,
    )
    assert not rebuttal_called
    assert stage3_called
    assert stage3["response"] == "resumed synthesis"
    assert metadata["rebuttals"] == []
    assert metadata["rebuttal_skipped_reason"] == "time_budget"


async def test_debate_enforces_rebuttal_cutoff_before_synthesis(
    monkeypatch, fake_models
):
    events = []
    cancelled = []

    async def query(model, messages, **_kwargs):
        system = messages[0]["content"]
        if system == council.STAGE1_POLICY:
            return {"content": f"candidate {model}"}
        if system == council.REVIEW_POLICY:
            ranking = ["Response A", "Response B"]
            return {
                "content": json.dumps(
                    {
                        "evaluation": "Review",
                        "final_ranking": ranking if model == "a" else ranking[::-1],
                    }
                )
            }
        if system == council.REBUTTAL_POLICY:
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.append(model)
        assert system == council.SYNTHESIS_POLICY
        return {"content": "synthesized"}

    async def on_event(event):
        events.append(event)

    monkeypatch.setattr(council, "query_model", query)
    _, _, stage3, metadata = await council.run_full_council(
        [{"role": "user", "content": "q"}],
        ["a", "b"],
        "a",
        review_mode="debate",
        deadline_seconds=0.6,
        on_event=on_event,
    )
    assert sorted(cancelled) == ["a", "b"]
    assert stage3["response"] == "synthesized"
    assert metadata["errors"]["rebuttal"][0]["error_type"] == "timeout"
    assert any(event["type"] == "rebuttal_complete" for event in events)


async def test_stage3_coalesces_deltas_and_forwards_stage3_reset(
    monkeypatch, fake_models
):
    from backend.engine import deliberation

    events: list[dict] = []

    async def on_event(event: dict) -> None:
        events.append(event)

    async def query(model, messages, **kwargs):
        on_delta = kwargs.get("on_delta")
        on_reset = kwargs.get("on_reset")
        assert on_delta is not None
        assert on_reset is not None
        await on_delta("bad-1 ")
        await on_delta("bad-2")
        await on_reset()
        for _ in range(10):
            await on_delta("x")
        return {"content": "xxxxxxxxxx"}

    monkeypatch.setattr(council, "query_model", query)
    stage3, errors = await deliberation.stage3_synthesize_final(
        "q",
        [{"model": "a", "response": "ans"}],
        [],
        {"Response A": "a"},
        [],
        [],
        "a",
        on_event=on_event,
    )
    assert errors == []
    assert stage3["response"] == "xxxxxxxxxx"
    reset_idx = next(i for i, e in enumerate(events) if e["type"] == "stage3_reset")
    before_reset = [
        e["delta"] for e in events[:reset_idx] if e["type"] == "stage3_delta"
    ]
    assert "".join(before_reset) == "bad-1 "
    assert all("bad-2" not in delta for delta in before_reset)
    after_reset = [
        e["delta"] for e in events[reset_idx + 1 :] if e["type"] == "stage3_delta"
    ]
    assert "".join(after_reset) == "xxxxxxxxxx"
    # 10 rapid single-char tokens coalesce into far fewer than 10 events.
    assert len(after_reset) <= 2


async def test_stage3_flushes_while_provider_is_idle_and_resets_after_failure(
    monkeypatch, fake_models
):
    events = []
    trailing_delta_seen = asyncio.Event()

    async def on_event(event):
        events.append(event)
        if event.get("delta") == "trailing":
            trailing_delta_seen.set()

    async def query(_model, _messages, *, on_delta, **_kwargs):
        await on_delta("first")
        await on_delta("trailing")
        await asyncio.wait_for(trailing_delta_seen.wait(), timeout=0.8)
        await on_delta("discarded")
        return ModelQueryError("network", "Model connection failed")

    monkeypatch.setattr(council, "query_model", query)
    _stage3, errors = await council.stage3_synthesize_final(
        "q", [], [], {}, [], [], "a", on_event=on_event
    )
    assert errors[0]["error_type"] == "network"
    assert events == [
        {"type": "stage3_delta", "delta": "first"},
        {"type": "stage3_delta", "delta": "trailing"},
        {"type": "stage3_reset"},
    ]


async def test_synthesis_keeps_utf8_reviews_and_uses_remaining_context(monkeypatch):
    from backend.context import estimate_tokens

    query_text = "q"
    evaluation = "結論" * 100
    limits = {}

    async def query(_model, messages, *, max_tokens, context_limit):
        assert evaluation in messages[-1]["content"]
        input_tokens = sum(estimate_tokens(msg["content"]) for msg in messages)
        assert max_tokens == context_limit - input_tokens == 20
        return {"content": "answer"}

    async def capture_prompt(_model, messages, **_kwargs):
        limits["stage3"] = sum(estimate_tokens(msg["content"]) for msg in messages) + 20
        return {"content": "answer"}

    monkeypatch.setattr(council, "query_model", capture_prompt)
    reviews = [{"review": {"evaluation": evaluation, "final_ranking": []}}]
    await council.stage3_synthesize_final(
        query_text, [], reviews, {}, [], [], "a", catalog={}
    )
    catalog = {"a": SimpleNamespace(context_length=limits["stage3"])}
    monkeypatch.setattr(council, "query_model", query)
    stage3, errors = await council.stage3_synthesize_final(
        query_text, [], reviews, {}, [], [], "a", catalog=catalog
    )
    assert not errors
    assert stage3["response"] == "answer"


def test_debate_candidate_selection_deterministic_and_prefers_distinct_top_picks():
    from backend.engine.deliberation import _select_debate_candidates

    label_to_model = {
        "Response A": "m-a",
        "Response B": "m-b",
        "Response C": "m-c",
    }
    # Reviewer 1 & 2 pick A, Reviewer 3 picks C; B has 0 top picks.
    stage1 = [{"model": "m-a"}, {"model": "m-b"}, {"model": "m-c"}]
    stage2 = [
        {"parsed_ranking": ["Response A", "Response B", "Response C"]},
        {"parsed_ranking": ["Response A", "Response B", "Response C"]},
        {"parsed_ranking": ["Response C", "Response B", "Response A"]},
    ]
    agg = council.calculate_aggregate_rankings(stage2, label_to_model)
    tourn = council.calculate_tournament_rankings(stage2, label_to_model)
    should_rebut, top_labels, reason = _select_debate_candidates(
        stage1, stage2, agg, tourn, label_to_model
    )
    assert should_rebut is True
    assert reason is None
    assert top_labels == ["Response A", "Response C"]

    # Complete tie across A and B breaks deterministically by label order.
    tied_s2 = [
        {"parsed_ranking": ["Response B", "Response A"]},
        {"parsed_ranking": ["Response A", "Response B"]},
    ]
    tied_map = {"Response A": "z-model", "Response B": "a-model"}
    should_rebut_2, tied_labels, _ = _select_debate_candidates(
        [{"model": "z-model"}, {"model": "a-model"}],
        tied_s2,
        council.calculate_aggregate_rankings(tied_s2, tied_map),
        council.calculate_tournament_rankings(tied_s2, tied_map),
        tied_map,
    )
    assert should_rebut_2 is True
    assert tied_labels == ["Response A", "Response B"]


async def test_stage1_and_stage2_cancel_pending_tasks_on_timeout(
    monkeypatch, fake_models
):
    stage1_cancelled = asyncio.Event()
    stage2_cancelled = asyncio.Event()

    async def slow_stage1_query(model, messages, **kwargs):
        if model == "b":
            return {"content": "fast"}
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            stage1_cancelled.set()
            raise
        return {"content": "slow"}

    monkeypatch.setattr(council, "query_model", slow_stage1_query)
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.03):
            await council.stage1_collect_responses(
                [{"role": "user", "content": "q"}], ["a", "b"]
            )
    assert stage1_cancelled.is_set()

    async def slow_stage2_query(model, messages, **kwargs):
        if model == "b":
            return {
                "content": json.dumps(
                    {"evaluation": "ok", "final_ranking": ["Response A"]}
                )
            }
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            stage2_cancelled.set()
            raise
        return {
            "content": json.dumps({"evaluation": "ok", "final_ranking": ["Response A"]})
        }

    monkeypatch.setattr(council, "query_model", slow_stage2_query)
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.03):
            await council.stage2_collect_rankings(
                "q", [{"model": "a", "response": "A"}], ["a", "b"]
            )
    assert stage2_cancelled.is_set()


async def test_reasoning_models_receive_stage_effort_and_expanded_max_tokens(
    monkeypatch,
):
    from backend.models import ModelInfo

    catalog = {
        "anthropic/opus": ModelInfo(
            id="anthropic/opus",
            name="Opus",
            provider="anthropic",
            context_length=200_000,
            pricing_prompt=1.0,
            pricing_completion=5.0,
            supported_parameters=["reasoning", "structured_outputs"],
            max_completion_tokens=32_000,
        ),
        "plain/model": ModelInfo(
            id="plain/model",
            name="Plain",
            provider="plain",
            context_length=128_000,
            pricing_prompt=1.0,
            pricing_completion=2.0,
            supported_parameters=["structured_outputs"],
            max_completion_tokens=6_000,
        ),
    }

    calls: list[tuple[str, dict]] = []

    async def fake_query(model, messages, **kwargs):
        calls.append((model, kwargs))
        if kwargs.get("response_format") is not None:
            return {
                "content": json.dumps(
                    {
                        "evaluation": "Solid",
                        "final_ranking": ["Response A", "Response B"],
                    }
                )
            }
        return {"content": "answer"}

    monkeypatch.setattr(council, "query_model", fake_query)

    s1, s1_err = await council.stage1_collect_responses(
        [{"role": "user", "content": "q"}],
        ["anthropic/opus", "plain/model"],
        catalog=catalog,
    )
    assert not s1_err
    s1_by_model = dict(calls)
    assert s1_by_model["anthropic/opus"]["max_tokens"] == 16384
    assert s1_by_model["anthropic/opus"]["reasoning"] == {"effort": "medium"}
    # Plain model clamped by its max_completion_tokens=6000 and gets no reasoning kwarg.
    assert s1_by_model["plain/model"]["max_tokens"] == 6000
    assert "reasoning" not in s1_by_model["plain/model"]

    calls.clear()
    s2, mapping, s2_err = await council.stage2_collect_rankings(
        "q", s1, ["anthropic/opus", "plain/model"], catalog=catalog
    )
    assert not s2_err
    s2_by_model = dict(calls)
    assert s2_by_model["anthropic/opus"]["reasoning"] == {"effort": "low"}
    assert "reasoning" not in s2_by_model["plain/model"]

    calls.clear()
    _s3, s3_err = await council.stage3_synthesize_final(
        "q", s1, s2, mapping, [], [], "anthropic/opus", catalog=catalog
    )
    assert not s3_err
    assert calls[0][1]["max_tokens"] == 16384
    assert calls[0][1]["reasoning"] == {"effort": "medium"}


async def test_mixed_window_council_caps_stage1_and_stage2_for_smaller_chairman(
    monkeypatch,
):
    from types import SimpleNamespace

    from backend.context import estimate_tokens
    from backend.models import ModelInfo

    catalog = {
        "reasoning/a": ModelInfo(
            id="reasoning/a",
            name="A",
            provider="reasoning",
            context_length=200_000,
            pricing_prompt=1.0,
            pricing_completion=5.0,
            supported_parameters=["reasoning", "structured_outputs"],
            max_completion_tokens=32_000,
        ),
        "reasoning/b": ModelInfo(
            id="reasoning/b",
            name="B",
            provider="reasoning",
            context_length=200_000,
            pricing_prompt=1.0,
            pricing_completion=5.0,
            supported_parameters=["reasoning", "structured_outputs"],
            max_completion_tokens=32_000,
        ),
        "small/chairman": ModelInfo(
            id="small/chairman",
            name="Chairman",
            provider="small",
            context_length=32_000,
            pricing_prompt=1.0,
            pricing_completion=2.0,
            supported_parameters=["structured_outputs"],
            max_completion_tokens=8_000,
        ),
    }

    async def fake_available():
        return SimpleNamespace(models_by_id=catalog)

    stage1_calls: list[dict] = []
    stage3_prompt_tokens: list[int] = []
    stage3_max_tokens: list[int] = []

    async def fake_query(model, messages, **kwargs):
        if (
            model in ("reasoning/a", "reasoning/b")
            and kwargs.get("response_format") is None
        ):
            stage1_calls.append(kwargs)
            # Simulate answers near the capped max_tokens (~3.5 chars/token).
            return {"content": "a" * (kwargs["max_tokens"] * 3)}
        if kwargs.get("response_format") is not None:
            return {
                "content": json.dumps(
                    {
                        "evaluation": "Concise comparison.",
                        "final_ranking": ["Response A", "Response B"],
                    }
                )
            }
        # Stage 3 synthesis call to small/chairman
        stage3_prompt_tokens.append(
            sum(estimate_tokens(m.get("content", "")) for m in messages)
        )
        stage3_max_tokens.append(kwargs["max_tokens"])
        assert stage3_prompt_tokens[-1] + kwargs["max_tokens"] <= 32_000
        return {"content": "final synthesis"}

    monkeypatch.setattr(council, "get_available_models", fake_available)
    monkeypatch.setattr(council, "query_model", fake_query)

    # ~10,000 estimated tokens of conversation context.
    large_conv = [{"role": "user", "content": "x" * 35_000}]
    s1, s2, s3, _meta = await council.run_full_council(
        large_conv,
        council_models=["reasoning/a", "reasoning/b"],
        chairman_model="small/chairman",
        web_search_enabled=False,
    )
    assert len(s1) == 2
    assert len(s2) == 2
    assert s3["response"] == "final synthesis"
    assert len(stage1_calls) == 2
    # Both panelists capped well below 16384 AND carry matching max_completion_tokens.
    for kw in stage1_calls:
        assert kw["max_tokens"] < 8192
        assert kw["max_completion_tokens"] == kw["max_tokens"]
    assert (
        stage3_prompt_tokens
        and stage3_prompt_tokens[0] + stage3_max_tokens[0] <= 32_000
    )
