"""FastAPI backend for LLM Council."""

import asyncio
import json
import logging
import os
import re
import uuid
from contextlib import asynccontextmanager, suppress
from typing import Any, Literal

from anyio import to_thread
from fastapi import Depends, FastAPI, File, Header, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, model_validator

from . import storage
from .config import (
    DEFAULT_CHAIRMAN_MODEL,
    DEFAULT_COUNCIL_MODELS,
    get_council_config,
    save_council_config,
)
from .context import ContextBudgetError, build_context_messages, compute_context_budget
from .council import (
    chairman_direct_response,
    generate_conversation_title,
    run_full_council,
)
from .engine import run_manager
from .file_ingestion import (
    AttachmentPayload,
    build_attachment_context_block,
    extract_attachment_payload,
)
from .models import (
    get_available_models,
    get_cached_catalog,
    get_models_for_provider,
    get_models_grouped_by_provider,
    validate_model_ids,
)
from .reviews import PROMPT_VERSION
from .security import (
    MAX_COUNCIL_MODELS,
    auth_disabled,
    get_cors_origins,
    require_api_token,
    write_login_link,
)
from .transcription import GroqNotConfiguredError, transcribe_audio

logger = logging.getLogger(__name__)

# Per-process registry to prevent overlapping detached workers for one
# conversation from interleaving storage writes.
active_generations: set[str] = set()
generations_lock = asyncio.Lock()
_background_tasks: set[asyncio.Task] = set()


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan handler for startup and shutdown events."""
    # Startup: Fail any runs left in running state from a previous process
    stale_count = run_manager.fail_stale_running_runs()
    if stale_count:
        logger.warning(
            "Marked %d stale running run(s) as failed on startup", stale_count
        )

    # Log configuration
    config = get_council_config()
    print("\n" + "=" * 60)
    print("LLM Council Configuration")
    print("=" * 60)
    print(f"Council Models ({len(config['council_models'])} members):")
    for i, model in enumerate(config["council_models"], 1):
        print(f"  {i}. {model}")
    print(f"\nChairman Model: {config['chairman_model']}")
    origins = get_cors_origins()
    link_path = write_login_link(origins[0])
    print(f"\nTo open the UI, use the login link in {link_path}")
    print("  (e.g. `cat data/api_url` or `docker exec llm-council cat data/api_url`)")
    if auth_disabled():
        print(
            "WARNING: API auth is disabled (LLM_COUNCIL_AUTH_DISABLED) — "
            "anyone who can reach the API port can use it."
        )
    print(f"Allowed CORS origins: {', '.join(origins)}")
    print("=" * 60 + "\n")
    yield
    # Shutdown: Nothing to clean up currently


app = FastAPI(
    title="LLM Council API",
    lifespan=lifespan,
    dependencies=[Depends(require_api_token)],
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=get_cors_origins(),
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "DELETE"],
    allow_headers=["Authorization", "Content-Type", "Last-Event-ID"],
)


class CreateConversationRequest(BaseModel):
    """Request to create a new conversation."""

    council_models: list[str] | None = None
    chairman_model: str | None = None
    web_search_enabled: bool | None = None


class SendMessageRequest(BaseModel):
    """Request to send a message in a conversation."""

    content: str
    mode: Literal["council", "chairman"] = (
        "council"  # "council" (full 3-stage) or "chairman" (direct chairman only)
    )
    review_mode: Literal["peer", "analyst", "debate"] = "peer"
    attachment: AttachmentPayload | None = None

    @model_validator(mode="after")
    def validate_has_content_or_attachment(self):
        if self.content.strip() or self.attachment is not None:
            return self
        raise ValueError("Message cannot be empty. Add text or attach a file.")


class UpdateCouncilConfigRequest(BaseModel):
    """Request to update council configuration."""

    council_models: list[str]
    chairman_model: str
    web_search_enabled: bool = False


class ConversationMetadata(BaseModel):
    """Conversation metadata for list view."""

    id: str
    created_at: str
    title: str
    message_count: int


class Conversation(BaseModel):
    """Full conversation with all messages."""

    id: str
    created_at: str
    title: str
    messages: list[dict[str, Any]]


@app.get("/")
async def root():
    """Health check endpoint."""
    return {"status": "ok", "service": "LLM Council API"}


@app.get("/api/debug/config")
async def debug_config():
    """Debug endpoint showing current configuration."""
    config = get_council_config()
    return {
        "council_models": config["council_models"],
        "chairman_model": config["chairman_model"],
        "model_count": len(config["council_models"]),
        "config_file_exists": os.path.exists("data/council_config.json"),
    }


# ============================================================================
# Model Discovery Endpoints
# ============================================================================


@app.get("/api/models")
async def list_models():
    """
    Get all available models from OpenRouter, grouped by provider.

    Returns providers sorted with priority providers first (OpenAI, Anthropic, etc.),
    with models within each provider sorted by creation date (newest first).
    """
    try:
        return await get_models_grouped_by_provider()
    except Exception as e:
        logger.exception("Failed to fetch models from OpenRouter")
        raise HTTPException(
            status_code=502, detail=f"Failed to fetch models: {e!s}"
        ) from e


@app.get("/api/models/{provider_id}")
async def list_models_for_provider(provider_id: str):
    """
    Get models for a specific provider.

    Args:
        provider_id: Provider identifier (e.g., "anthropic", "openai")

    Returns list of models sorted by creation date (newest first).
    """
    try:
        models = await get_models_for_provider(provider_id)
        if not models:
            raise HTTPException(
                status_code=404, detail=f"Provider '{provider_id}' not found"
            )
        return {"provider": provider_id, "models": models}
    except HTTPException:
        raise
    except Exception as e:
        logger.exception(f"Failed to fetch models for provider {provider_id}")
        raise HTTPException(
            status_code=502, detail=f"Failed to fetch models: {e!s}"
        ) from e


@app.post("/api/models/refresh")
async def refresh_models():
    """
    Force refresh the models cache from OpenRouter.

    Useful when new models are added to OpenRouter.
    """
    try:
        from .models import get_available_models

        cache = await get_available_models(force_refresh=True)
        return {"status": "ok", "total_models": len(cache.models)}
    except Exception as e:
        logger.exception("Failed to refresh models cache")
        raise HTTPException(
            status_code=502, detail=f"Failed to refresh models: {e!s}"
        ) from e


# ============================================================================
# Voice Transcription Endpoint
# ============================================================================


@app.post("/api/transcribe")
async def transcribe_voice(audio: UploadFile = File(...)):
    """
    Transcribe audio using Groq's Whisper API.

    Accepts audio files (webm, mp3, m4a, wav, etc.) and returns transcribed text.
    Returns 503 with setup instructions if GROQ_API_KEY is not configured.
    """
    try:
        # Limit file size (Groq's limit is 25MB) while reading
        max_size = 25 * 1024 * 1024
        chunks: list[bytes] = []
        size = 0
        while True:
            chunk = await audio.read(1024 * 1024)  # 1MB chunks
            if not chunk:
                break
            size += len(chunk)
            if size > max_size:
                raise HTTPException(
                    status_code=413, detail="Audio file too large (max 25MB)"
                )
            chunks.append(chunk)

        audio_data = b"".join(chunks)
        if not audio_data:
            raise HTTPException(status_code=400, detail="Empty audio file")

        # Transcribe using Groq (offload to thread pool to avoid blocking event loop)
        text = await to_thread.run_sync(
            transcribe_audio, audio_data, audio.filename or "audio.webm"
        )

        return {"text": text}
    except GroqNotConfiguredError as e:
        # Missing API key - return user-friendly message
        logger.warning(f"Voice transcription not configured: {e}")
        raise HTTPException(status_code=503, detail=str(e)) from e
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Failed to transcribe audio")
        raise HTTPException(
            status_code=500, detail=f"Transcription failed: {e!s}"
        ) from e


@app.post("/api/files/extract")
async def extract_file_content(file: UploadFile = File(...)):
    """Extract text content from a supported uploaded file."""
    return (await extract_attachment_payload(file)).model_dump()


# ============================================================================
# Council Configuration Endpoints
# ============================================================================


async def _validate_and_dedupe_models(
    council_models: list[str], chairman_model: str
) -> tuple[list[str], list[str]]:
    """
    Shared validation helper for model configuration.

    Validates non-empty requirements, deduplicates council models,
    checks format (provider/model), and verifies existence in OpenRouter.

    Args:
        council_models: List of council model IDs
        chairman_model: Chairman model ID

    Returns:
        Tuple of (deduplicated_council_models, invalid_formats)

    Raises:
        HTTPException: If validation fails (empty list, invalid formats, or unknown models)
    """
    # Validate non-empty
    if not council_models:
        raise HTTPException(
            status_code=400, detail="At least one council model is required"
        )
    if not chairman_model:
        raise HTTPException(status_code=400, detail="Chairman model is required")

    # Deduplicate council models while preserving order
    seen = set()
    deduped_council_models = []
    for model_id in council_models:
        if model_id not in seen:
            seen.add(model_id)
            deduped_council_models.append(model_id)

    if len(deduped_council_models) > MAX_COUNCIL_MODELS:
        raise HTTPException(
            status_code=400,
            detail=f"At most {MAX_COUNCIL_MODELS} council models are allowed",
        )

    # Validate model ID format (provider/model)
    def validate_model_id_format(model_id: str) -> bool:
        return bool(model_id and re.match(r"^[^/]+/[^/]+$", model_id))

    invalid_formats = []
    for model_id in deduped_council_models:
        if not validate_model_id_format(model_id):
            invalid_formats.append(model_id)
    if not validate_model_id_format(chairman_model):
        invalid_formats.append(chairman_model)

    if invalid_formats:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid model ID format (must be 'provider/model'): {', '.join(invalid_formats)}",
        )

    # Validate models exist in OpenRouter
    try:
        cache = await get_available_models()
        all_models_to_validate = [*deduped_council_models, chairman_model]
        _, invalid_models = validate_model_ids(all_models_to_validate, cache)

        if invalid_models:
            raise HTTPException(
                status_code=400, detail=f"Invalid model(s): {', '.join(invalid_models)}"
            )
    except HTTPException:
        raise
    except Exception as e:
        logger.warning(f"Could not validate models against OpenRouter: {e}")
        # If we can't reach OpenRouter, at least ensure format is correct
        if invalid_formats:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid model ID format (must be 'provider/model'): {', '.join(invalid_formats)}",
            ) from None

    return deduped_council_models, invalid_formats


@app.get("/api/council/config")
async def get_council_configuration():
    """
    Get the current council configuration.

    Returns the list of council models, chairman model, and web search setting.
    """
    config = get_council_config()
    return {
        "council_models": config["council_models"],
        "chairman_model": config["chairman_model"],
        "web_search_enabled": config["web_search_enabled"],
        "defaults": {
            "council_models": DEFAULT_COUNCIL_MODELS,
            "chairman_model": DEFAULT_CHAIRMAN_MODEL,
            "web_search_enabled": False,
        },
    }


@app.put("/api/council/config")
async def update_council_configuration(request: UpdateCouncilConfigRequest):
    """
    Update the council configuration.

    Validates that all model IDs exist in OpenRouter before saving.
    """
    # Use shared validation helper
    deduped_council_models, _ = await _validate_and_dedupe_models(
        request.council_models, request.chairman_model
    )

    # Save the configuration (use deduplicated list)
    save_council_config(
        deduped_council_models, request.chairman_model, request.web_search_enabled
    )

    return {
        "status": "ok",
        "council_models": deduped_council_models,
        "chairman_model": request.chairman_model,
        "web_search_enabled": request.web_search_enabled,
    }


@app.post("/api/council/config/reset")
async def reset_council_configuration():
    """
    Reset council configuration to defaults.
    """
    save_council_config(DEFAULT_COUNCIL_MODELS, DEFAULT_CHAIRMAN_MODEL, False)
    return {
        "status": "ok",
        "council_models": DEFAULT_COUNCIL_MODELS,
        "chairman_model": DEFAULT_CHAIRMAN_MODEL,
        "web_search_enabled": False,
    }


@app.get("/api/conversations", response_model=list[ConversationMetadata])
async def list_conversations():
    """List all conversations (metadata only)."""
    return storage.list_conversations()


@app.delete("/api/conversations")
async def delete_conversations(confirm: bool = False):
    """Delete all conversations from storage. Requires confirm=true query param."""
    if not confirm:
        raise HTTPException(
            status_code=400, detail="Pass ?confirm=true to delete all conversations"
        )
    async with generations_lock:
        if active_generations:
            raise HTTPException(
                status_code=409,
                detail="Cannot delete conversations while responses are in progress.",
            )
        deleted_ids, failures = storage.delete_all_conversations()
        if not failures:
            run_manager.delete_all_runs()
            return {"status": "ok"}
        for conversation_id in deleted_ids:
            run_manager.delete_runs_for_conversation(conversation_id)
        failed_conversations = []
        for failure in failures:
            logger.warning(
                "Failed to delete conversation file %s: %s",
                failure["filename"],
                failure["error"],
            )
            failed_conversations.append(
                {
                    "conversation_id": failure["conversation_id"],
                    "filename": failure["filename"],
                    "error": "Unable to delete conversation file",
                }
            )
    return JSONResponse(
        status_code=207,
        content={
            "status": "partial",
            "deleted_conversation_ids": deleted_ids,
            "failed_conversations": failed_conversations,
        },
    )


@app.delete("/api/conversations/{conversation_id}")
async def delete_conversation(conversation_id: str):
    """Delete a single conversation from storage."""
    async with generations_lock:
        if conversation_id in active_generations:
            raise HTTPException(
                status_code=409,
                detail="Cannot delete a conversation while its response is in progress.",
            )
        try:
            deleted = storage.delete_conversation(conversation_id)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        if deleted:
            run_manager.delete_runs_for_conversation(conversation_id)

    if not deleted:
        raise HTTPException(status_code=404, detail="Conversation not found")

    return {"status": "ok"}


@app.post("/api/conversations", response_model=Conversation)
async def create_conversation(request: CreateConversationRequest):
    """
    Create a new conversation.

    If council_models, chairman_model, or web_search_enabled are provided,
    they will be stored as this conversation's configuration.
    Otherwise, the conversation will use the global config.
    """
    # Validate per-conversation config if provided (using same strict validation as update endpoints)
    validated_council_models = None
    validated_chairman_model = None

    # If both council_models and chairman_model are provided, validate them together
    if request.council_models is not None and request.chairman_model is not None:
        validated_council_models, _ = await _validate_and_dedupe_models(
            request.council_models, request.chairman_model
        )
        validated_chairman_model = request.chairman_model  # Already validated by helper
    # If only council_models provided (without chairman), validate council_models alone
    elif request.council_models is not None:
        # Need a chairman to validate - use global default
        config = get_council_config()
        validated_council_models, _ = await _validate_and_dedupe_models(
            request.council_models, config["chairman_model"]
        )
    # If only chairman_model provided (without council), validate chairman alone
    elif request.chairman_model is not None:
        # Need council models to validate - use global default
        config = get_council_config()
        _, _ = await _validate_and_dedupe_models(
            config["council_models"], request.chairman_model
        )
        validated_chairman_model = request.chairman_model  # Already validated by helper

    # Validate web_search_enabled
    if request.web_search_enabled is not None and not isinstance(
        request.web_search_enabled, bool
    ):
        raise HTTPException(
            status_code=400, detail="web_search_enabled must be a boolean"
        )

    conversation_id = str(uuid.uuid4())
    conversation = storage.create_conversation(
        conversation_id,
        council_models=validated_council_models,
        chairman_model=validated_chairman_model,
        web_search_enabled=request.web_search_enabled,
    )
    return conversation


@app.get("/api/conversations/{conversation_id}", response_model=Conversation)
async def get_conversation(conversation_id: str):
    """Get a specific conversation with all its messages."""
    conversation = storage.get_conversation(conversation_id)
    if conversation is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return conversation


@app.get("/api/conversations/{conversation_id}/config")
async def get_conversation_configuration(conversation_id: str):
    """
    Get the configuration for a specific conversation.

    Returns the conversation's persisted config if available,
    otherwise falls back to global config.
    """
    try:
        config = storage.get_conversation_config(conversation_id)
        return config
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e


@app.put("/api/conversations/{conversation_id}/config")
async def update_conversation_configuration(
    conversation_id: str, request: UpdateCouncilConfigRequest
):
    """
    Update the configuration for a specific conversation.

    This will be used for all future queries within this conversation.
    """
    # Use shared validation helper
    deduped_council_models, _ = await _validate_and_dedupe_models(
        request.council_models, request.chairman_model
    )

    # Update the conversation's config
    try:
        storage.update_conversation_config(
            conversation_id,
            deduped_council_models,
            request.chairman_model,
            request.web_search_enabled,
        )
        return {
            "status": "ok",
            "council_models": deduped_council_models,
            "chairman_model": request.chairman_model,
            "web_search_enabled": request.web_search_enabled,
        }
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e


def _normalize_request_input(
    request: SendMessageRequest,
) -> tuple[str, dict | None]:
    """Return (user_content_for_context, attachment_payload) for a request."""
    attachment_payload = request.attachment.model_dump() if request.attachment else None
    if request.attachment:
        attachment_block = build_attachment_context_block(request.attachment)
        if request.content.strip():
            user_content_for_context = f"{request.content}\n\n{attachment_block}"
        else:
            user_content_for_context = attachment_block
    else:
        user_content_for_context = request.content
    return user_content_for_context, attachment_payload


@app.post("/api/conversations/{conversation_id}/message")
async def send_message(conversation_id: str, request: SendMessageRequest):
    """
    Send a message and get a response.

    Supports two modes:
    - "council" (default): Full 3-stage council process
    - "chairman": Direct chairman-only response for follow-up refinement
    """
    # Validate mode
    if request.mode not in ("council", "chairman"):
        raise HTTPException(
            status_code=400,
            detail=f"Invalid mode: {request.mode}. Must be 'council' or 'chairman'.",
        )

    async with generations_lock:
        if conversation_id in active_generations:
            raise HTTPException(
                status_code=409,
                detail="A response is already being generated for this conversation.",
            )
        conversation = storage.get_conversation(conversation_id)
        if conversation is None:
            raise HTTPException(status_code=404, detail="Conversation not found")
        active_generations.add(conversation_id)

    try:
        # Check if this is the first message
        is_first_message = len(conversation["messages"]) == 0

        user_content_for_context, attachment_payload = _normalize_request_input(request)

        # Add user message
        storage.add_user_message(conversation_id, request.content, attachment_payload)

        title_seed = request.content.strip() or (
            f"File: {request.attachment.filename}" if request.attachment else ""
        )

        # Start title generation in parallel with main work (awaited before return)
        title_task = (
            asyncio.create_task(generate_conversation_title(title_seed))
            if is_first_message
            else None
        )

        try:
            # Get conversation-specific config
            conv_config = storage.get_conversation_config(conversation_id)
            council_models = conv_config["council_models"]
            chairman_model = conv_config["chairman_model"]
            web_search_enabled = conv_config.get("web_search_enabled", False)

            target_models = (
                [chairman_model]
                if request.mode == "chairman"
                else [*council_models, chairman_model]
            )
            max_context_tokens = compute_context_budget(
                target_models,
                catalog=get_cached_catalog(),
                council_size=1 if request.mode == "chairman" else len(council_models),
            )

            # Build context messages from conversation history
            # Re-fetch conversation to get the user message we just added
            conversation = storage.get_conversation(conversation_id)
            if conversation is None:
                raise HTTPException(status_code=404, detail="Conversation not found")
            messages = await build_context_messages(
                conversation["messages"][:-1],  # Exclude the user message we just added
                user_content_for_context,
                max_context_tokens=max_context_tokens,
                summary_model=chairman_model,
            )

            if request.mode == "chairman":
                # Chairman-only mode
                result, errors = await chairman_direct_response(
                    messages,
                    chairman_model=chairman_model,
                    web_search_enabled=web_search_enabled,
                )
                storage.add_chairman_message(
                    conversation_id, result, errors if errors else None
                )
                if title_task:
                    try:
                        title = await title_task
                        storage.update_conversation_title(conversation_id, title)
                    except Exception:
                        logger.exception(
                            "Failed to generate or update conversation title"
                        )
                return {
                    "mode": "chairman",
                    "stage3": result,
                    "errors": errors if errors else [],
                }

            # Full council mode
            (
                stage1_results,
                stage2_results,
                stage3_result,
                metadata,
            ) = await run_full_council(
                messages,
                council_models=council_models,
                chairman_model=chairman_model,
                web_search_enabled=web_search_enabled,
                review_mode=request.review_mode,
                save_checkpoint=lambda state: storage.save_council_checkpoint(
                    conversation_id, state
                ),
            )

            # Add assistant message with all stages and errors
            storage.finish_council_run(
                conversation_id, stage1_results, stage2_results, stage3_result, metadata
            )

            if title_task:
                try:
                    title = await title_task
                    storage.update_conversation_title(conversation_id, title)
                except Exception:
                    logger.exception("Failed to generate or update conversation title")

            # Return the complete response with metadata
            return {
                "mode": "council",
                "stage1": stage1_results,
                "stage2": stage2_results,
                "stage3": stage3_result,
                "metadata": metadata,
            }
        except ContextBudgetError as exc:
            if title_task is not None and not title_task.done():
                title_task.cancel()
                with suppress(asyncio.CancelledError):
                    await title_task
            raise HTTPException(status_code=413, detail=str(exc)) from exc
        except Exception:
            if title_task is not None and not title_task.done():
                title_task.cancel()
                with suppress(asyncio.CancelledError):
                    await title_task
            raise
    finally:
        async with generations_lock:
            active_generations.discard(conversation_id)


@app.post("/api/conversations/{conversation_id}/resume")
async def resume_council(conversation_id: str):
    """Resume the latest council turn using its saved inputs and completed stages."""
    async with generations_lock:
        if conversation_id in active_generations:
            raise HTTPException(status_code=409, detail="Generation already active")
        conversation = storage.get_conversation(conversation_id)
        if conversation is None:
            raise HTTPException(status_code=404, detail="Conversation not found")
        checkpoint = conversation.get("council_run")
        if not checkpoint:
            raise HTTPException(status_code=409, detail="No council run to resume")
        if checkpoint.get("prompt_version") != PROMPT_VERSION:
            raise HTTPException(
                status_code=409, detail="Checkpoint uses an unsupported prompt version"
            )
        active_generations.add(conversation_id)
    try:
        stage1, stage2, stage3, metadata = await run_full_council(
            checkpoint["messages"],
            checkpoint=checkpoint,
            save_checkpoint=lambda state: storage.save_council_checkpoint(
                conversation_id, state
            ),
        )
        storage.finish_council_run(conversation_id, stage1, stage2, stage3, metadata)
        return {
            "mode": "council",
            "stage1": stage1,
            "stage2": stage2,
            "stage3": stage3,
            "metadata": metadata,
        }
    finally:
        async with generations_lock:
            active_generations.discard(conversation_id)


@app.post("/api/conversations/{conversation_id}/message/stream")
async def send_message_stream(conversation_id: str, request: SendMessageRequest):
    """
    Send a message and stream the response.

    Supports two modes:
    - "council" (default): Full 3-stage council process
    - "chairman": Direct chairman-only response for follow-up refinement

    Returns Server-Sent Events as each stage completes.
    """
    # Validate mode
    if request.mode not in ("council", "chairman"):
        raise HTTPException(
            status_code=400,
            detail=f"Invalid mode: {request.mode}. Must be 'council' or 'chairman'.",
        )

    user_content_for_context, attachment_payload = _normalize_request_input(request)

    async with generations_lock:
        if conversation_id in active_generations:
            raise HTTPException(
                status_code=409,
                detail="A response is already being generated for this conversation.",
            )
        conversation = storage.get_conversation(conversation_id)
        if conversation is None:
            raise HTTPException(status_code=404, detail="Conversation not found")
        active_generations.add(conversation_id)

    # Check if this is the first message
    is_first_message = len(conversation["messages"]) == 0

    try:
        run_id = run_manager.create_run(
            conversation_id, request.mode, request.review_mode
        )
        run_manager.publish_event(run_id, {"type": "run_started", "run_id": run_id})
        event_sink = _RunEventSink(run_id)

        if request.mode == "chairman":
            worker_task = asyncio.create_task(
                _run_chairman_stream_worker(
                    conversation_id,
                    request.content,
                    user_content_for_context,
                    attachment_payload,
                    is_first_message,
                    event_sink,
                )
            )
            _attach_active_generation_cleanup(
                worker_task, conversation_id=conversation_id, run_sink=event_sink
            )
            _attach_worker_exception_logger(
                worker_task, conversation_id=conversation_id, mode="chairman"
            )
            return StreamingResponse(
                _stream_run_events(
                    conversation_id,
                    "chairman",
                    run_id,
                    worker_task,
                ),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
            )

        worker_task = asyncio.create_task(
            _run_council_stream_worker(
                conversation_id,
                request.content,
                user_content_for_context,
                attachment_payload,
                is_first_message,
                event_sink,
                request.review_mode,
            )
        )
        _attach_active_generation_cleanup(
            worker_task, conversation_id=conversation_id, run_sink=event_sink
        )
        _attach_worker_exception_logger(
            worker_task, conversation_id=conversation_id, mode="council"
        )
        return StreamingResponse(
            _stream_run_events(
                conversation_id,
                "council",
                run_id,
                worker_task,
            ),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
        )
    except Exception:
        async with generations_lock:
            active_generations.discard(conversation_id)
        raise


@app.get("/api/runs/{run_id}")
async def get_run_status(run_id: str):
    """Get status, metadata, last_seq, and result for a run."""
    run = run_manager.get_run(run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="Run not found")
    return run


_MAX_SQLITE_INT64 = (2**63) - 1


def _parse_seq_param(raw: str, label: str) -> int:
    """Parse a non-negative 64-bit integer sequence cursor strictly from digits."""
    value = raw.strip()
    if not value or not value.isascii() or not value.isdigit():
        raise HTTPException(status_code=400, detail=f"Invalid {label}")
    parsed = int(value)
    if parsed > _MAX_SQLITE_INT64:
        raise HTTPException(status_code=400, detail=f"{label} out of range")
    return parsed


@app.get("/api/runs/{run_id}/events")
async def stream_run_events(
    run_id: str,
    after_seq: str | None = None,
    last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
):
    """Replay missed events and stream live SSE updates for a run."""
    run = run_manager.get_run(run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="Run not found")

    if after_seq is not None:
        start_seq = _parse_seq_param(after_seq, "after_seq")
    elif last_event_id is not None and last_event_id.strip():
        start_seq = _parse_seq_param(last_event_id, "Last-Event-ID header")
    else:
        start_seq = 0

    async def event_generator():
        async for seq, event in run_manager.stream_events(run_id, after_seq=start_seq):
            if event is None:
                yield ": ping\n\n"
            else:
                yield _serialize_sse_event(event, seq=seq)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
    )


@app.get("/api/conversations/{conversation_id}/active-run")
async def get_conversation_active_run(conversation_id: str):
    """Get the active or most recent run for a conversation."""
    conversation = storage.get_conversation(conversation_id)
    if conversation is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return {"run": run_manager.get_active_or_latest_run(conversation_id)}


class _RunEventSink:
    """Queue-compatible sink forwarding worker events into RunManager."""

    def __init__(self, run_id: str) -> None:
        self.run_id = run_id
        self.completed = False
        self.result: dict[str, Any] | None = None

    async def put(self, event: dict[str, Any] | None) -> None:
        if event is None:
            if not self.completed:
                run_manager.complete_run(
                    self.run_id,
                    "failed",
                    error="Generation ended without completion",
                )
                self.completed = True
            return

        event_type = event.get("type")
        if event_type == "complete":
            if not self.completed:
                run_manager.complete_run(
                    self.run_id,
                    "complete",
                    result=self.result,
                    terminal_event=event,
                )
                self.completed = True
            return

        if event_type == "error":
            if not self.completed:
                run_manager.complete_run(
                    self.run_id,
                    "failed",
                    error=event.get("message") or "Generation failed",
                    terminal_event=event,
                )
                self.completed = True
            else:
                run_manager.publish_event(self.run_id, event)
            return

        run_manager.publish_event(self.run_id, event)


def _serialize_sse_event(event: dict[str, Any], seq: int | None = None) -> str:
    """Serialize an event as an SSE frame with optional event ID."""
    if seq is not None:
        return f"id: {seq}\ndata: {json.dumps(event)}\n\n"
    return f"data: {json.dumps(event)}\n\n"


async def _emit_stream_event(event_queue: Any, event: dict[str, Any]) -> None:
    """Queue an SSE event for the active stream client."""
    await event_queue.put(event)


def _attach_active_generation_cleanup(
    worker_task: asyncio.Task[None],
    *,
    conversation_id: str,
    run_sink: _RunEventSink | None = None,
) -> None:
    """Release active-generation tracking when worker exits."""

    def _on_done(task: asyncio.Task[None]) -> None:
        if run_sink is not None and not run_sink.completed:
            error_msg = (
                "Generation cancelled" if task.cancelled() else "Generation failed"
            )
            try:
                run_manager.complete_run(run_sink.run_id, "failed", error=error_msg)
            except Exception:
                logger.exception(
                    "Failed to persist terminal state for run %s", run_sink.run_id
                )
            else:
                run_sink.completed = True

        async def _cleanup():
            async with generations_lock:
                active_generations.discard(conversation_id)

        _cleanup_task = asyncio.create_task(_cleanup())
        _background_tasks.add(_cleanup_task)
        _cleanup_task.add_done_callback(_background_tasks.discard)

    worker_task.add_done_callback(_on_done)


def _attach_worker_exception_logger(
    worker_task: asyncio.Task[None], *, conversation_id: str, mode: str
) -> None:
    """Log unexpected exceptions from detached stream workers."""

    def _on_done(task: asyncio.Task[None]) -> None:
        try:
            task.result()
        except asyncio.CancelledError:
            logger.info(
                "Background %s worker cancelled for conversation %s",
                mode,
                conversation_id,
            )
        except Exception:
            logger.exception(
                "Background %s worker failed for conversation %s",
                mode,
                conversation_id,
            )

    worker_task.add_done_callback(_on_done)


async def _stream_run_events(
    conversation_id: str,
    mode: str,
    run_id: str,
    worker_task: asyncio.Task[None],
):
    """Yield SSE events from RunManager while worker runs in background."""
    try:
        async for seq, event in run_manager.stream_events(run_id, after_seq=0):
            if event is None:
                yield ": ping\n\n"
            else:
                yield _serialize_sse_event(event, seq=seq)
    except asyncio.CancelledError:
        logger.info(
            "Client disconnected from %s stream for conversation %s; "
            "continuing processing in background",
            mode,
            conversation_id,
        )
        raise
    finally:
        if worker_task.done():
            with suppress(asyncio.CancelledError, Exception):
                worker_task.result()


async def _run_chairman_stream_worker(
    conversation_id: str,
    content: str,
    content_for_context: str,
    attachment: dict[str, Any] | None,
    is_first_message: bool,
    event_queue: Any,
):
    """Run chairman-only generation and enqueue stream events."""
    # Initialize title_task before any operation that could raise
    title_task = None
    try:
        # Add user message
        storage.add_user_message(conversation_id, content, attachment)

        # Start title generation in parallel (don't await yet)
        if is_first_message:
            title_seed = content.strip() or (
                f"File: {attachment['filename']}" if attachment else ""
            )
            title_task = asyncio.create_task(generate_conversation_title(title_seed))

        # Get conversation-specific config
        conv_config = storage.get_conversation_config(conversation_id)
        chairman_model = conv_config["chairman_model"]
        web_search_enabled = conv_config.get("web_search_enabled", False)

        # Build context messages from conversation history
        conv = storage.get_conversation(conversation_id)
        if conv is None:
            raise ValueError("Conversation not found")
        max_context_tokens = compute_context_budget(
            [chairman_model], catalog=get_cached_catalog()
        )
        messages = await build_context_messages(
            conv["messages"][:-1],
            content_for_context,
            max_context_tokens=max_context_tokens,
            summary_model=chairman_model,
        )

        # Signal chairman mode to frontend
        await _emit_stream_event(event_queue, {"type": "chairman_start"})

        # Query chairman directly
        result, errors = await chairman_direct_response(
            messages,
            chairman_model=chairman_model,
            web_search_enabled=web_search_enabled,
        )

        await _emit_stream_event(
            event_queue,
            {
                "type": "chairman_complete",
                "data": result,
                "errors": errors if errors else None,
            },
        )

        # Wait for title generation if it was started
        if title_task:
            try:
                title = await title_task
                storage.update_conversation_title(conversation_id, title)
                await _emit_stream_event(
                    event_queue, {"type": "title_complete", "data": {"title": title}}
                )
            except Exception:
                logger.exception("Failed to generate or update conversation title")
                # Swallow error to avoid aborting the main success path
                await _emit_stream_event(
                    event_queue,
                    {"type": "title_failed", "message": "Failed to generate title"},
                )

        # Persist chairman message
        storage.add_chairman_message(
            conversation_id, result, errors if errors else None
        )

        if isinstance(event_queue, _RunEventSink):
            event_queue.result = {
                "mode": "chairman",
                "stage3": result,
                "errors": errors if errors else [],
            }
        await _emit_stream_event(event_queue, {"type": "complete"})
    except asyncio.CancelledError:
        if title_task and not title_task.done():
            title_task.cancel()
            with suppress(asyncio.CancelledError):
                await title_task
        raise
    except Exception as exc:
        # Cancel title task if running to prevent "Task was destroyed but it is pending" warnings
        if title_task and not title_task.done():
            title_task.cancel()
            with suppress(asyncio.CancelledError):
                await title_task
        logger.exception("Error in chairman streaming worker")
        await _emit_stream_event(
            event_queue,
            {
                "type": "error",
                "message": str(exc)
                if isinstance(exc, ContextBudgetError)
                else "An unexpected error occurred. Please try again.",
            },
        )
    finally:
        with suppress(asyncio.CancelledError):
            await event_queue.put(None)


async def _run_council_stream_worker(
    conversation_id: str,
    content: str,
    content_for_context: str,
    attachment: dict[str, Any] | None,
    is_first_message: bool,
    event_queue: Any,
    review_mode: str = "peer",
):
    """Run full council generation and enqueue stream events."""
    # Initialize title_task before any operation that could raise
    title_task = None
    try:
        # Add user message
        storage.add_user_message(conversation_id, content, attachment)

        # Start title generation in parallel (don't await yet)
        if is_first_message:
            title_seed = content.strip() or (
                f"File: {attachment['filename']}" if attachment else ""
            )
            title_task = asyncio.create_task(generate_conversation_title(title_seed))

        # Get conversation-specific config
        conv_config = storage.get_conversation_config(conversation_id)
        council_models = conv_config["council_models"]
        chairman_model = conv_config["chairman_model"]
        web_search_enabled = conv_config.get("web_search_enabled", False)

        # Build context messages from conversation history
        # Re-fetch conversation to get the user message we just added
        conv = storage.get_conversation(conversation_id)
        if conv is None:
            raise ValueError("Conversation not found")
        max_context_tokens = compute_context_budget(
            [*council_models, chairman_model],
            catalog=get_cached_catalog(),
            council_size=len(council_models),
        )
        messages = await build_context_messages(
            conv["messages"][:-1],  # Exclude the user message we just added
            content_for_context,
            max_context_tokens=max_context_tokens,
            summary_model=chairman_model,
        )

        async def emit(event):
            await _emit_stream_event(event_queue, event)

        (
            stage1_results,
            stage2_results,
            stage3_result,
            metadata,
        ) = await run_full_council(
            messages,
            council_models,
            chairman_model,
            web_search_enabled,
            review_mode=review_mode,
            on_event=emit,
            save_checkpoint=lambda state: storage.save_council_checkpoint(
                conversation_id, state
            ),
        )
        storage.finish_council_run(
            conversation_id, stage1_results, stage2_results, stage3_result, metadata
        )

        # Wait for title generation if it was started
        if title_task:
            try:
                title = await title_task
                storage.update_conversation_title(conversation_id, title)
                await _emit_stream_event(
                    event_queue, {"type": "title_complete", "data": {"title": title}}
                )
            except Exception:
                logger.exception("Failed to generate or update conversation title")
                # Swallow error to avoid aborting the main success path
                await _emit_stream_event(
                    event_queue,
                    {"type": "title_failed", "message": "Failed to generate title"},
                )

        if isinstance(event_queue, _RunEventSink):
            event_queue.result = {
                "mode": "council",
                "stage1": stage1_results,
                "stage2": stage2_results,
                "stage3": stage3_result,
                "metadata": metadata,
            }
        # Send completion event
        await _emit_stream_event(event_queue, {"type": "complete"})
    except asyncio.CancelledError:
        if title_task and not title_task.done():
            title_task.cancel()
            with suppress(asyncio.CancelledError):
                await title_task
        raise
    except Exception as exc:
        # Cancel title task if running to prevent "Task was destroyed but it is pending" warnings
        if title_task and not title_task.done():
            title_task.cancel()
            with suppress(asyncio.CancelledError):
                await title_task
        logger.exception("Error in streaming council worker")
        # Send sanitized error event (don't leak internal details)
        await _emit_stream_event(
            event_queue,
            {
                "type": "error",
                "message": str(exc)
                if isinstance(exc, ContextBudgetError)
                else "An unexpected error occurred. Please try again.",
            },
        )
    finally:
        with suppress(asyncio.CancelledError):
            await event_queue.put(None)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host=os.getenv("LLM_COUNCIL_HOST", "127.0.0.1"), port=8001)
