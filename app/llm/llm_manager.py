"""Shared helper for the simple text completions used by RAG and scoring.

:mod:`app.llm.question_generator` does not use this. It goes through the
provider abstraction in :mod:`app.llm.provider` so that retries, schema
enforcement and error types are handled per backend. The callers here want one
plain string back and have no use for a 30-second prefill, so this module stays
deliberately small and routes through whichever provider is configured.

The previous version returned the literal string
``"[Fallback] Generated response for: ..."`` whenever ``OPENAI_API_KEY`` was
unset. That fake answer was then scored and stored by
:mod:`app.llm.answer_evaluator` and :mod:`app.llm.followup_question` as if a
model had produced it, so a missing key silently produced plausible-looking
interview data. Missing configuration is now an error.
"""

from app.llm.provider import LLMError, get_provider
from app.utils import get_logger

logger = get_logger("llm_manager")


def generate(prompt: str, model: str = "", temperature: float = 0.7, max_tokens: int = 1024) -> str:
    """Return one plain-text completion for ``prompt``.

    Raises :class:`~app.llm.provider.LLMUnavailableError` when the configured
    provider is not usable. Callers that want a soft failure should catch
    :class:`~app.llm.provider.LLMError` themselves, so a misconfiguration is
    visible instead of becoming fake data.
    """
    backend = get_provider()
    try:
        return backend.chat(
            [{"role": "user", "content": prompt}],
            model=model or None,
            temperature=temperature,
            num_predict=max_tokens,
            # No schema: this is free text, not the {"question": ...} contract.
            json_mode=False,
        )
    except LLMError as exc:
        logger.error("LLM generation failed on the %s provider: %s", backend.name, exc)
        raise
