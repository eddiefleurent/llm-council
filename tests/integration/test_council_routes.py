"""HTTP/SSE parity and recovery tests with an entirely mocked model layer."""

import asyncio
import json
import sqlite3

import httpx
import pytest

from backend import main, security, storage
from backend.engine import reset_run_manager, run_manager

TEST_API_TOKEN = "test-api-token"


@pytest.fixture
async def app_client(monkeypatch, tmp_path):
    monkeypatch.setattr(storage, "DATA_DIR", str(tmp_path))
    monkeypatch.setenv(security.API_TOKEN_ENV, TEST_API_TOKEN)
    main.active_generations.clear()
    reset_run_manager()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=main.app),
        base_url="http://test",
        headers={"Authorization": f"Bearer {TEST_API_TOKEN}"},
    ) as client:
        try:
            yield client
        finally:
            reset_run_manager()


async def test_http_and_sse_use_same_context_pipeline_and_persist_metadata(
    monkeypatch, app_client
):
    captured = []

    async def pipeline(messages, *args, **kwargs):
        captured.append(messages)
        state = {
            "messages": messages,
            "status": "complete",
            "prompt_version": main.PROMPT_VERSION,
        }
        kwargs["save_checkpoint"](state)
        stages = (
            [{"model": "a", "response": "candidate"}],
            [],
            {"model": "b", "response": "final"},
            {"errors": {}, "prompt_version": main.PROMPT_VERSION},
        )
        if kwargs.get("on_event"):
            await kwargs["on_event"]({"type": "stage3_complete", "data": stages[2]})
        return stages

    monkeypatch.setattr(main, "run_full_council", pipeline)
    payload = {
        "content": "use the attachment",
        "review_mode": "analyst",
        "attachment": {
            "filename": "facts.txt",
            "content_type": "text/plain",
            "size_bytes": 4,
            "extracted_text": "X=12",
        },
    }
    for name in ["regular", "stream"]:
        storage.create_conversation(name)
        storage.add_user_message(name, "Budget is 200")
    regular = await app_client.post("/api/conversations/regular/message", json=payload)
    streamed = await app_client.post(
        "/api/conversations/stream/message/stream", json=payload
    )
    assert regular.status_code == streamed.status_code == 200
    assert captured[0] == captured[1]
    assert "Budget is 200" in json.dumps(captured[0])
    assert "X=12" in json.dumps(captured[0])
    assert '"type": "complete"' in streamed.text
    for name in ["regular", "stream"]:
        saved = storage.get_conversation(name)["messages"][-1]
        assert saved["metadata"]["prompt_version"] == main.PROMPT_VERSION


async def test_resume_rejects_missing_stale_and_active_runs(app_client):
    assert (
        await app_client.post("/api/conversations/missing/resume")
    ).status_code == 404
    storage.create_conversation("test")
    assert (await app_client.post("/api/conversations/test/resume")).status_code == 409
    storage.save_council_checkpoint("test", {"prompt_version": "old"})
    assert (await app_client.post("/api/conversations/test/resume")).status_code == 409
    main.active_generations.add("test")
    assert (await app_client.post("/api/conversations/test/resume")).status_code == 409
    main.active_generations.clear()


async def test_message_endpoints_reject_active_generations(app_client):
    storage.create_conversation("busy")
    main.active_generations.add("busy")

    for path in ("/message", "/message/stream"):
        response = await app_client.post(
            f"/api/conversations/busy{path}", json={"content": "hello"}
        )
        assert response.status_code == 409

    main.active_generations.clear()


async def test_delete_endpoints_reject_active_generations(app_client):
    storage.create_conversation("active")
    storage.create_conversation("idle")
    main.active_generations.add("active")

    response = await app_client.delete("/api/conversations/active")
    assert response.status_code == 409
    assert storage.get_conversation("active") is not None

    response = await app_client.delete("/api/conversations/idle")
    assert response.status_code == 200
    assert storage.get_conversation("idle") is None

    response = await app_client.delete("/api/conversations?confirm=true")
    assert response.status_code == 409
    assert storage.get_conversation("active") is not None

    main.active_generations.clear()
    response = await app_client.delete("/api/conversations?confirm=true")
    assert response.status_code == 200
    assert storage.get_conversation("active") is None


async def test_bulk_delete_preserves_runs_for_conversations_that_remain(
    monkeypatch, app_client
):
    storage.create_conversation("conv-delete-success")
    storage.create_conversation("conv-delete-failure")
    deleted_run_id = run_manager.create_run("conv-delete-success", "council", "peer")
    retained_run_id = run_manager.create_run("conv-delete-failure", "council", "peer")
    for run_id in (deleted_run_id, retained_run_id):
        run_manager.publish_event(run_id, {"type": "run_started", "run_id": run_id})
        run_manager.complete_run(
            run_id,
            "complete",
            result={"ok": True},
            terminal_event={"type": "complete"},
        )
    retained_run_before_delete = run_manager.get_run(retained_run_id)
    assert retained_run_before_delete is not None

    real_remove = storage.os.remove

    def remove_with_one_failure(path):
        if path.endswith("conv-delete-failure.json"):
            raise PermissionError("file is locked")
        real_remove(path)

    monkeypatch.setattr(storage.os, "remove", remove_with_one_failure)
    response = await app_client.delete("/api/conversations?confirm=true")

    assert response.status_code == 207
    assert response.json() == {
        "status": "partial",
        "deleted_conversation_ids": ["conv-delete-success"],
        "failed_conversations": [
            {
                "conversation_id": "conv-delete-failure",
                "filename": "conv-delete-failure.json",
                "error": "Unable to delete conversation file",
            }
        ],
    }
    assert storage.get_conversation("conv-delete-success") is None
    assert storage.get_conversation("conv-delete-failure") is not None
    assert run_manager.get_run(deleted_run_id) is None

    retained_run = run_manager.get_run(retained_run_id)
    assert retained_run is not None
    assert retained_run["last_seq"] == retained_run_before_delete["last_seq"]
    retained_events = [
        event async for _, event in run_manager.stream_events(retained_run_id)
    ]
    assert [event["type"] for event in retained_events] == [
        "run_started",
        "complete",
    ]


async def test_delete_retry_cleans_runs_hidden_after_database_failure(app_client):
    conversation_id = "conv-delete-retry"
    storage.create_conversation(conversation_id)
    run_id = run_manager.create_run(conversation_id, "council")
    run_manager.complete_run(run_id, "complete", result={"text": "saved answer"})
    with run_manager._lock, run_manager._get_connection() as conn:
        conn.execute("""
            CREATE TRIGGER fail_run_delete BEFORE DELETE ON runs
            BEGIN SELECT RAISE(ABORT, 'test deletion failure'); END
        """)

    with pytest.raises(sqlite3.IntegrityError, match="test deletion failure"):
        await app_client.delete(f"/api/conversations/{conversation_id}")

    assert not storage.conversation_exists(conversation_id)
    assert run_manager.get_run(run_id) is not None
    assert (await app_client.get(f"/api/runs/{run_id}")).status_code == 404
    assert (await app_client.get(f"/api/runs/{run_id}/events")).status_code == 404

    with run_manager._lock, run_manager._get_connection() as conn:
        conn.execute("DROP TRIGGER fail_run_delete")
    response = await app_client.delete(f"/api/conversations/{conversation_id}")
    assert response.status_code == 404
    assert run_manager.get_run(run_id) is None


async def test_stream_generation_blocks_conversation_deletion(monkeypatch, app_client):
    storage.create_conversation("stream")
    release_worker = asyncio.Event()

    async def slow_worker(
        conversation_id,
        content,
        content_for_context,
        attachment,
        is_first_message,
        event_queue,
        review_mode="peer",
    ):
        await release_worker.wait()
        await event_queue.put({"type": "complete"})
        await event_queue.put(None)

    monkeypatch.setattr(main, "_run_council_stream_worker", slow_worker)
    request_task = asyncio.create_task(
        app_client.post(
            "/api/conversations/stream/message/stream", json={"content": "hello"}
        )
    )
    try:
        for _ in range(100):
            if "stream" in main.active_generations:
                break
            await asyncio.sleep(0.01)
        assert "stream" in main.active_generations

        response = await app_client.delete("/api/conversations/stream")
        assert response.status_code == 409
        assert storage.get_conversation("stream") is not None
    finally:
        release_worker.set()

    response = await request_task
    assert response.status_code == 200
    assert '"type": "complete"' in response.text
    assert "stream" not in main.active_generations


def _parse_sse_frames(raw: str) -> list[tuple[int | None, dict]]:
    frames: list[tuple[int | None, dict]] = []
    for block in raw.strip().split("\n\n"):
        if not block.strip():
            continue
        seq = None
        data_lines = []
        for line in block.splitlines():
            if line.startswith("id:"):
                seq = int(line.removeprefix("id:").strip())
            elif line.startswith("data:"):
                data_lines.append(line.removeprefix("data:").strip())
        if data_lines:
            frames.append((seq, json.loads("\n".join(data_lines))))
    return frames


async def test_run_endpoints_replay_with_after_seq_and_last_event_id(
    monkeypatch, app_client
):
    assert (await app_client.get("/api/runs/missing-run")).status_code == 404
    assert (await app_client.get("/api/runs/missing-run/events")).status_code == 404
    assert (
        await app_client.get("/api/conversations/missing-conv/active-run")
    ).status_code == 404

    storage.create_conversation("conv-runs")
    empty_active = await app_client.get("/api/conversations/conv-runs/active-run")
    assert empty_active.status_code == 200
    assert empty_active.json() == {"run": None}

    async def pipeline(messages, *args, **kwargs):
        kwargs["save_checkpoint"](
            {
                "messages": messages,
                "status": "complete",
                "prompt_version": main.PROMPT_VERSION,
            }
        )
        if kwargs.get("on_event"):
            await kwargs["on_event"]({"type": "stage1_start"})
            await kwargs["on_event"]({"type": "stage3_delta", "delta": "hi"})
            await kwargs["on_event"](
                {"type": "stage3_complete", "data": {"response": "hi"}}
            )
        return (
            [{"model": "a", "response": "c"}],
            [],
            {"model": "b", "response": "hi"},
            {"errors": {}, "prompt_version": main.PROMPT_VERSION},
        )

    monkeypatch.setattr(main, "run_full_council", pipeline)
    stream_resp = await app_client.post(
        "/api/conversations/conv-runs/message/stream",
        json={"content": "hello", "review_mode": "debate"},
    )
    assert stream_resp.status_code == 200
    frames = _parse_sse_frames(stream_resp.text)
    assert all(seq is not None for seq, _ in frames)
    assert frames[0][1]["type"] == "run_started"
    run_id = frames[0][1]["run_id"]

    active = await app_client.get("/api/conversations/conv-runs/active-run")
    assert active.status_code == 200
    assert active.json()["run"]["id"] == run_id
    assert active.json()["run"]["status"] == "complete"
    assert active.json()["run"]["review_mode"] == "debate"

    run_detail = await app_client.get(f"/api/runs/{run_id}")
    assert run_detail.status_code == 200
    assert run_detail.json()["last_seq"] == frames[-1][0]
    assert run_detail.json()["result"]["stage3"]["response"] == "hi"

    mid_seq = frames[1][0]
    replay_query = await app_client.get(
        f"/api/runs/{run_id}/events", params={"after_seq": mid_seq}
    )
    assert replay_query.status_code == 200
    assert _parse_sse_frames(replay_query.text) == frames[2:]

    replay_header = await app_client.get(
        f"/api/runs/{run_id}/events",
        headers={"Last-Event-ID": str(mid_seq)},
    )
    assert replay_header.status_code == 200
    assert _parse_sse_frames(replay_header.text) == frames[2:]

    bad_seq = await app_client.get(
        f"/api/runs/{run_id}/events",
        headers={"Last-Event-ID": "not-an-int"},
    )
    assert bad_seq.status_code == 400

    for bad_val in ("9" * 5000, "99999999999999999999", "1_000", "-1"):
        resp_hdr = await app_client.get(
            f"/api/runs/{run_id}/events",
            headers={"Last-Event-ID": bad_val},
        )
        assert resp_hdr.status_code == 400
    for bad_val in ("9" * 5000, "99999999999999999999", "1_000", "-1", "²"):
        resp_q = await app_client.get(
            f"/api/runs/{run_id}/events",
            params={"after_seq": bad_val},
        )
        assert resp_q.status_code == 400
    padded_cursor = await app_client.get(
        f"/api/runs/{run_id}/events", params={"after_seq": "0" * 5000 + str(mid_seq)}
    )
    assert padded_cursor.status_code == 200
    assert _parse_sse_frames(padded_cursor.text) == frames[2:]


async def test_error_event_and_failed_run_status_are_persisted_together(app_client):
    storage.create_conversation("conv-error-run")
    run_id = run_manager.create_run("conv-error-run", "council", "peer")
    sink = main._RunEventSink(run_id)

    await sink.put({"type": "error", "message": "Generation failed"})

    run = run_manager.get_run(run_id)
    assert run is not None
    assert run["status"] == "failed"
    assert run["error"] == "Generation failed"
    assert [event async for event in run_manager.stream_events(run_id)] == [
        (1, {"type": "error", "message": "Generation failed"})
    ]
    assert run_manager.fail_stale_running_runs() == 0


async def test_reattach_live_running_run_streams_until_complete(app_client):
    storage.create_conversation("conv-live")
    run_id = run_manager.create_run("conv-live", "council", "peer")
    s1 = run_manager.publish_event(run_id, {"type": "run_started", "run_id": run_id})

    async def finish_later():
        await asyncio.sleep(0.02)
        run_manager.publish_event(run_id, {"type": "stage3_delta", "delta": "live"})
        run_manager.publish_event(run_id, {"type": "complete"})
        run_manager.complete_run(run_id, "complete", result={"ok": True})

    finisher = asyncio.create_task(finish_later())
    resp = await app_client.get(f"/api/runs/{run_id}/events", params={"after_seq": s1})
    await finisher
    assert resp.status_code == 200
    frames = _parse_sse_frames(resp.text)
    assert [event["type"] for _, event in frames] == ["stage3_delta", "complete"]


async def test_cancelled_worker_marks_run_failed_not_complete(monkeypatch, app_client):
    storage.create_conversation("conv-cancel")
    worker_started = asyncio.Event()
    captured_tasks: list[asyncio.Task] = []
    real_attach = main._attach_active_generation_cleanup

    def spy_attach(worker_task, *, conversation_id, run_sink=None):
        captured_tasks.append(worker_task)
        real_attach(worker_task, conversation_id=conversation_id, run_sink=run_sink)

    async def hang_council(*args, **kwargs):
        worker_started.set()
        await asyncio.sleep(60)
        return ([], [], {"response": "never"}, {})

    monkeypatch.setattr(main, "run_full_council", hang_council)
    monkeypatch.setattr(main, "_attach_active_generation_cleanup", spy_attach)

    request_task = asyncio.create_task(
        app_client.post(
            "/api/conversations/conv-cancel/message/stream",
            json={"content": "hello"},
        )
    )
    await asyncio.wait_for(worker_started.wait(), timeout=2.0)
    run = run_manager.get_active_or_latest_run("conv-cancel")
    assert run is not None
    assert run["status"] == "running"

    # Cancel the detached worker task directly (e.g. server shutdown / cancellation).
    worker_task = captured_tasks[0]
    worker_task.cancel()

    resp = await asyncio.wait_for(request_task, timeout=2.0)
    assert resp.status_code == 200
    await asyncio.sleep(0.02)

    finished = run_manager.get_run(run["id"])
    assert finished is not None
    assert finished["status"] == "failed"
    assert finished["error"] == "Generation ended without completion"
    assert "conv-cancel" not in main.active_generations


async def test_raw_exception_not_persisted_in_runs_error(app_client):
    storage.create_conversation("conv-exc")
    run_id = run_manager.create_run("conv-exc", "council", "peer")
    sink = main._RunEventSink(run_id)

    async def crashing_worker():
        raise BaseException("SECRET_INTERNAL_TOKEN_12345")

    task = asyncio.create_task(crashing_worker())
    main._attach_active_generation_cleanup(
        task, conversation_id="conv-exc", run_sink=sink
    )
    with pytest.raises(BaseException, match="SECRET_INTERNAL_TOKEN_12345"):
        await task
    await asyncio.sleep(0.02)

    run = run_manager.get_run(run_id)
    assert run is not None
    assert run["status"] == "failed"
    assert run["error"] == "Generation failed"
    assert "SECRET_INTERNAL_TOKEN_12345" not in (run["error"] or "")


async def test_finalization_error_still_releases_generation_admission(
    monkeypatch, app_client
):
    conversation_id = "conv-finalize-error"
    run_id = run_manager.create_run(conversation_id, "council", "peer")
    sink = main._RunEventSink(run_id)

    def fail_completion(*args, **kwargs):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(run_manager, "complete_run", fail_completion)
    main.active_generations.add(conversation_id)
    worker_task = asyncio.create_task(asyncio.sleep(0))
    main._attach_active_generation_cleanup(
        worker_task, conversation_id=conversation_id, run_sink=sink
    )

    await worker_task
    for _ in range(20):
        if conversation_id not in main.active_generations:
            break
        await asyncio.sleep(0.01)

    assert conversation_id not in main.active_generations
    assert sink.completed is False


async def test_lifespan_startup_fails_stale_running_runs_and_reattach_terminates(
    app_client,
):
    storage.create_conversation("conv-orphan")
    run_id = run_manager.create_run("conv-orphan", "council", "peer")
    run_manager.publish_event(run_id, {"type": "run_started", "run_id": run_id})

    async with main.lifespan(main.app):
        run = run_manager.get_run(run_id)
        assert run is not None
        assert run["status"] == "failed"
        assert run["error"] == "Server restarted"

        resp = await asyncio.wait_for(
            app_client.get(f"/api/runs/{run_id}/events"), timeout=2.0
        )
        assert resp.status_code == 200
        frames = _parse_sse_frames(resp.text)
        assert [event["type"] for _, event in frames] == ["run_started", "error"]
        assert frames[-1] == (
            run["last_seq"],
            {"type": "error", "message": "Server restarted"},
        )


async def test_sse_route_emits_ping_on_keepalive(monkeypatch, app_client):
    storage.create_conversation("conv-ping")
    run_id = run_manager.create_run("conv-ping", "council", "peer")

    async def fake_stream_events(_run_id, after_seq=0):
        yield None, None
        yield 1, {"type": "complete"}

    monkeypatch.setattr(run_manager, "stream_events", fake_stream_events)
    resp = await app_client.get(f"/api/runs/{run_id}/events")
    assert resp.status_code == 200
    assert ": ping\n\n" in resp.text
    assert 'id: 1\ndata: {"type": "complete"}\n\n' in resp.text
