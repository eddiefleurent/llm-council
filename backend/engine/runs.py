"""SQLite-backed run and SSE event store with live async pub-sub."""

from __future__ import annotations

import asyncio
import copy
import json
import os
import sqlite3
import threading
import uuid
from collections import defaultdict, deque
from collections.abc import AsyncGenerator
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .. import storage

RUNS_DB_PATH: str | Path | None = None
_TERMINAL_STATUSES = frozenset({"complete", "failed"})
_STREAM_KEEPALIVE_SECONDS = 15.0
_MAX_SUBSCRIBER_QUEUE_SIZE = 512


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


def _resolve_db_path() -> Path:
    if RUNS_DB_PATH is not None:
        return Path(RUNS_DB_PATH)
    env_path = os.getenv("LLM_COUNCIL_RUNS_DB_PATH", "").strip()
    if env_path:
        return Path(env_path)
    return Path(storage.DATA_DIR) / "runs.db"


def _insert_event(
    conn: sqlite3.Connection, run_id: str, event: dict[str, Any], now: str
) -> int:
    cursor = conn.execute(
        """
        INSERT INTO run_events (run_id, event_type, payload_json, created_at)
        VALUES (?, ?, ?, ?)
        """,
        (
            run_id,
            str(event.get("type", "message")),
            json.dumps(event, ensure_ascii=False),
            now,
        ),
    )
    return int(cursor.lastrowid or 0)


@dataclass(eq=False)
class _Subscription:
    """Buffer events under the manager lock and wake the owning loop."""

    loop: asyncio.AbstractEventLoop
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    events: deque[tuple[int, dict[str, Any]]] = field(default_factory=deque)
    closed: bool = False

    def _wake(self) -> None:
        with suppress(RuntimeError):
            self.loop.call_soon_threadsafe(self.ready.set)

    def append(self, item: tuple[int, dict[str, Any]]) -> bool:
        if len(self.events) >= _MAX_SUBSCRIBER_QUEUE_SIZE or self.loop.is_closed():
            self.events.clear()
            self.close()
            return False
        if not self.events:
            self._wake()
        self.events.append(item)
        return True

    def close(self) -> None:
        self.closed = True
        if not self.events:
            self._wake()


class RunManager:
    """Thread-safe SQLite run/event store with in-process async pub-sub."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None
        self._conn_path: Path | None = None
        self._subscribers: dict[str, list[_Subscription]] = defaultdict(list)

    def _get_connection(self) -> sqlite3.Connection:
        target_path = _resolve_db_path()
        if self._conn is not None and self._conn_path == target_path:
            return self._conn

        if self._conn is not None:
            with suppress(Exception):
                self._conn.close()
            self._conn = None
            self._conn_path = None

        target_path.parent.mkdir(parents=True, exist_ok=True)
        in_memory = str(target_path) == ":memory:"
        path_str = ":memory:" if in_memory else str(target_path.resolve())
        restrict_posix_perms = os.name == "posix" and not in_memory
        if restrict_posix_perms:
            fd = os.open(path_str, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                os.fchmod(fd, 0o600)
            finally:
                os.close(fd)
            for suffix in ("-wal", "-shm", "-journal"):
                with suppress(FileNotFoundError):
                    os.chmod(f"{path_str}{suffix}", 0o600)

        conn = sqlite3.connect(path_str, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS runs (
                id TEXT PRIMARY KEY,
                conversation_id TEXT NOT NULL,
                mode TEXT NOT NULL,
                review_mode TEXT NOT NULL,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                error TEXT,
                result_json TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_runs_conversation_created
                ON runs(conversation_id, created_at);

            CREATE TABLE IF NOT EXISTS run_events (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT NOT NULL,
                event_type TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_run_events_run_seq
                ON run_events(run_id, seq);
            """
        )
        conn.commit()
        self._conn = conn
        self._conn_path = target_path
        return conn

    def reset(self) -> None:
        """Close the SQLite connection and clear any live subscribers."""
        with self._lock:
            for subs in self._subscribers.values():
                for sub in subs:
                    sub.close()
            self._subscribers.clear()
            if self._conn is not None:
                with suppress(Exception):
                    self._conn.close()
                self._conn = None
                self._conn_path = None

    def create_run(
        self,
        conversation_id: str,
        mode: str,
        review_mode: str = "peer",
        *,
        publish_started: bool = False,
    ) -> str:
        """Create and persist a new run in running state."""
        run_id = str(uuid.uuid4())
        now = _utc_now()
        with self._lock, self._get_connection() as conn:
            conn.execute(
                """
                INSERT INTO runs (
                    id, conversation_id, mode, review_mode, status,
                    created_at, updated_at, error, result_json
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, NULL, NULL)
                """,
                (run_id, conversation_id, mode, review_mode, "running", now, now),
            )
            if publish_started:
                _insert_event(
                    conn, run_id, {"type": "run_started", "run_id": run_id}, now
                )
        return run_id

    def publish_event(self, run_id: str, event: dict[str, Any]) -> int:
        """Persist an ordered event and fan out to live subscribers."""
        now = _utc_now()
        with self._lock:
            with self._get_connection() as conn:
                updated = conn.execute(
                    "UPDATE runs SET updated_at = ? WHERE id = ? AND status = 'running'",
                    (now, run_id),
                )
                if not updated.rowcount:
                    raise ValueError("Events can only be published for running runs")
                seq = _insert_event(conn, run_id, event, now)
            subs = self._subscribers.get(run_id)
            if subs:
                item = (seq, copy.deepcopy(event))
                kept = [sub for sub in subs if sub.append(item)]
                if kept:
                    self._subscribers[run_id] = kept
                else:
                    self._subscribers.pop(run_id, None)
        return seq

    def fail_stale_running_runs(self, reason: str = "Server restarted") -> int:
        """Mark any orphaned running runs as failed (e.g. after server restart)."""
        now = _utc_now()
        with self._lock:
            with self._get_connection() as conn:
                rows = conn.execute(
                    """
                    UPDATE runs
                    SET status = 'failed', updated_at = ?, error = COALESCE(error, ?)
                    WHERE status = 'running'
                    RETURNING id, error
                    """,
                    (now, reason),
                ).fetchall()
                events = {}
                for row in rows:
                    rid = row["id"]
                    event = {"type": "error", "message": row["error"]}
                    events[rid] = (_insert_event(conn, rid, event, now), event)
            for rid, item in events.items():
                subs = self._subscribers.pop(rid, [])
                for sub in subs:
                    sub.append(item)
                    sub.close()
            return len(events)

    def complete_run(
        self,
        run_id: str,
        status: str,
        result: dict[str, Any] | None = None,
        error: str | None = None,
        terminal_event: dict[str, Any] | None = None,
    ) -> None:
        """Atomically persist terminal state and event, then close subscribers."""
        if status not in _TERMINAL_STATUSES:
            raise ValueError(f"Invalid terminal run status: {status}")
        now = _utc_now()
        result_json = (
            json.dumps(result, ensure_ascii=False) if result is not None else None
        )
        with self._lock:
            with self._get_connection() as conn:
                updated = conn.execute(
                    """
                    UPDATE runs
                    SET status = ?, updated_at = ?, error = ?, result_json = ?
                    WHERE id = ? AND status = 'running'
                    """,
                    (status, now, error, result_json, run_id),
                )
                if not updated.rowcount:
                    return
                terminal_item = None
                if terminal_event is not None:
                    terminal_item = (
                        _insert_event(conn, run_id, terminal_event, now),
                        copy.deepcopy(terminal_event),
                    )
            subs = self._subscribers.pop(run_id, [])
            for sub in subs:
                if terminal_item is not None:
                    sub.append(terminal_item)
                sub.close()

    def _row_to_run_dict(
        self, conn: sqlite3.Connection, row: sqlite3.Row
    ) -> dict[str, Any]:
        last_seq_row = conn.execute(
            "SELECT COALESCE(MAX(seq), 0) AS last_seq FROM run_events WHERE run_id = ?",
            (row["id"],),
        ).fetchone()
        last_seq = int(last_seq_row["last_seq"]) if last_seq_row is not None else 0
        result = (
            json.loads(row["result_json"]) if row["result_json"] is not None else None
        )
        return {
            "id": row["id"],
            "conversation_id": row["conversation_id"],
            "mode": row["mode"],
            "review_mode": row["review_mode"],
            "status": row["status"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "error": row["error"],
            "result": result,
            "last_seq": last_seq,
        }

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        """Return run metadata, last_seq, and parsed result if present."""
        with self._lock:
            conn = self._get_connection()
            row = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
            if row is None:
                return None
            return self._row_to_run_dict(conn, row)

    def get_active_or_latest_run(self, conversation_id: str) -> dict[str, Any] | None:
        """Return the active run for a conversation, or its most recent run."""
        with self._lock:
            conn = self._get_connection()
            row = conn.execute(
                """
                SELECT * FROM runs
                WHERE conversation_id = ? AND status = 'running'
                ORDER BY created_at DESC, rowid DESC
                LIMIT 1
                """,
                (conversation_id,),
            ).fetchone()
            if row is None:
                row = conn.execute(
                    """
                    SELECT * FROM runs
                    WHERE conversation_id = ?
                    ORDER BY created_at DESC, rowid DESC
                    LIMIT 1
                    """,
                    (conversation_id,),
                ).fetchone()
            if row is None:
                return None
            return self._row_to_run_dict(conn, row)

    async def stream_events(
        self,
        run_id: str,
        after_seq: int = 0,
        *,
        keepalive_interval: float = _STREAM_KEEPALIVE_SECONDS,
    ) -> AsyncGenerator[tuple[int, dict[str, Any]] | tuple[None, None]]:
        """Replay persisted events after `after_seq`, then stream live events."""
        loop = asyncio.get_running_loop()
        subscription = None

        with self._lock:
            conn = self._get_connection()
            run_row = conn.execute(
                "SELECT status FROM runs WHERE id = ?", (run_id,)
            ).fetchone()
            if run_row is None:
                return
            rows = conn.execute(
                """
                SELECT seq, payload_json
                FROM run_events
                WHERE run_id = ? AND seq > ?
                ORDER BY seq ASC
                """,
                (run_id, after_seq),
            ).fetchall()
            replayed = [
                (int(row["seq"]), json.loads(row["payload_json"])) for row in rows
            ]
            if run_row["status"] not in _TERMINAL_STATUSES:
                subscription = _Subscription(loop)
                self._subscribers[run_id].append(subscription)

        last_yielded_seq = after_seq
        try:
            for seq, payload in replayed:
                last_yielded_seq = seq
                yield seq, payload

            if subscription is None:
                return

            while True:
                with self._lock:
                    if subscription.events:
                        item = subscription.events.popleft()
                    elif subscription.closed:
                        break
                    else:
                        subscription.ready.clear()
                        item = None
                if item is not None:
                    seq, payload = item
                    if seq > last_yielded_seq:
                        last_yielded_seq = seq
                        yield seq, payload
                    continue

                try:
                    await asyncio.wait_for(
                        subscription.ready.wait(), keepalive_interval
                    )
                except TimeoutError:
                    with self._lock:
                        conn = self._get_connection()
                        status_row = conn.execute(
                            "SELECT status FROM runs WHERE id = ?", (run_id,)
                        ).fetchone()
                        if (
                            status_row is None
                            or status_row["status"] in _TERMINAL_STATUSES
                        ):
                            tail_rows = (
                                conn.execute(
                                    """
                                    SELECT seq, payload_json
                                    FROM run_events
                                    WHERE run_id = ? AND seq > ?
                                    ORDER BY seq ASC
                                    """,
                                    (run_id, last_yielded_seq),
                                ).fetchall()
                                if status_row is not None
                                else []
                            )
                            replayed_tail = [
                                (int(r["seq"]), json.loads(r["payload_json"]))
                                for r in tail_rows
                            ]
                        else:
                            replayed_tail = None
                    if replayed_tail is not None:
                        for seq, payload in replayed_tail:
                            last_yielded_seq = seq
                            yield seq, payload
                        break
                    yield None, None
                    continue
        finally:
            if subscription is not None:
                with self._lock:
                    subs = self._subscribers.get(run_id)
                    if subs and subscription in subs:
                        subs.remove(subscription)
                        if not subs:
                            self._subscribers.pop(run_id, None)

    def delete_runs_for_conversation(self, conversation_id: str) -> None:
        """Delete all persisted runs and events for a conversation."""
        with self._lock:
            with self._get_connection() as conn:
                conn.execute(
                    "DELETE FROM run_events WHERE run_id IN "
                    "(SELECT id FROM runs WHERE conversation_id = ?)",
                    (conversation_id,),
                )
                rows = conn.execute(
                    "DELETE FROM runs WHERE conversation_id = ? RETURNING id",
                    (conversation_id,),
                ).fetchall()
            for row in rows:
                for sub in self._subscribers.pop(row["id"], []):
                    sub.close()

    def delete_all_runs(self) -> None:
        """Delete all persisted runs and events."""
        with self._lock:
            with self._get_connection() as conn:
                conn.execute("DELETE FROM run_events")
                conn.execute("DELETE FROM runs")
            for subs in self._subscribers.values():
                for sub in subs:
                    sub.close()
            self._subscribers.clear()


run_manager = RunManager()


def reset_run_manager() -> None:
    """Reset the module-level RunManager singleton (primarily for tests)."""
    run_manager.reset()
