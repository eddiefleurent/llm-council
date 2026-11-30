# State machines

This is the durable inventory of coordination state that matters for correctness:
persistence, generation admission, checkpoints, retries, streaming, and UI state
that can desynchronize from the backend. It intentionally avoids source line
numbers and one-time audit history; the code remains the source of truth.

## Machine inventory

| Machine | Kind | Primary owners | Durable state | Concurrency guard |
|---------|------|----------------|---------------|-------------------|
| Conversation persistence | explicit + implicit | `backend/storage.py`, `frontend/src/App.jsx` | conversation JSON files | per-conversation generation admission |
| Generation admission / SSE worker | explicit | `backend/main.py` | `active_generations`, worker tasks | `generations_lock` |
| Run lifecycle and event log | explicit | `backend/engine/runs.py`, `backend/main.py` | SQLite `runs` + `run_events` (`runs.db`) | `RunManager` thread lock |
| Council checkpoint pipeline | explicit | `backend/engine/deliberation.py` (`backend/council.py` facade), `backend/storage.py` | `conversation["council_run"]` | one active run per conversation per process |
| Context budgeting | explicit | `backend/context.py` | none | summarization semaphore + 60 s timeout |
| OpenRouter model calls | explicit | `backend/openrouter.py` | none | per-call outer deadline |
| Model discovery cache | explicit | `backend/models.py` | in-process cache | single-flight cache lock |
| Voice transcription | explicit backend + implicit frontend | `backend/transcription.py`, `VoiceButton.jsx` | none durable | retry policy plus recorder state guards |
| Session restore / draft mode | implicit | `frontend/src/App.jsx` | `sessionStorage`, `localStorage` | one-shot mount restore |
| SSE event application | implicit | `frontend/src/App.jsx`, `frontend/src/api.js` | React state | one UI-tracked generation |
| Composer / attachment / config locks | implicit | `ChatInterface.jsx`, `CouncilConfig.jsx` | React state | derived composer lock |
| Stage tab selection | implicit | `Stage1.jsx`, `Stage2.jsx` | React state | derived index clamp |

## Backend invariants

### Conversation persistence

- Conversation IDs are validated against path traversal before file access.
- Updates use temporary files, flush/fsync, and atomic replacement.
- `finish_council_run` writes the assistant message and run metadata together;
  resume either appends a new assistant turn or replaces the failed turn recorded
  in the checkpoint.
- Starting a new user turn invalidates the prior checkpoint.
- A completed checkpoint is retained so repeating resume is a no-op; it is
  discarded by the next user message.
- Deleting one conversation or clearing all conversations is rejected with 409
  while any relevant generation is active.

### Generation admission and streaming

- At most one active generation per conversation is admitted per server process.
- Admission re-checks conversation existence and the active-generation set inside
  `generations_lock`; deleting conversations uses the same lock.
- Stream workers are detached from the SSE response. Workers publish through
  `_RunEventSink` into `RunManager`; the POST response is one subscriber of that
  run's event log. Client disconnect ends the subscription but does not cancel
  model/storage work.
- `active_generations` is released when the worker finishes, not when the HTTP
  stream ends.
- This is not a distributed job queue: use one server worker with file-backed
  storage. Startup recovery assumes no other process owns `running` runs.

### Run lifecycle and event log

```text
create_run ──> running ──"complete" event──────────────> complete
                  │──────"error" event────────────────> failed (sanitized message)
                  │──────worker exits/cancelled first──> failed ("Generation ended without completion",
                  │                                              or "Generation cancelled" if it never ran)
                  └──────found at server startup──────> failed ("Server restarted")
```

- Each streamed send creates one run (`mode`, `review_mode`) and publishes
  `run_started` first. Every event is persisted with a global monotonic `seq`
  before fan-out, and the SSE frame carries it as `id:`.
- Only `complete` and `failed` are terminal; `complete_run` rejects other
  statuses. Terminal transition happens once per sink; later signals are no-ops.
- A council run whose pipeline hit its deadline still ends `complete` at the run
  level; the failure is in `result.metadata.status` and the resumable checkpoint.
- The FastAPI lifespan calls `fail_stale_running_runs()` before serving, so runs
  orphaned by a crash or restart never stay `running`.
- `GET /api/runs/{run_id}/events` replays events with `seq > cursor`, then tails
  live events for non-terminal runs. The cursor is `after_seq` (query) or
  `Last-Event-ID` (header); either must be ASCII digits `<= 2**63 - 1`, else 400.
  Replay and subscription happen under one lock, and duplicate `seq`s are dropped.
- Subscriber queues are bounded (512). On overflow the queue is cleared and
  closed, so the client is disconnected and must reconnect with its last `seq`.
- After 15 s without events the stream re-checks run status in SQLite: terminal
  runs drain remaining events and close; otherwise it sends `: ping`.
- `GET /api/runs/{run_id}` returns status, `last_seq`, and `result`;
  `GET /api/conversations/{id}/active-run` returns the running run, else the
  latest. Deleting conversations deletes their runs and closes subscribers.

### Council checkpoint pipeline

```text
stage1 ──(no successes)──────────────────────────────> stage3 = error result
stage1 ──> stage2 ──(review_mode != debate)──────────> stage3
                 └─(debate)──> rebuttal | rebuttal_skipped ──> stage3
```

- Checkpoints are versioned by `PROMPT_VERSION` (currently `evidence-v3`);
  incompatible checkpoints are rejected instead of resumed.
- Completed stages are reused on resume. Missing stages, and a Stage 3 result
  carrying `error`, run again. A recorded rebuttal or skip reason is not re-run.
- Stage artifacts are persisted before their SSE completion events are emitted.
  Per-model `stage1_model_*` / `stage2_model_*` events stream as calls finish;
  stage results keep deterministic council order.
- Web search (`:online`) applies to Stage 1 only in council mode; reviews,
  rebuttals, and synthesis use base model IDs. Chairman-only mode uses the
  chairman's `:online` variant when enabled.
- Debate mode rebuts only when there are at least two candidates and reviewers'
  top picks disagree; otherwise `rebuttal_skipped` reports `insufficient_candidates`,
  `no_rankings`, or `consensus`. The top two labels are chosen deterministically
  (top-pick presence, tournament, aggregate rank, pick count, label order).
- Rebuttal time is bounded so Stage 3 keeps `min(call timeout, deadline / 3)`;
  if too little remains, rebuttal is skipped with reason `time_budget`.
- Stage 3 streams coalesced `stage3_delta` chunks (flushed at 256 chars or
  100 ms). If a retry follows partial output, buffered deltas are flushed and
  `stage3_reset` tells clients to discard the partial text. Delta/reset callback
  failures are logged and never fail the model call.
- The pipeline has an overall deadline, while each model call has a separate
  outer deadline. A resume receives a fresh pipeline deadline.
- A failed pipeline records a resumable failure when the failure is part of the
  expected model/deadline error path.
- Checkpoints contain the same potentially sensitive inputs as conversation
  history.

### Context budgeting

- The history budget is the smallest known context length among target models,
  minus a 16,384-token output/framing reserve and, for councils, per-member
  Stage 1 plus Stage 3 synthesis reserves; it is capped at 128,000 and falls
  back to 48,000 when no fresh cached catalog exists (`get_cached_catalog()`
  never makes a network call).
- Older history is summarized with the chairman's base model, at most three
  chunks concurrently. Failed summaries keep the original text; exceeding the
  60 s summarization timeout raises `ContextBudgetError`, whose message is safe
  to show to clients.

### OpenRouter calls, model discovery, and transcription

- Model responses stream. Idle stalls, timeouts, rate limits, and transient 5xx
  responses may retry within a single authoritative outer deadline.
- Authentication, payment, not-found, and other permanent failures do not retry.
- Model discovery refreshes are single-flight per process. A failed refresh does
  not partially replace the prior cache.
- Voice transcription retries only transient network/Groq failures; permanent
  auth, request, payment, and permission failures do not retry.

## Frontend invariants

### Session restore and draft mode

- `sessionStorage` distinguishes a fresh browser session from a refresh.
- `localStorage` stores only a persisted, non-draft conversation selection.
- Restore failure falls back to draft mode rather than pointing the composer at
  a missing conversation.
- Draft configuration remains separate until the first message creates the
  conversation; after creation, configuration is scoped to that conversation.

### SSE event application

- Only one generation is actively tracked by the UI at a time.
- Events update only the current conversation's optimistic assistant message.
- `complete` and `error` are terminal for the UI stream and clear the active
  generation after synchronization.
- Backend v2 events (`run_started`, per-model, `rebuttal_*`, `stage3_delta`,
  `stage3_reset`) are accepted and ignored; the UI renders stage completion
  events only and does not yet use the reattachable run stream.
- If the stream ends without a terminal event, the UI synchronizes and clears its
  local active-generation state even though the detached backend worker may still
  be running.

### Composer, attachments, configuration, and tabs

- Send is locked while the current conversation is generating, another
  generation occupies the UI stream, an attachment is uploading, or a destructive
  conversation mutation is in flight.
- Attachment payloads are held in React state until sent; failed uploads restore
  the prior attachment state.
- Configuration edits apply to a draft, one persisted conversation, or—only when
  explicitly requested for eligible new conversations—the global default.
- Stage tab indexes are clamped to the currently available result set so a
  preserved tab selection cannot index past a shorter conversation.

### Voice recorder

- Each recorder session owns its stream and chunks locally.
- Overlapping start/stop transitions are guarded.
- Setup failures after microphone acquisition stop tracks immediately.
- Component unmount releases recorder resources.

## Watch items

These are known design limitations, not confirmed urgent defects:

| Area | Observation | Open design decision |
|------|-------------|----------------------|
| SSE disconnect | The UI can clear its local generation indicator while the detached backend worker still holds the generation lock, so a subsequent send may receive 409 until the worker finishes. | The backend now exposes `active-run` and replayable run events; wire the UI to reattach instead of clearing. |
| Unexpected checkpoint exceptions | `run_full_council` persists expected timeout failures, but unexpected exceptions outside stage error handling can still leave a checkpoint marked `running` (the run record itself becomes `failed`). | Decide whether every pipeline exception should become a resumable failed checkpoint or remain an HTTP 500. |
| Conversation creation atomicity | `create_conversation` writes JSON directly while later updates use atomic replacement. | Align creation with the same atomic-write path. |
| Clear-all partial failures | `delete_all_conversations` reports per-file failures internally, but the API endpoint currently ignores that result. | Decide how partial deletion failures should surface to clients. |
