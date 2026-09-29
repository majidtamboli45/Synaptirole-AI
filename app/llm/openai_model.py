"""OpenAI-compatible convenience wrapper.

Kept for existing call sites that import ``app.llm.openai_model.chat``. The real
provider abstraction is :mod:`app.llm.provider`; this is a thin shim over it.

The previous version built a ``messages`` list including ``system_prompt`` and
then called ``generate(prompt)``, which took only the prompt string — so the
system prompt was constructed and silently thrown away. It is now passed
through.
"""

from __future__ import annotations

from typing import Callable

from app.llm.provider import get_provider

# Provider knobs a caller might pass that this signature does not accept.
# Sampled once at import rather than re-parsed per call.
_ALLOWED = frozenset(
    {"model", "temperature", "max_tokens", "num_predict", "json_mode", "timeout", "schema"}
)


def chat(prompt: str, system_prompt: str = "", **kwargs) -> str:
    messages: list[dict] = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    messages.append({"role": "user", "content": prompt})

    params = {key: value for key, value in kwargs.items() if key in _ALLOWED}
    if "max_tokens" in params and "num_predict" not in params:
        params["num_predict"] = params.pop("max_tokens")
    else:
        params.pop("max_tokens", None)

    return get_provider().chat(messages, **params)


def chat_stream(
    prompt: str,
    on_delta: Callable[[str], None],
    system_prompt: str = "",
    **kwargs,
) -> str:
    messages: list[dict] = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    messages.append({"role": "user", "content": prompt})

    params = {key: value for key, value in kwargs.items() if key in _ALLOWED}
    if "max_tokens" in params and "num_predict" not in params:
        params["num_predict"] = params.pop("max_tokens")
    else:
        params.pop("max_tokens", None)

    return get_provider().chat_stream(messages, on_delta, **params)
