"""Provider-neutral LLM transport for Phase 6 question generation.

`project.md` asks for "LLM provider abstraction (OpenAI / Llama 3 / Mistral)".
This module is that abstraction. Everything above it — `question_generator`,
the prefetch queue, the UI, the validators — talks to a
:class:`LLMProvider` and never names a vendor.

Two backends ship:

* ``ollama``  — local, via :mod:`app.llm.ollama_client`
* ``openai``  — any OpenAI-compatible endpoint, which covers OpenAI itself,
  Mistral (``https://api.mistral.ai/v1``), Llama 3 on llama-api / Together /
  Groq / Fireworks, and Ollama's own cloud. They all use the same
  ``/chat/completions`` body, so one implementation serves all four.

Why this is not just an if/else
------------------------------
The providers are *not* interchangeable, and pretending otherwise is how you
get a broken interview. The important difference is output enforcement:

* Ollama accepts ``format: <json schema>`` and compiles it to a **grammar**.
  The decoder is then physically unable to emit anything but
  ``{"question": "<string>"}``. ``additionalProperties: false`` means it
  cannot produce a ``difficulty`` field, and ``minLength`` stops it from
  satisfying the grammar with ``{"question": ""}``.
* OpenAI/Mistral structured outputs validate *after* generation, and the
  Llama 3 / Groq / Together endpoints generally do not accept a schema at all,
  only ``{"type": "json_object"}``.

So :attr:`LLMProvider.enforces_schema` is part of the contract, and
``question_prompt`` uses it to decide whether the output contract still needs
stating in prose. Get this backwards and you either pay for 374 characters of
redundant prompt text on every local call, or ship a cloud provider that
quietly emits ``{"question": "...", "difficulty": "senior"}``.

The transport-neutral knobs
---------------------------
``num_predict``, ``num_ctx``, ``keep_alive`` and ``repeat_penalty`` are Ollama
sampling options. Cloud providers expose ``max_tokens`` and nothing else, so
they are accepted and ignored rather than raising, which keeps
``question_generator``'s call site identical across providers.
"""

from __future__ import annotations

import os
from typing import Callable, Protocol, runtime_checkable

from app.config import QUESTION_MAX_CHARS, QUESTION_MIN_LENGTH
from app.utils import get_logger

logger = get_logger("llm_provider")

# The Phase 6 output contract. Defined here, not in a backend, so that every
# provider is held to exactly the same shape and the bounds have one home
# (``app.config``).
#
# On Ollama this is compiled to a grammar (see module docstring). Elsewhere it
# is documentation plus post-generation validation. ``additionalProperties:
# false`` and ``required`` also satisfy OpenAI strict structured outputs.


def question_schema(
    min_length: int | None = None,
    max_length: int | None = None,
) -> dict:
    """JSON schema for the ``{"question": "..."}`` contract."""
    return {
        "type": "object",
        "properties": {
            "question": {
                "type": "string",
                "minLength": QUESTION_MIN_LENGTH if min_length is None else min_length,
                "maxLength": (QUESTION_MAX_CHARS + 100) if max_length is None else max_length,
            }
        },
        "required": ["question"],
        "additionalProperties": False,
    }


def assessment_schema() -> dict:
    """JSON schema for the Phase 7 technical-correctness verdict.

    Every output shape needs its own schema. ``ollama_client.chat`` defaults to
    ``json_mode=True``, which pins the decoding grammar to
    :func:`question_schema`, so a Phase 7 assessment that reused the default
    could only ever emit ``{"question": ...}`` and would never produce a mark.

    ``maxLength`` and ``maxItems`` are load-bearing for latency, not decoration:
    they are compiled into the grammar, so they cap how many tokens the verdict
    can decode to. A verbose verdict is the main cost on the answer path.
    """
    return {
        "type": "object",
        "properties": {
            "technical_score": {"type": "integer", "minimum": 0, "maximum": 100},
            "strengths": {
                "type": "array",
                "items": {"type": "string", "maxLength": 120},
                "maxItems": 2,
            },
            "weaknesses": {
                "type": "array",
                "items": {"type": "string", "maxLength": 120},
                "maxItems": 2,
            },
            "feedback": {"type": "string", "maxLength": 300},
            "grounded_on_reference": {"type": "boolean"},
        },
        "required": ["technical_score", "strengths", "weaknesses", "feedback"],
        "additionalProperties": False,
    }


def score_schema() -> dict:
    """Schema for the blocking, decision-only evaluation call.

    The adaptive decision (`app.interview.adaptive_state.decide`) reads exactly
    one field - ``technical_score`` - so the critical-path call asks for nothing
    else. The grammar caps the decode to roughly ``{"technical_score": 75}``
    (~10 tokens) instead of the full verdict's ~150-220: measured at ~6 s on
    `qwen3:4b` against ~18 s for the full object. Strengths, weaknesses and
    feedback are produced by a second, non-blocking call (:func:`detail_schema`).
    """
    return {
        "type": "object",
        "properties": {
            "technical_score": {"type": "integer", "minimum": 0, "maximum": 100},
        },
        "required": ["technical_score"],
        "additionalProperties": False,
    }


def detail_schema() -> dict:
    """Schema for the asynchronous strengths/weaknesses/feedback call.

    Deliberately omits ``technical_score``: the mark has already been decided and
    recorded when this runs in the background, and re-taking it risks the report
    drifting from the decision that drove the interview.
    """
    return {
        "type": "object",
        "properties": {
            "strengths": {
                "type": "array",
                "items": {"type": "string", "maxLength": 120},
                "maxItems": 2,
            },
            "weaknesses": {
                "type": "array",
                "items": {"type": "string", "maxLength": 120},
                "maxItems": 2,
            },
            "feedback": {"type": "string", "maxLength": 300},
            "grounded_on_reference": {"type": "boolean"},
        },
        "required": ["strengths", "weaknesses", "feedback"],
        "additionalProperties": False,
    }


# --------------------------------------------------------------------------- #
# Errors
# --------------------------------------------------------------------------- #
class LLMError(RuntimeError):
    """Base error for every provider failure."""


class LLMUnavailableError(LLMError):
    """The provider could not be reached (no server, no API key, no network)."""


class LLMModelNotFoundError(LLMError):
    """The configured model is not available to this provider."""


class LLMResponseError(LLMError):
    """The provider answered with an unusable payload."""


# Backwards-compatible vendor-prefixed aliases. The 246-check validator and
# any older call site still refer to ``ollama_client.OllamaResponseError``; these
# are the *same* class object, not subclasses, so ``except`` clauses on either
# name catch failures from any provider.
OllamaError = LLMError
OllamaUnavailableError = LLMUnavailableError
OllamaModelNotFoundError = LLMModelNotFoundError
OllamaResponseError = LLMResponseError


# --------------------------------------------------------------------------- #
# The contract
# --------------------------------------------------------------------------- #
@runtime_checkable
class LLMProvider(Protocol):
    """Everything the interview needs from a chat model."""

    #: Human-readable provider id, e.g. ``"ollama"``.
    name: str

    #: True when the provider *grammatically* constrains decoding to
    #: :func:`question_schema`. When False the output contract must also be
    #: stated in the prompt, because the schema is not being enforced.
    enforces_schema: bool

    def chat(
        self,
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
        """Return the raw assistant text for ``messages``."""
        ...

    def chat_stream(
        self,
        messages: list[dict],
        on_delta: Callable[[str], None],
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
        """Stream a completion, calling ``on_delta(piece)`` per chunk.

        Returns the same raw text :meth:`chat` would have returned.
        """
        ...

    def is_running(self) -> bool:
        """True when the provider is reachable and usable."""
        ...

    def installed_models(self) -> list[str]:
        """Model ids this provider can currently serve."""
        ...

    def resolve_model(self, model: str | None = None) -> str:
        """The concrete model id to use, or raise ``LLMModelNotFoundError``."""
        ...

    def model_status(self, model: str | None = None) -> dict:
        """Non-throwing status for diagnostics and the UI."""
        ...

    def warmup(self, model: str | None = None, timeout: float | None = None) -> bool:
        """Load/prime the model so the first real question is not slow."""
        ...

    def warm_prompt_prefix(
        self,
        messages: list[dict],
        model: str | None = None,
        schema: dict | None = None,
        timeout: float | None = None,
    ) -> bool:
        """Prime the cache for an *exact* prompt, if the provider has one.

        Local providers have a prefix cache that prefill populates, so sending
        the real messages cheaply before the interview removes the first
        question's cold prefill. Remote providers are stateless per request and
        keep no such cache, so this is a cheap no-op for them — it must not
        silently cost a full extra request.

        Never call this after :meth:`warmup` on a local provider: ``warmup``
        sends a different prompt and would evict what this cached.
        """
        ...


# --------------------------------------------------------------------------- #
# Registry
# --------------------------------------------------------------------------- #
PROVIDERS = ("ollama", "openai", "mistral", "llama")

_cached: dict[str, LLMProvider] = {}
_override: str | None = None


def provider_names() -> tuple[str, ...]:
    return PROVIDERS


def _configured_name() -> str:
    name = (_override or os.getenv("CP_LLM_PROVIDER") or "ollama").strip().lower()
    if name not in PROVIDERS:
        logger.warning(
            "Unknown CP_LLM_PROVIDER %r; falling back to 'ollama'. Known: %s",
            name, ", ".join(PROVIDERS),
        )
        return "ollama"
    return name


def get_provider(name: str | None = None, **kwargs) -> LLMProvider:
    """Return the configured provider, constructing it on first use.

    ``name`` defaults to ``CP_LLM_PROVIDER``. ``mistral`` and ``llama`` are
    presets over the OpenAI-compatible backend: they differ only in base URL,
    default model and env var name, so they are aliases rather than duplicate
    classes.
    """
    key = (name or _configured_name()).strip().lower()
    if key in _cached and not kwargs:
        return _cached[key]
    if key == "ollama":
        from app.llm import ollama_client

        provider = ollama_client
    else:
        from app.llm.openai_provider import OpenAICompatibleProvider

        provider = OpenAICompatibleProvider.preset(key, **kwargs)
    if not kwargs:
        _cached[key] = provider
    return provider


def active_provider() -> LLMProvider:
    """The provider the interview is configured to use."""
    return get_provider()


def use_provider(name: str) -> LLMProvider:
    """Select the active provider in-process, overriding ``CP_LLM_PROVIDER``.

    For a runtime provider picker and for tests that need to exercise a
    non-default backend in the same process. Returns the selected provider so
    callers can fail fast on an unknown id.
    """
    global _override
    key = (name or "").strip().lower()
    if key not in PROVIDERS:
        raise LLMError(
            f"Unknown provider {name!r}. Known: {', '.join(PROVIDERS)}"
        )
    _override = key
    return get_provider(key)


def reset_cache() -> None:
    """Drop cached providers and the in-process override.

    Used by the validator, by tests, and when the user changes the setting.
    """
    global _override
    _cached.clear()
    _override = None
