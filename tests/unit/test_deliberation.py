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
        if kwargs.get("max_tokens") == 4096:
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
