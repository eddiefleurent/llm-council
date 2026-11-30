# LLM Council

[![Ask DeepWiki](https://deepwiki.com/badge.svg)](https://deepwiki.com/eddiefleurent/llm-council)

![LLM Council](docs/images/header.jpg)

A local web app that queries multiple LLMs through [OpenRouter](https://openrouter.ai/), has them anonymously review and rank each other's responses, and tasks a Chairman model with synthesizing the final answer.

Actively maintained fork of [karpathy/llm-council](https://github.com/karpathy/llm-council), expanded with dynamic model configuration, multi-turn conversations, file attachments, voice input, authentication, and Docker/Unraid deployment.

## Features

- **3-stage deliberation** — independent answers, anonymized peer review with structured JSON rankings, and Chairman synthesis.
- **Dynamic model configuration** — auto-discover models from OpenRouter with pricing and context limits, pick from presets (Flagship, Balanced, Budget, Large Council, Speed), or customize up to 12 council members per conversation.
- **Chairman Direct mode** — switch between full council deliberation and direct Chairman chat for quick follow-ups.
- **Web search, files & voice** — optional `:online` web search per query, file attachments (`txt`, `md`, `pdf`, `json`, `csv` up to 5 MB), and speech-to-text via Groq Whisper.
- **Multi-turn & resilient streaming** — full conversation history with smart summarization; in-progress runs continue server-side if you disconnect or switch conversations.
- **Responsive UI** — dark mode, mobile navigation, one-click copy across all stages, and per-conversation settings.

## How It Works

1. **Stage 1 — Independent responses**: Your prompt (plus conversation context and attachments) is sent to every council member in parallel. Individual answers appear in a tabbed view.
2. **Stage 2 — Anonymous peer review**: Responses are anonymized as `Response A`, `Response B`, etc. Each model critiques factual errors, missing requirements, and disagreements, and returns a complete ranking in enforced JSON. Aggregate rankings are computed using both **mean position averaging** and **Condorcet pairwise tournament** scoring.
3. **Stage 3 — Chairman synthesis**: The Chairman receives all responses, critiques, and aggregate rankings to produce the final answer.

For structured review validation, failure recovery, and API details, see [docs/deliberation.md](docs/deliberation.md).

<details>
<summary><strong>Screenshots</strong> (Stages 1–3 &amp; Model Configuration)</summary>

#### Stage 1: Independent Responses
![Stage 1 - Multiple model responses](docs/images/stage1-responses.png)

#### Stage 2: Anonymous Peer Review
![Stage 2 - Rankings and evaluations](docs/images/stage2-rankings.png)

#### Stage 3: Chairman Synthesis
![Stage 3 - Chairman's final answer](docs/images/stage3-council-final-answer.png)

#### Model Configuration &amp; OpenRouter Discovery
![Model Configuration Panel](docs/images/config-panel.png)
![OpenRouter Providers](docs/images/config-openrouter-labs.png)

</details>

## Quick Start (Docker)

The easiest way to run LLM Council is with the pre-built Docker Hub image (`g0dfather/llm-council:latest`).

### Docker Compose

```bash
git clone https://github.com/eddiefleurent/llm-council.git
cd llm-council

cp deploy/.env.example deploy/.env
# Add your OPENROUTER_API_KEY to deploy/.env

docker compose up -d

# Print the one-click login link and open it in your browser
docker exec llm-council cat data/api_url
```

Conversations, model defaults, and the generated API token are persisted in `./data`.

### Docker Run

```bash
docker run -d \
  --name llm-council \
  -p 127.0.0.1:5173:5173 \
  -p 127.0.0.1:8001:8001 \
  -v ./data:/app/data \
  -e OPENROUTER_API_KEY=sk-or-v1-your-key-here \
  --restart unless-stopped \
  g0dfather/llm-council:latest
```

### Environment Variables

| Variable | Required | Description |
| --- | --- | --- |
| `OPENROUTER_API_KEY` | Yes | API key from [openrouter.ai](https://openrouter.ai/) |
| `GROQ_API_KEY` | No | Free key from [console.groq.com](https://console.groq.com/) for voice transcription |
| `LLM_COUNCIL_API_TOKEN` | No | Custom password for the `/api` bearer token (auto-generated into `data/api_token` if unset) |
| `LLM_COUNCIL_AUTH_DISABLED` | No | Set to `1` to disable API token auth on trusted networks only |
| `LLM_COUNCIL_CORS_ORIGINS` | No | Comma-separated browser origins (default: `http://localhost:5173,http://127.0.0.1:5173`) |
| `LLM_COUNCIL_HOST` | No | Backend bind address when running locally (default: `127.0.0.1`) |

For Unraid installation, see [docs/unraid.md](docs/unraid.md). For reverse proxies, updates, and troubleshooting, see [docs/deployment.md](docs/deployment.md).

## Security & Network Access

LLM Council is built for local self-hosting, not direct exposure to the public internet. Because the backend holds your conversation history and spends your OpenRouter credits, it is locked down by default:

- **API token**: Every `/api` request requires `Authorization: Bearer <token>` (separate from your OpenRouter key). Set `LLM_COUNCIL_API_TOKEN` to a password of your choice, or leave it unset to auto-generate one and use the login link in `data/api_url` (also printed on startup).
- **Loopback only**: `python -m backend.main` binds `127.0.0.1` and `docker-compose.yml` publishes ports on `127.0.0.1` only.
- **CORS allowlist**: Only origins in `LLM_COUNCIL_CORS_ORIGINS` may call the API from a browser.
- **LAN access (opt-in)**: Remove the `127.0.0.1:` prefixes in `docker-compose.yml` (or `docker run -p 5173:5173 -p 8001:8001`) and set `LLM_COUNCIL_CORS_ORIGINS` to your LAN UI URL (e.g. `http://192.168.1.50:5173`).

Review [docs/security.md](docs/security.md) before enabling network access.

## Local Development

Requires **Python 3.14+**, [uv](https://docs.astral.sh/uv/), and **Node.js** with **pnpm**.

### Setup

```bash
# Install backend (including dev tools) and frontend dependencies
make dev-install
cd frontend && pnpm install && cd ..

# Configure API keys in a root .env file
cat <<'EOF' > .env
OPENROUTER_API_KEY=sk-or-v1-...
# GROQ_API_KEY=gsk_...  # Optional: voice transcription
EOF
```

### Run

```bash
# Start backend (port 8001) and frontend (port 5173) together
make run
# or: ./start.sh
```

Or run them in separate terminals with `make run-backend` (`uv run python -m backend.main`) and `make run-frontend` (`cd frontend && pnpm run dev`), then open the `http://localhost:5173/?token=...` link printed by the backend.

Models are configured in the UI via the composer's gear icon (saved to `data/council_config.json`, defaults in `backend/config.py`).

### Testing & Code Quality

```bash
make all                  # Run typecheck, lint, format-check, and pytest
make lint                 # Ruff lint check (make lint-fix to auto-fix)
make format               # Ruff format (make format-check to verify)
make typecheck            # Pyright type check
make test                 # Backend pytest suite (make test-cov for coverage)
make pre-commit-install   # Install pre-commit hooks

# Frontend
cd frontend
pnpm lint                 # ESLint
pnpm test                 # Unit tests (preset validation)
pnpm test:e2e             # Playwright smoke tests (mocked API)
```

Live OpenRouter evaluation checks are opt-in and spend credits; see [docs/deliberation.md](docs/deliberation.md).

## Tech Stack & Documentation

**Stack**: FastAPI (Python 3.14+), async `httpx`, OpenRouter API, React + Vite, JSON file storage in `data/conversations/`, `uv` + `pnpm`.

- [docs/deliberation.md](docs/deliberation.md) — Stage 2/3 prompting, structured review validation, and evaluation checks
- [docs/state-machines.md](docs/state-machines.md) — Backend and streaming state machines
- [docs/security.md](docs/security.md) — Threat model and network hardening guidance
- [docs/deployment.md](docs/deployment.md) — Docker deployment, updates, and troubleshooting
- [docs/unraid.md](docs/unraid.md) — Unraid template and Compose setup

## License

[MIT](LICENSE)
