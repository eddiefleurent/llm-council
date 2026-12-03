# Council deliberation

The default council independently answers a task, reviews the candidates for
specific errors and omissions, then synthesizes an answer using the supporting
evidence. Agreement is not treated as proof. Candidate model IDs are omitted from
review and synthesis prompts; models can still self-identify in their answer text.

`backend/reviews.py` contains the versioned policies and review schema. Rankings
are required, with every candidate ranked exactly once from best to worst.
Every stage receives the same context, including attachment text and follow-up
history. Citation annotations returned by OpenRouter are retained and supplied to
synthesis. This preserves provenance; it does not independently verify every URL.
Existing `:online` search configuration continues to apply.

## API

The existing message and message/stream routes accept an optional review mode:

```json
{"content": "Compare these options", "review_mode": "analyst"}
```

- `peer` (default): each council model reviews all candidates.
- `analyst`: the configured chairman performs one review, followed by a separate
  synthesis call. With N panelists, this uses N+2 primary completions instead of
  2N+1. Actual costs depend on tokens, models, search and retries.
- `debate`: runs `peer` reviews, then when reviewers disagree on `#1` and enough
  time remains above the Stage 3 reserve, runs one bounded rebuttal pass for the
  top two candidates before synthesis (otherwise skips with `rebuttal_skipped`).

No default quality advantage is assumed. The API returns each successful review as
`review.evaluation` plus `review.final_ranking`, with `parsed_ranking` and the raw
JSON still available as `ranking`. Mode selection and resumption are backend API features.

POST `/api/conversations/{id}/resume` resumes the latest council turn. Saved
successful stages are reused; an interrupted stage may need to run again. A failed
synthesis retries only synthesis. A successful resume replaces the previous failed
assistant turn, and repeating resume after completion makes no model calls.
Starting a new message discards the old checkpoint. Resume uses the saved model
configuration and input context, not subsequently edited settings. Checkpoints from
an incompatible prompt version are rejected with 409.

Stages are saved before completion events. The final assistant message and its
metadata are saved together. JSON writes use atomic replacement to avoid torn
files. As before, the generation lock is per-process: use one server worker with
this file storage implementation. This is not a distributed job queue. Completed
stages survive restart, but unfinished network requests do not. A checkpoint
contains the same potentially sensitive inputs as the conversation history.

## Review contract

Each review must contain two fields and nothing else:

```json
{
  "evaluation": "Your readable critique, including evidence and caveats.",
  "final_ranking": ["Response B", "Response A", "Response C"]
}
```

- `evaluation` must be nonblank text, not an array or object. Plain text and
  Markdown are supported; there are no required sections or finding categories.
  The UI renders it with ReactMarkdown and remark-gfm. This does not sanitize
  raw HTML, and links are not independently verified.
- `final_ranking` must contain every candidate exactly once, ordered best to
  worst with no ties. There is no empty-ranking exception.
- The request JSON schema supplies candidate-specific label enums and item-count
  limits. Local Pydantic validation enforces field types, nonblank text, unique
  complete rankings, and rejects extra fields. Provider support for uniqueness
  constraints varies; local validation is required even with structured outputs.
- Unsupported provider capabilities fall back to prompt instructions only, never
  to relaxed local acceptance. Invalid reviews are excluded from synthesis, but
  valid reviews from other models still contribute.
- Saved conversations retain their original review payloads. New `evaluation`
  text is preferred for display; older findings JSON remains readable without
  interpreting its findings as ranking explanations.
- Prompt version `evidence-v3` invalidates old checkpoints; it does not migrate
  historical messages or rewrite old runtime records. Saved Stage 3 responses
  keep their original inputs.

## Limits and telemetry

- Each model call has a 300-second total deadline (`OPENROUTER_CALL_TIMEOUT`),
  including retries and waits. Responses stream; an attempt that goes 60
  seconds without receiving any data (`OPENROUTER_STALL_TIMEOUT`) counts as
  stalled and may retry within the call deadline. Provider keep-alive frames
  count as data, so slow-but-progressing generations stay alive.
- The council pipeline has a 900-second deadline across all stages
  (`COUNCIL_DEADLINE_SECONDS`). A resume gets a fresh deadline. Context
  summarization is separately bounded to 60 seconds.
- Title generation has a 30-second deadline and 128 output tokens. Panel and
  review outputs default to 8192-token limits, rebuttals to 2048, and synthesis
  to 12288 (clamped to fit each model's context length). These limits also
  constrain reasoning tokens where the provider counts them toward completion.
- Input size is checked against model catalog context lengths, reserving output
  capacity. If discovery is unavailable, the conservative fallback is 32000.
- Context preparation scales dynamically up to 128000 estimated tokens from the
  cached catalog's minimum model context length, using output and council reserves
  and a floor for tight context windows. It falls back to 48000 when no fresh
  catalog is cached. A UTF-8 byte
  heuristic (`ceil(utf8_bytes / 3.5) + 8`) is used instead of a model-specific
  tokenizer. Evidence is never silently trimmed to make an oversized stage fit.
- Older history is summarized in chunks, preserving explicit constraints, facts,
  decisions, rejected options, and unresolved questions. Recent turns are retained
  verbatim when they fit. Summaries are model-generated and can still lose detail;
  failed/truncated summaries retain original source chunks and fail explicitly if
  the result cannot fit.
- Successful calls retain `usage`, `generation_id`, `latency_seconds`, `attempts`,
  `finish_reason`, `truncated`, and `annotations`. Empty text is a failure. Failed
  calls include latency; billing for timed-out attempts may be unknown.
- Structured outputs use OpenRouter JSON Schema only when model discovery advertises
  support, with `require_parameters` routing. All reviews are validated locally.
  The schema is built for the current candidate labels and does not affect other runs.
  When discovery lacks support, the same schema and requirements are included in the
  prompt and reviews are still validated locally.

## Comparing quality

Run the opt-in **paid** evaluation command from the repository root:

```bash
uv run python -m scripts.evaluate_council \
  --cases tests/evals/council_cases.json \
  --output /tmp/council-comparison.jsonl \
  --models YOUR_PANEL_MODEL_1 YOUR_PANEL_MODEL_2 \
  --chairman YOUR_CHAIRMAN_MODEL
```

Modes are `chairman`, `legacy`, `peer`, and `analyst`; `--modes` selects a subset.
`--web` enables the existing search setting. Use the same models across modes.
Legacy uses frozen original Stage 2/3 prompt templates, including its latest-query
context limitation, with the new transport limits/telemetry. It is a prompt/pipeline
baseline, not an exact reconstruction of historical provider behavior.

Add real tasks as JSON objects containing `id`, OpenAI-style `messages`, and an
explicit `rubric`. The supplied cases cover prior constraints, conflicting source
records and a correct minority position. Outputs include answers, per-call usage,
latency, automated sanity checks and blank human scoring fields. Automated checks
flag incomplete runs, empty answers and model errors; pass `--fail-on-checks` to
make those checks gate the command. Score correctness, constraint adherence,
citation support and usefulness on a consistent 0–4 scale. Blind the mode labels
while judging; repeat runs before drawing conclusions. Unit tests establish
behavior and recovery, not answer-quality gains.

Results are flushed after each mode to a new JSONL file. Missing cost data is
marked incomplete, never assumed to be free. Reported cost is only known returned
usage; timeout/retry charges can be missing. Title and summary costs are excluded
because the harness accepts already-prepared messages. No paid evaluation is run
by the default test suite.

For a small paid smoke test of the live OpenRouter path, run the opt-in pytest
suite with real credentials:

```bash
RUN_LIVE_OPENROUTER=1 OPENROUTER_API_KEY=... uv run pytest tests/live -m live
```

The live suite checks model discovery, a chairman-direct call, and one analyst
council run using cheap preferred models unless `LIVE_COUNCIL_MODELS` and
`LIVE_CHAIRMAN_MODEL` are set. It is skipped unless `RUN_LIVE_OPENROUTER=1` and a
real key are present.

Design references:
- [OpenRouter Fusion](https://openrouter.ai/docs/guides/routing/routers/fusion-router)
- [OpenRouter structured outputs](https://openrouter.ai/docs/guides/features/structured-outputs)
