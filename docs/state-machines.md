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
| Council checkpoint pipeline | explicit | `backend/council.py`, `backend/storage.py` | `conversation["council_run"]` | one active run per conversation per process |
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
- Stream workers are detached from the SSE response. Client disconnect stops the
  queue consumer but does not cancel model/storage work.
- `active_generations` is released when the worker finishes, not when the HTTP
  stream ends.
- This is not a distributed job queue: use one server worker with file-backed
  storage.

### Council checkpoint pipeline

- Checkpoints are versioned by prompt contract; incompatible checkpoints are
  rejected instead of resumed.
- Completed stages are reused on resume. Missing or failed stages run again.
- Stage artifacts are persisted before their SSE completion events are emitted.
- The pipeline has an overall deadline, while each model call has a separate
  outer deadline. A resume receives a fresh pipeline deadline.
- A failed pipeline records a resumable failure when the failure is part of the
  expected model/deadline error path.
- Checkpoints contain the same potentially sensitive inputs as conversation
  history.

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
| SSE disconnect | The UI can clear its local generation indicator while the detached backend worker still holds the generation lock, so a subsequent send may receive 409 until the worker finishes. | Add a generation-status endpoint or choose a different UI recovery tradeoff. |
| Unexpected checkpoint exceptions | `run_full_council` persists expected timeout failures, but unexpected exceptions outside stage error handling can still leave a checkpoint marked `running`. | Decide whether every pipeline exception should become a resumable failed checkpoint or remain an HTTP 500. |
| Conversation creation atomicity | `create_conversation` writes JSON directly while later updates use atomic replacement. | Align creation with the same atomic-write path. |
| Clear-all partial failures | `delete_all_conversations` reports per-file failures internally, but the API endpoint currently ignores that result. | Decide how partial deletion failures should surface to clients. |
