"""Local Ollama backend for Phase 6 question generation.

This module *is* an :class:`app.llm.provider.LLMProvider`: it exposes ``name``,
``enforces_schema`` and the seven methods of the protocol, so
:func:`app.llm.provider.get_provider` can return it directly.

It remains the default and the fastest option — no API key, no data leaving the
machine, and grammar-constrained decoding. The cloud backends live in
:mod:`app.llm.openai_provider`.

Safety note that still applies: this backend refuses to talk to a non-local
host unless ``CP_OLLAMA_ALLOW_REMOTE=1``. Choosing a *different* provider is an
explicit, configured act (``CP_LLM_PROVIDER``); silently redirecting this
module's traffic to the internet is not.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request

from app.config import (
    OLLAMA_ALLOW_REMOTE,
    OLLAMA_BASE_URL,
    OLLAMA_KEEP_ALIVE,
    OLLAMA_MODEL,
    OLLAMA_NUM_CTX,
    OLLAMA_NUM_PREDICT,
    OLLAMA_REPEAT_PENALTY,
    OLLAMA_TEMPERATURE,
    OLLAMA_TIMEOUT,
    QUESTION_MAX_CHARS,
    QUESTION_MIN_LENGTH,
)
from app.llm.provider import (
    LLMError,
    LLMModelNotFoundError,
    LLMResponseError,
    LLMUnavailableError,
    question_schema,
)
from app.utils import get_logger

logger = get_logger("ollama_client")

LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1", "0.0.0.0", "host.docker.internal"}

#: Backend id, per the :class:`app.llm.provider.LLMProvider` protocol.
name = "ollama"

#: True, and this is the important one. Ollama compiles ``format`` into a
#: decoding *grammar*, so ``additionalProperties: false`` means the decoder
#: cannot emit a ``difficulty`` field and ``minLength`` stops it from satisfying
#: the grammar with ``{"question": ""}``. The cloud backends only validate
#: afterwards, which is why they set this False and have
#: :mod:`app.llm.question_prompt` restate the output contract in prose.
enforces_schema = True


# Vendor-prefixed aliases for the provider-neutral errors. These are the *same*
# class objects, not subclasses, so a handler written against either name
# catches failures raised by any provider.
OllamaError = LLMError
OllamaUnavailableError = LLMUnavailableError
OllamaModelNotFoundError = LLMModelNotFoundError
OllamaResponseError = LLMResponseError


def base_url() -> str:
    return (OLLAMA_BASE_URL or "http://localhost:11434").rstrip("/")


def _require_local(url: str) -> None:
    if OLLAMA_ALLOW_REMOTE:
        return
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    if host not in LOCAL_HOSTS:
        raise OllamaUnavailableError(
            f"Refusing to contact non-local Ollama host '{host or url}'. "
            "Phase 6 generation must run against a local Ollama server. "
            "Set CP_OLLAMA_ALLOW_REMOTE=1 only for a trusted LAN Ollama instance."
        )


def _request(path: str, payload: dict | None = None, timeout: float | None = None) -> dict:
    url = f"{base_url()}{path}"
    _require_local(url)
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(url, data=data, method="POST" if data else "GET")
    request.add_header("Content-Type", "application/json")
    request.add_header("Accept", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=timeout or OLLAMA_TIMEOUT) as response:
            body = response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = json.loads(exc.read().decode("utf-8", errors="replace")).get("error", "")
        except Exception:
            detail = exc.reason if isinstance(exc.reason, str) else str(exc.reason)
        if exc.code == 404 and "not found" in detail.lower():
            raise OllamaModelNotFoundError(detail or "model not found") from exc
        raise OllamaResponseError(f"Ollama HTTP {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise OllamaUnavailableError(
            f"Cannot reach Ollama at {url} ({exc.reason}). Start it with 'ollama serve'."
        ) from exc
    except (TimeoutError, OSError) as exc:
        raise OllamaUnavailableError(f"Ollama request to {url} failed: {exc}") from exc

    try:
        parsed = json.loads(body)
    except json.JSONDecodeError as exc:
        raise OllamaResponseError(f"Ollama returned non-JSON payload: {body[:200]}") from exc
    if not isinstance(parsed, dict):
        raise OllamaResponseError("Ollama returned an unexpected payload shape")
    return parsed


def is_running() -> bool:
    """True when a local Ollama server answers on the configured base URL."""
    try:
        _request("/api/tags", timeout=min(OLLAMA_TIMEOUT, 10))
        return True
    except OllamaError:
        return False


def installed_models() -> list[str]:
    """Model tags available in the local Ollama installation."""
    payload = _request("/api/tags", timeout=min(OLLAMA_TIMEOUT, 15))
    names = []
    for entry in payload.get("models", []) or []:
        if isinstance(entry, dict) and entry.get("name"):
            names.append(str(entry["name"]))
    return names


def warmup(model: str | None = None, timeout: float | None = None) -> bool:
    """Load the model into memory so the first real question is not slow.

    The very first ``/api/chat`` call pays for loading the weights (tens of
    seconds on CPU). A one-token request with ``keep_alive`` moves that cost to
    the moment the interview starts, so the streamed text appears quickly.
    Returns True when the model is loaded (or already warm).
    """
    try:
        resolved = resolve_model(model)
    except OllamaError:
        return False
    try:
        _request(
            "/api/chat",
            {
                "model": resolved,
                "messages": [{"role": "user", "content": "hi"}],
                "stream": False,
                "think": False,
                "keep_alive": OLLAMA_KEEP_ALIVE or "10m",
                "options": {"num_predict": 1, "num_ctx": OLLAMA_NUM_CTX},
            },
            timeout=timeout or max(30.0, float(OLLAMA_TIMEOUT)),
        )
        return True
    except OllamaError:
        return False


def warm_prompt_prefix(
    messages: list[dict],
    model: str | None = None,
    schema: dict | None = None,
    timeout: float | None = None,
) -> bool:
    """Prime the KV cache for an exact prompt, without generating a real answer.

    Ollama's cache is a single slot keyed on the tokenised prompt prefix, and it
    is populated by *prefill*. Sending the real question messages with
    ``num_predict: 1`` prefills the whole prefix and decodes a single token
    (which is discarded). A later request that begins with the same bytes then
    skips the prefill entirely.

    Measured on a cold local process, 1,476 prompt tokens:
    cold prefill 24.9 s, then 0.25 s for the same prompt once primed.

    Note this replaces :func:`warmup` rather than supplementing it. ``warmup``
    sends ``"hi"``, which is a *different* prefix, so calling it afterwards
    would evict what this function just cached. Use one or the other, never
    both.
    """
    try:
        resolved = resolve_model(model)
    except OllamaError:
        return False
    try:
        _request(
            "/api/chat",
            {
                "model": resolved,
                "messages": messages,
                "stream": False,
                "think": False,
                "format": schema if schema is not None else QUESTION_JSON_SCHEMA,
                "keep_alive": OLLAMA_KEEP_ALIVE or "10m",
                "options": {"num_predict": 1, "num_ctx": OLLAMA_NUM_CTX},
            },
            # A cold prefill of a full interview prompt is tens of seconds, so
            # this must not be held to the short warmup budget.
            timeout=timeout or max(float(OLLAMA_TIMEOUT), 300.0),
        )
        return True
    except OllamaError as exc:
        logger.info("prompt-prefix warmup failed: %s", exc)
        return False


def _family(name: str) -> str:
    return name.split(":", 1)[0].strip().lower()


def _is_qwen3_4b(name: str) -> bool:
    low = name.lower()
    if "qwen3" not in low and "qwen-3" not in low:
        return False
    return "4b" in low or "4.0b" in low or ":4b" in low


def resolve_model(model: str | None = None) -> str:
    """Return the local tag to use, or raise with an actionable message.

    Resolution order:
      1. exact tag match in the local installation;
      2. same family + size (for example a differently suffixed Qwen3 4B Q4 tag);
      3. any other installed Qwen3 4B tag.
    Never silently substitutes a different model family.
    """
    wanted = (model or OLLAMA_MODEL or "").strip()
    installed = installed_models()
    if not wanted:
        raise OllamaModelNotFoundError(
            "No Ollama model configured. Set OLLAMA_MODEL (for example qwen3:4b). "
            f"Installed models: {_format_models(installed)}"
        )
    if wanted in installed:
        return wanted

    family = _family(wanted)
    same_family = [name for name in installed if _family(name) == family]
    if len(same_family) == 1:
        logger.info("Ollama model '%s' not installed; using '%s'", wanted, same_family[0])
        return same_family[0]

    qwen_candidates = [name for name in installed if _is_qwen3_4b(name)]
    if qwen_candidates and _is_qwen3_4b(wanted):
        logger.info(
            "Ollama model '%s' not installed; using available Qwen3 4B tag '%s'",
            wanted, qwen_candidates[0],
        )
        return qwen_candidates[0]

    raise OllamaModelNotFoundError(
        f"Ollama model '{wanted}' is not available locally. "
        f"Installed models: {_format_models(installed)}. "
        f"Install it with: ollama pull {wanted}"
    )


def model_status(model: str | None = None) -> dict:
    """Non-throwing status used by diagnostics and the UI."""
    wanted = (model or OLLAMA_MODEL or "").strip()
    try:
        installed = installed_models()
    except OllamaError as exc:
        return {"running": False, "configured_model": wanted, "error": str(exc)}
    try:
        resolved = resolve_model(wanted)
        return {
            "running": True,
            "configured_model": wanted,
            "resolved_model": resolved,
            "installed_models": installed,
            "error": "",
        }
    except OllamaError as exc:
        return {
            "running": True,
            "configured_model": wanted,
            "resolved_model": "",
            "installed_models": installed,
            "error": str(exc),
        }


# The Phase 6 output contract, enforced here by Ollama's grammar-constrained
# decoding. A bare ``format: "json"`` is NOT enough for a 4B model: it only
# guarantees "some JSON document", and given a long structured prompt
# Qwen3 happily serialises the *input* back (role, resume skills, ...) instead
# of answering. Pinning the schema makes the single-field object the only
# grammatically valid completion, and the length bounds stop the model from
# satisfying the grammar with {"question": ""}.
#
# The schema itself is shared with the cloud backends via
# :mod:`app.llm.provider` so every provider is held to one contract.
QUESTION_JSON_SCHEMA: dict = question_schema(
    min_length=QUESTION_MIN_LENGTH, max_length=QUESTION_MAX_CHARS + 100
)


def chat(
    messages: list[dict],
    model: str | None = None,
    temperature: float | None = None,
    num_predict: int | None = None,
    num_ctx: int | None = None,
    keep_alive: str | None = None,
    json_mode: bool = True,
    timeout: float | None = None,
    schema: dict | None = None,
    repeat_penalty: float | None = None,
) -> str:
    """Run a chat completion on the local model and return the raw text.

    ``json_mode`` constrains decoding to the single-field
    :data:`QUESTION_JSON_SCHEMA` object; pass ``json_mode=False`` (or
    ``schema={}``) for free text.
    """
    resolved = resolve_model(model)
    if schema is None and json_mode:
        schema = QUESTION_JSON_SCHEMA
    payload: dict = {
        "model": resolved,
        "messages": messages,
        "stream": False,
        # Grammar-constrained decoding: the response can only be
        # {"question": "<string>"} - exactly the Phase 6 contract.
        "format": schema or "",
        "think": False,
        "options": {
            "temperature": OLLAMA_TEMPERATURE if temperature is None else temperature,
            "num_predict": OLLAMA_NUM_PREDICT if num_predict is None else num_predict,
            "num_ctx": OLLAMA_NUM_CTX if num_ctx is None else num_ctx,
            "repeat_penalty": OLLAMA_REPEAT_PENALTY if repeat_penalty is None else repeat_penalty,
        },
    }
    if keep_alive or OLLAMA_KEEP_ALIVE:
        payload["keep_alive"] = keep_alive or OLLAMA_KEEP_ALIVE

    data = _request("/api/chat", payload, timeout=timeout)
    if data.get("error"):
        detail = str(data["error"])
        if "not found" in detail.lower():
            raise OllamaModelNotFoundError(detail)
        raise OllamaResponseError(f"Ollama error: {detail}")
    message = data.get("message") or {}
    content = message.get("content")
    if not isinstance(content, str):
        raise OllamaResponseError("Ollama response contained no message content")
    return content


def chat_stream(
    messages: list[dict],
    on_delta,
    model: str | None = None,
    temperature: float | None = None,
    num_predict: int | None = None,
    num_ctx: int | None = None,
    keep_alive: str | None = None,
    json_mode: bool = True,
    timeout: float | None = None,
    schema: dict | None = None,
    repeat_penalty: float | None = None,
) -> str:
    """Stream a completion, calling ``on_delta(piece)`` for every chunk.

    A local 4B model needs tens of seconds for one question, so the UI paints
    the text while it is still being decoded instead of showing a spinner for
    the whole request. Returns the full raw text, identical to :func:`chat`.
    """
    resolved = resolve_model(model)
    if schema is None and json_mode:
        schema = QUESTION_JSON_SCHEMA
    payload: dict = {
        "model": resolved,
        "messages": messages,
        "stream": True,
        "format": schema or "",
        "think": False,
        "options": {
            "temperature": OLLAMA_TEMPERATURE if temperature is None else temperature,
            "num_predict": OLLAMA_NUM_PREDICT if num_predict is None else num_predict,
            "num_ctx": OLLAMA_NUM_CTX if num_ctx is None else num_ctx,
            "repeat_penalty": OLLAMA_REPEAT_PENALTY if repeat_penalty is None else repeat_penalty,
        },
    }
    if keep_alive or OLLAMA_KEEP_ALIVE:
        payload["keep_alive"] = keep_alive or OLLAMA_KEEP_ALIVE

    url = f"{base_url()}/api/chat"
    _require_local(url)
    request = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"), method="POST"
    )
    request.add_header("Content-Type", "application/json")
    request.add_header("Accept", "application/x-ndjson")

    parts: list[str] = []
    try:
        with urllib.request.urlopen(request, timeout=timeout or OLLAMA_TIMEOUT) as response:
            for raw_line in response:
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    chunk = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if chunk.get("error"):
                    detail = str(chunk["error"])
                    if "not found" in detail.lower():
                        raise OllamaModelNotFoundError(detail)
                    raise OllamaResponseError(f"Ollama error: {detail}")
                piece = (chunk.get("message") or {}).get("content")
                if isinstance(piece, str) and piece:
                    parts.append(piece)
                    try:
                        on_delta(piece)
                    except Exception:  # a UI callback must never break generation
                        logger.debug("stream callback raised", exc_info=True)
                if chunk.get("done"):
                    break
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = json.loads(exc.read().decode("utf-8", errors="replace")).get("error", "")
        except Exception:
            detail = exc.reason if isinstance(exc.reason, str) else str(exc.reason)
        if exc.code == 404 and "not found" in detail.lower():
            raise OllamaModelNotFoundError(detail or "model not found") from exc
        raise OllamaResponseError(f"Ollama HTTP {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise OllamaUnavailableError(
            f"Cannot reach Ollama at {url} ({exc.reason}). Start it with 'ollama serve'."
        ) from exc
    except (TimeoutError, OSError) as exc:
        raise OllamaUnavailableError(f"Ollama request to {url} failed: {exc}") from exc

    if not parts:
        raise OllamaResponseError("Ollama returned an empty stream")
    return "".join(parts)


def _format_models(models: list[str]) -> str:
    return ", ".join(models) if models else "(none installed)"
