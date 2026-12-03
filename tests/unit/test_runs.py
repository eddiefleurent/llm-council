"""Unit tests for the SQLite-backed RunManager and live pub-sub."""

import asyncio
import os
import sqlite3
import stat
import threading

import pytest

from backend import storage
from backend.engine.runs import (
    _MAX_SUBSCRIBER_QUEUE_SIZE,
    RunManager,
    reset_run_manager,
    run_manager,
)


@pytest.fixture
def isolated_manager(monkeypatch, tmp_path):
    monkeypatch.setattr(storage, "DATA_DIR", str(tmp_path))
    manager = RunManager()
    try:
        yield manager
    finally:
        manager.reset()


def test_run_manager_persists_runs_events_and_active_lookup(isolated_manager, tmp_path):
    run_id = isolated_manager.create_run("conv-1", "council", "debate")
    assert (tmp_path / "runs.db").exists()

    seq1 = isolated_manager.publish_event(
        run_id, {"type": "run_started", "run_id": run_id}
    )
    seq2 = isolated_manager.publish_event(run_id, {"type": "stage1_start"})
    assert seq2 > seq1

    active = isolated_manager.get_active_or_latest_run("conv-1")
    assert active is not None
    assert active["id"] == run_id
    assert active["status"] == "running"
    assert active["review_mode"] == "debate"
    assert active["last_seq"] == seq2

    isolated_manager.complete_run(
        run_id, "complete", result={"mode": "council", "ok": True}
    )
    fetched = isolated_manager.get_run(run_id)
    assert fetched is not None
    assert fetched["status"] == "complete"
    assert fetched["result"] == {"mode": "council", "ok": True}
    assert fetched["last_seq"] == seq2

    # Subsequent run becomes the active one over the older completed run.
    run_id_2 = isolated_manager.create_run("conv-1", "chairman", "peer")
    latest = isolated_manager.get_active_or_latest_run("conv-1")
    assert latest is not None
    assert latest["id"] == run_id_2
    assert latest["status"] == "running"


async def test_stream_events_replays_and_streams_live_without_gaps_or_dupes(
    isolated_manager,
):
    run_id = isolated_manager.create_run("conv-live", "council", "peer")
    s1 = isolated_manager.publish_event(run_id, {"type": "run_started", "n": 1})
    s2 = isolated_manager.publish_event(run_id, {"type": "stage1_start", "n": 2})

    received: list[tuple[int, dict]] = []

    async def consume():
        async for seq, payload in isolated_manager.stream_events(run_id, after_seq=s1):
            received.append((seq, payload))

    consumer = asyncio.create_task(consume())
    await asyncio.sleep(0.01)

    s3 = isolated_manager.publish_event(run_id, {"type": "stage1_complete", "n": 3})
    s4 = isolated_manager.publish_event(run_id, {"type": "complete", "n": 4})
    isolated_manager.complete_run(run_id, "complete", result={"done": True})

    await consumer
    assert [seq for seq, _ in received] == [s2, s3, s4]
    assert [payload["n"] for _, payload in received] == [2, 3, 4]


async def test_stream_events_replays_completed_run_and_closes(isolated_manager):
    run_id = isolated_manager.create_run("conv-done", "council", "peer")
    s1 = isolated_manager.publish_event(run_id, {"type": "a"})
    s2 = isolated_manager.publish_event(run_id, {"type": "b"})
    isolated_manager.complete_run(run_id, "failed", error="boom")

    items = [item async for item in isolated_manager.stream_events(run_id, after_seq=0)]
    assert items == [(s1, {"type": "a"}), (s2, {"type": "b"})]

    tail = [item async for item in isolated_manager.stream_events(run_id, after_seq=s1)]
    assert tail == [(s2, {"type": "b"})]


async def test_terminal_event_and_run_status_are_persisted_together(isolated_manager):
    run_id = isolated_manager.create_run("conv-terminal", "council", "peer")
    isolated_manager.publish_event(run_id, {"type": "stage3_complete"})

    isolated_manager.complete_run(
        run_id,
        "complete",
        result={"response": "finished"},
        terminal_event={"type": "complete"},
    )

    run = isolated_manager.get_run(run_id)
    assert run is not None
    assert run["status"] == "complete"
    assert run["result"] == {"response": "finished"}
    assert run["last_seq"] == 2
    events = [item async for item in isolated_manager.stream_events(run_id)]
    assert events[-1] == (2, {"type": "complete"})
    assert isolated_manager.fail_stale_running_runs() == 0


async def test_terminal_event_write_failure_rolls_back_and_terminal_state_is_monotonic(
    isolated_manager,
):
    run_id = isolated_manager.create_run("conv-rollback", "council")
    with isolated_manager._lock, isolated_manager._get_connection() as conn:
        conn.execute("""
            CREATE TRIGGER fail_terminal_event BEFORE INSERT ON run_events
            WHEN NEW.event_type = 'reject'
            BEGIN SELECT RAISE(ABORT, 'test terminal write failure'); END
        """)

    with pytest.raises(sqlite3.IntegrityError, match="test terminal write failure"):
        isolated_manager.complete_run(
            run_id, "complete", terminal_event={"type": "reject"}
        )
    assert isolated_manager.get_run(run_id)["status"] == "running"
    assert isolated_manager.get_run(run_id)["last_seq"] == 0

    isolated_manager.complete_run(
        run_id, "failed", error="test", terminal_event={"type": "error"}
    )
    isolated_manager.complete_run(
        run_id, "complete", terminal_event={"type": "complete"}
    )
    assert isolated_manager.get_run(run_id)["status"] == "failed"
    with pytest.raises(ValueError, match="running runs"):
        isolated_manager.publish_event(run_id, {"type": "late"})
    assert [item async for item in isolated_manager.stream_events(run_id)] == [
        (1, {"type": "error"})
    ]


def test_singleton_reset_isolates_db_by_data_dir(monkeypatch, tmp_path):
    dir_a = tmp_path / "a"
    dir_b = tmp_path / "b"
    monkeypatch.setattr(storage, "DATA_DIR", str(dir_a))
    run_id = run_manager.create_run("c1", "council", "peer")
    assert run_manager.get_run(run_id) is not None

    monkeypatch.setattr(storage, "DATA_DIR", str(dir_b))
    assert run_manager.get_run(run_id) is None
    reset_run_manager()


async def test_fail_stale_running_runs_marks_orphans_failed_and_closes_subscribers(
    isolated_manager,
):
    running_id = isolated_manager.create_run("conv-stale", "council", "peer")
    complete_id = isolated_manager.create_run("conv-done", "council", "peer")
    isolated_manager.complete_run(complete_id, "complete", result={"ok": True})

    seen: list[tuple] = []

    async def consume():
        async for item in isolated_manager.stream_events(running_id, after_seq=0):
            seen.append(item)

    sub = asyncio.create_task(consume())
    await asyncio.sleep(0.01)

    updated = isolated_manager.fail_stale_running_runs()
    assert updated == 1
    await asyncio.wait_for(sub, timeout=1.0)
    assert seen == [(1, {"type": "error", "message": "Server restarted"})]
    assert isolated_manager._subscribers == {}

    stale_run = isolated_manager.get_run(running_id)
    assert stale_run is not None
    assert stale_run["status"] == "failed"
    assert stale_run["error"] == "Server restarted"

    done_run = isolated_manager.get_run(complete_id)
    assert done_run is not None
    assert done_run["status"] == "complete"


async def test_stream_events_keepalive_and_breaks_when_db_turns_terminal(
    isolated_manager,
):
    run_id = isolated_manager.create_run("conv-ka", "council", "peer")
    received: list[tuple] = []

    async def consume():
        async for item in isolated_manager.stream_events(
            run_id, after_seq=0, keepalive_interval=0.02
        ):
            received.append(item)
            if len(received) == 1:
                # Flip DB status directly (simulating out-of-band/restart update)
                with isolated_manager._lock:
                    conn = isolated_manager._get_connection()
                    conn.execute(
                        "UPDATE runs SET status = 'failed', error = 'lost' WHERE id = ?",
                        (run_id,),
                    )
                    conn.commit()

    await asyncio.wait_for(consume(), timeout=1.0)
    assert received == [(None, None)]
    assert isolated_manager._subscribers == {}


@pytest.mark.parametrize("cross_thread", [False, True])
async def test_slow_subscriber_overflow_drops_subscriber_cleanly(
    isolated_manager, cross_thread
):
    run_id = isolated_manager.create_run("conv-overflow", "council", "peer")
    gen = isolated_manager.stream_events(run_id, after_seq=0)
    first_task = asyncio.create_task(anext(gen))
    await asyncio.sleep(0.01)
    assert len(isolated_manager._subscribers.get(run_id, [])) == 1

    isolated_manager.publish_event(run_id, {"type": "run_started"})
    first_seq, first_event = await asyncio.wait_for(first_task, timeout=1.0)
    assert first_seq > 0
    assert first_event == {"type": "run_started"}

    # Publish 600 events (> maxsize=512) while subscriber isn't consuming
    def publish():
        for i in range(600):
            isolated_manager.publish_event(run_id, {"type": "stage3_delta", "i": i})

    if cross_thread:
        # Pause the owning loop while another thread publishes a burst.
        producer = threading.Thread(target=publish)
        producer.start()
        producer.join(timeout=2)
        assert not producer.is_alive()
    else:
        publish()

    # Overflow dropped the slow subscriber and closed its queue cleanly.
    assert isolated_manager._subscribers == {}
    rest = [x async for x in gen]
    assert rest == []
    assert isolated_manager._subscribers == {}
    isolated_manager.complete_run(run_id, "complete")
    assert (
        len(
            [
                item
                async for item in isolated_manager.stream_events(
                    run_id, after_seq=first_seq
                )
            ]
        )
        == 600
    )


async def test_full_subscriber_queue_keeps_events_when_stream_closes(
    isolated_manager,
):
    run_id = isolated_manager.create_run("conv-terminal-queue", "council", "peer")
    gen = isolated_manager.stream_events(run_id, after_seq=0)
    first_task = asyncio.create_task(anext(gen))
    await asyncio.sleep(0.01)

    first_seq = isolated_manager.publish_event(run_id, {"type": "queued", "i": 0})
    first_item = await asyncio.wait_for(first_task, timeout=1.0)
    assert first_item == (first_seq, {"type": "queued", "i": 0})

    for index in range(1, _MAX_SUBSCRIBER_QUEUE_SIZE):
        isolated_manager.publish_event(run_id, {"type": "queued", "i": index})
    isolated_manager.complete_run(
        run_id,
        "complete",
        terminal_event={"type": "complete", "i": _MAX_SUBSCRIBER_QUEUE_SIZE},
    )

    remaining = [item async for item in gen]
    received = [first_item, *remaining]
    assert [payload["i"] for _, payload in received] == list(
        range(_MAX_SUBSCRIBER_QUEUE_SIZE + 1)
    )
    assert received[-1][1]["type"] == "complete"
    assert isolated_manager._subscribers == {}


async def test_subscriber_aclose_clears_subscribers_and_delete_closes_live(
    isolated_manager,
):
    run_id_1 = isolated_manager.create_run("conv-aclose", "council", "peer")
    gen = isolated_manager.stream_events(run_id_1, after_seq=0)
    waiter = asyncio.create_task(anext(gen))
    await asyncio.sleep(0.01)
    assert len(isolated_manager._subscribers.get(run_id_1, [])) == 1
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    await gen.aclose()
    assert isolated_manager._subscribers == {}

    run_id_2 = isolated_manager.create_run("conv-del", "council", "peer")
    items: list[tuple] = []

    async def consume():
        async for item in isolated_manager.stream_events(run_id_2, after_seq=0):
            items.append(item)

    consumer = asyncio.create_task(consume())
    await asyncio.sleep(0.01)
    assert len(isolated_manager._subscribers.get(run_id_2, [])) == 1

    isolated_manager.delete_runs_for_conversation("conv-del")
    await asyncio.wait_for(consumer, timeout=1.0)
    assert items == []
    assert isolated_manager._subscribers == {}
    assert isolated_manager.get_run(run_id_2) is None


@pytest.mark.skipif(os.name != "posix", reason="POSIX file permissions only")
@pytest.mark.parametrize("use_symlink", [False, True])
def test_run_manager_restricts_sqlite_and_sidecar_permissions(
    monkeypatch, tmp_path, use_symlink
):
    fresh_dir = tmp_path / "fresh"
    monkeypatch.setattr(storage, "DATA_DIR", str(fresh_dir))
    fresh_manager = RunManager()
    try:
        run_id = fresh_manager.create_run("conv-fresh", "council", "peer")
        fresh_manager.publish_event(run_id, {"type": "run_started"})
        fresh_db = fresh_dir / "runs.db"
        assert stat.S_IMODE(fresh_db.stat().st_mode) == 0o600
        with fresh_manager._lock:
            assert (
                fresh_manager._get_connection()
                .execute("PRAGMA journal_mode")
                .fetchone()[0]
                == "wal"
            )
        for suffix in ("-wal", "-shm"):
            sidecar = fresh_dir / f"runs.db{suffix}"
            assert stat.S_IMODE(sidecar.stat().st_mode) == 0o600
    finally:
        fresh_manager.reset()

    existing_dir = tmp_path / "existing"
    existing_dir.mkdir(parents=True, exist_ok=True)
    existing_db = existing_dir / "runs.db"
    old_conn = sqlite3.connect(existing_db)

    monkeypatch.setattr(storage, "DATA_DIR", str(existing_dir))
    if use_symlink:
        db_link = tmp_path / "linked.db"
        db_link.symlink_to(existing_db)
        monkeypatch.setenv("LLM_COUNCIL_RUNS_DB_PATH", str(db_link))
    existing_manager = RunManager()
    try:
        old_conn.execute("PRAGMA journal_mode=WAL")
        old_conn.execute("CREATE TABLE existing_data (id INTEGER)")
        old_conn.commit()
        existing_files = [
            existing_db,
            existing_dir / "runs.db-wal",
            existing_dir / "runs.db-shm",
        ]
        for path in existing_files:
            os.chmod(path, 0o644)

        run_id = existing_manager.create_run("conv-existing", "council", "peer")
        existing_manager.publish_event(run_id, {"type": "run_started"})
        for path in existing_files:
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
    finally:
        existing_manager.reset()
        old_conn.close()
