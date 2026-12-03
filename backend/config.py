"""Configuration for the LLM Council."""

import os
from typing import Any

from dotenv import load_dotenv

load_dotenv()

# OpenRouter API key
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY")

# Validate API key at startup
if not OPENROUTER_API_KEY:
    raise ValueError(
        "OPENROUTER_API_KEY is not set. "
        "Please create a .env file with your API key: OPENROUTER_API_KEY=sk-or-v1-..."
    )

# Default council members - list of OpenRouter model identifiers
# These are used when no custom council is configured
DEFAULT_COUNCIL_MODELS = [
    "google/gemini-4-argon",
    "~anthropic/claude-opus-latest",
    "~x-ai/grok-latest",
]

# Default chairman model - synthesizes final response
DEFAULT_CHAIRMAN_MODEL = "google/gemini-4-argon"

# OpenRouter API endpoint
OPENROUTER_API_URL = "https://openrouter.ai/api/v1/chat/completions"

# Total deadline (seconds) for one model call across all retry attempts.
OPENROUTER_CALL_TIMEOUT = float(os.getenv("OPENROUTER_CALL_TIMEOUT", "300"))

# Max seconds a streamed response may go without real model output/progress
# before the attempt counts as stalled and is retried. SSE keep-alive comments
# (": OPENROUTER PROCESSING") do not reset this timer, so a wedged upstream
# worker is retried instead of burning the full call deadline.
OPENROUTER_STALL_TIMEOUT = float(os.getenv("OPENROUTER_STALL_TIMEOUT", "60"))

# Max seconds to wait for the first real model output (content or reasoning)
# before treating a keep-alive-only stream as wedged and retrying.
OPENROUTER_FIRST_TOKEN_TIMEOUT = float(
    os.getenv("OPENROUTER_FIRST_TOKEN_TIMEOUT", "90")
)

# Default reasoning effort sent to OpenRouter for models that advertise
# unified reasoning support ("low", "medium", "high", or "off" to omit).
_VALID_REASONING_EFFORTS = frozenset({"low", "medium", "high", "off"})
_raw_reasoning_effort = (
    os.getenv("OPENROUTER_REASONING_EFFORT", "medium").strip().lower()
)
OPENROUTER_REASONING_EFFORT = (
    _raw_reasoning_effort
    if _raw_reasoning_effort in _VALID_REASONING_EFFORTS
    else "medium"
)

# End-to-end deadline (seconds) for a full 3-stage council run.
COUNCIL_DEADLINE_SECONDS = float(os.getenv("COUNCIL_DEADLINE_SECONDS", "900"))

# Data directory for conversation storage
DATA_DIR = "data/conversations"

# Council configuration storage file
COUNCIL_CONFIG_FILE = "data/council_config.json"


def _normalize_council_models(value) -> list[str]:
    """
    Normalize and validate council models value.
    Returns a defensive copy to prevent mutation of defaults.
    Treats empty lists or lists with non-string/blank entries as invalid.
    """
    # Must be non-empty list with all non-empty strings
    if (
        isinstance(value, list)
        and value
        and all(isinstance(m, str) and m.strip() for m in value)
    ):
        return list(value)  # Return a copy
    return list(DEFAULT_COUNCIL_MODELS)  # Return a copy of defaults


def get_council_config() -> dict[str, Any]:
    """
    Get the current council configuration.

    Returns a dict with:
    - council_models: List of model IDs for the council (defensive copy)
    - chairman_model: Model ID for the chairman
    - web_search_enabled: Whether to use :online variant for web search
    """
    import json

    # Try to load from config file
    if os.path.exists(COUNCIL_CONFIG_FILE):
        try:
            with open(COUNCIL_CONFIG_FILE) as f:
                config = json.load(f)

                # Validate chairman_model - must be non-empty string
                chairman = config.get("chairman_model")
                if not isinstance(chairman, str) or not chairman.strip():
                    chairman = DEFAULT_CHAIRMAN_MODEL

                # Web search defaults to False if not present
                web_search_enabled = config.get("web_search_enabled", False)
                if not isinstance(web_search_enabled, bool):
                    web_search_enabled = False

                return {
                    "council_models": _normalize_council_models(
                        config.get("council_models")
                    ),
                    "chairman_model": chairman,
                    "web_search_enabled": web_search_enabled,
                }
        except OSError, json.JSONDecodeError:
            pass

    # Return defaults (defensive copies)
    return {
        "council_models": list(DEFAULT_COUNCIL_MODELS),
        "chairman_model": DEFAULT_CHAIRMAN_MODEL,
        "web_search_enabled": False,
    }


def apply_online_variant(model_id: str) -> str:
    """
    Apply the :online variant to a model ID for web search capability.

    According to OpenRouter docs, append ':online' to any model ID to enable
    real-time web search capabilities.

    Args:
        model_id: The base model ID (e.g., "openai/gpt-5.2")

    Returns:
        Model ID with :online suffix (e.g., "openai/gpt-5.2:online")
    """
    if not model_id:
        return model_id
    # Don't double-apply the suffix
    if model_id.endswith(":online"):
        return model_id
    return f"{model_id}:online"


def get_effective_models(
    council_models: list[str] | None = None,
    chairman_model: str | None = None,
    web_search_enabled: bool | None = None,
) -> dict[str, list[str] | str | bool]:
    """
    Get effective model IDs with :online suffix applied if web search is enabled.

    Args:
        council_models: List of council model IDs (uses config if None)
        chairman_model: Chairman model ID (uses config if None)
        web_search_enabled: Whether web search is enabled (uses config if None)

    Returns:
        Dict with 'council_models' and 'chairman_model' keys, with :online suffix
        applied if web_search_enabled is True
    """
    config = get_council_config()

    if council_models is None:
        council_models = config.get("council_models")
    council_models = _normalize_council_models(council_models)

    if chairman_model is None:
        chairman_model = config.get("chairman_model")
    if not isinstance(chairman_model, str) or not chairman_model.strip():
        chairman_model = DEFAULT_CHAIRMAN_MODEL
    if web_search_enabled is None:
        web_search_enabled = config["web_search_enabled"]
    if not isinstance(web_search_enabled, bool):
        web_search_enabled = False

    if web_search_enabled:
        council_models = [apply_online_variant(m) for m in council_models]
        chairman_model = apply_online_variant(chairman_model)

    return {
        "council_models": council_models,
        "chairman_model": chairman_model,
        "web_search_enabled": web_search_enabled,
    }


def save_council_config(
    council_models: list[str], chairman_model: str, web_search_enabled: bool = False
) -> None:
    """
    Save council configuration to file.

    Args:
        council_models: List of model IDs for the council
        chairman_model: Model ID for the chairman
        web_search_enabled: Whether to enable web search (:online variant)
    """
    import json
    import tempfile

    # Ensure data directory exists
    dir_path = os.path.dirname(COUNCIL_CONFIG_FILE)
    os.makedirs(dir_path, exist_ok=True)

    config = {
        "council_models": council_models,
        "chairman_model": chairman_model,
        "web_search_enabled": web_search_enabled,
    }

    # Use atomic write: temp file + replace to prevent corruption on crash
    with tempfile.NamedTemporaryFile("w", dir=dir_path, delete=False) as tmp:
        json.dump(config, tmp, indent=2)
        tmp.flush()
        os.fsync(tmp.fileno())
    os.replace(tmp.name, COUNCIL_CONFIG_FILE)
