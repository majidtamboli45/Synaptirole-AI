"""OpenAI-compatible chat backend: OpenAI, Mistral, Llama 3, and hosted Ollama.

All four speak the same ``POST {base}/chat/completions`` body, so this one
implementation serves every non-local provider in ``project.md``. It uses
``urllib`` from the standard library rather than the ``openai`` SDK, which
keeps ``requirements.txt`` unchanged and makes the request shape auditable
next to ``ollama_client``.

Presets
-------
``openai``   https://api.openai.com/v1        default ``gpt-4o-mini``
``mistral``  https://api.mistral.ai/v1        default ``mistral-small-latest``
``llama``    https://api.llama.com/v1         default ``Llama-3.3-70B-Instruct``

The Llama 3 preset targets Meta's own llama-api, which is OpenAI-compatible.
``CP_LLAMA_BASE_URL`` also accepts Together / Groq / Fireworks / any local vLLM
or LM Studio endpoint; their OpenAI-compatible paths all work unchanged.

Schema enforcement
------------------
This backend sets ``enforces_schema = False``. OpenAI and Mistral accept a
strict JSON schema and validate after generation; the Llama 3 / Groq /
Together endpoints usually accept only ``{"type": "json_object"}``. Either way
it is not a grammar, so :mod:`app.llm.question_prompt` restates the output
contract in prose for these providers. Where a strict schema *is* offered we
send it anyway, as a free extra check.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from typing import Callable

from app.llm.provider import (
    LLMError,
    LLMModelNotFoundError,
    LLMResponseError,
    LLMUnavailableError,
    question_schema,
)
from app.utils import get_logger

logger = get_logger("openai_provider")

# name -> (base url, default model, api key env var, models that accept a strict schema)
PRESETS: dict[str, dict] = {
    "openai": {
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-4o-mini",
        "key_env": "OPENAI_API_KEY",
        "strict_schema": True,
    },
    "mistral": {
        "base_url": "https://api.mistral.ai/v1",
        "model": "mistral-small-latest",
        "key_env": "MISTRAL_API_KEY",
        "strict_schema": True,
    },
    "llama": {
        "base_url": "https://api.llama.com/v1",
        "model": "Llama-3.3-70B-Instruct",
        "key_env": "LLAMA_API_KEY",
        "strict_schema": False,
    },
}

#: Ollama sampling knobs that have no cloud equivalent. Accepted and ignored so
#: the call site above the provider does not need to branch.
_IGNORED_KNOBS = ("num_ctx", "keep_alive", "repeat_penalty")


def _float_env(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, "") or default)
    except (TypeError, ValueError):
        return default


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, "") or default)
    except (TypeError, ValueError):
        return default


class OpenAICompatibleProvider:
    """Chat completions over any OpenAI-compatible HTTP endpoint."""

    #: See :mod:`app.llm.provider` — not a grammar, so the contract is stated in
    #: prose as well.
    enforces_schema = False

    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        name: str = "openai",
        strict_schema: bool = True,
        timeout: float | None = None,
        default_temperature: float = 0.7,
        default_max_tokens: int = 384,
    ) -> None:
        self.name = name
        self.base_url = (base_url or "").rstrip("/")
        self.api_key = api_key or ""
        self.default_model = model or ""
        self.strict_schema = strict_schema
        self.timeout = timeout if timeout is not None else _float_env("CP_LLM_TIMEOUT", 120.0)
        self.default_temperature = default_temperature
        self.default_max_tokens = default_max_tokens

    # -- construction ------------------------------------------------------ #
    @classmethod
    def preset(cls, name: str, **overrides) -> "OpenAICompatibleProvider":
        """Build the provider for a preset id, honouring env overrides."""
        key = (name or "openai").strip().lower()
        if key not in PRESETS:
            raise LLMError(
                f"Unknown provider {name!r}. Known presets: {', '.join(sorted(PRESETS))}"
            )
        spec = PRESETS[key]
        env = f"CP_{key.upper()}_"
        base_url = (
            overrides.get("base_url")
            or os.getenv(f"{env}BASE_URL")
            or os.getenv("CP_LLM_BASE_URL")
            or spec["base_url"]
        )
        api_key = (
            overrides.get("api_key")
            or os.getenv(spec["key_env"])
            or os.getenv("CP_LLM_API_KEY")
            or ""
        )
        model = (
            overrides.get("model")
            or os.getenv(f"{env}MODEL")
            or os.getenv("CP_LLM_MODEL")
            or spec["model"]
        )
        return cls(
            base_url=base_url,
            api_key=api_key,
            model=model,
            name=key,
            strict_schema=overrides.get("strict_schema", spec["strict_schema"]),
            timeout=overrides.get("timeout"),
            default_temperature=_float_env(f"{env}TEMPERATURE", _float_env("CP_LLM_TEMPERATURE", 0.7)),
            default_max_tokens=_int_env(f"{env}MAX_TOKENS", _int_env("CP_LLM_MAX_TOKENS", 384)),
        )

    def _require_key(self) -> str:
        if not self.api_key:
            raise LLMUnavailableError(
                f"No API key for the {self.name!r} provider. "
                f"Set the key its preset reads, or point CP_LLM_PROVIDER=ollama to run locally."
            )
        return self.api_key

    def resolve_model(self, model: str | None = None) -> str:
        wanted = (model or self.default_model or "").strip()
        if not wanted:
            raise LLMModelNotFoundError(
                f"No model configured for the {self.name!r} provider "
                f"(set CP_{self.name.upper()}_MODEL or CP_LLM_MODEL)"
            )
        return wanted

    def installed_models(self) -> list[str]:
        """List the provider's models, so the UI picker has something to show."""
        self._require_key()
        try:
            data = self._request("GET", "/models")
        except LLMError as exc:
            logger.info("Could not list %s models: %s", self.name, exc)
            return []
        names = [
            str(entry["id"])
            for entry in (data.get("data") or [])
            if isinstance(entry, dict) and entry.get("id")
        ]
        return names

    def is_running(self) -> bool:
        """True when a key is present and the endpoint answers."""
        try:
            self._require_key()
        except LLMUnavailableError:
            return False
        try:
            self._request("GET", "/models", timeout=min(self.timeout, 15))
            return True
        except LLMError:
            return False

    def warmup(self, model: str | None = None, timeout: float | None = None) -> bool:
        """Prime the connection. Cloud models need no weight load, so this is a
        minimal-token call that fails fast when the key is wrong."""
        try:
            self._request(
                "POST",
                "/chat/completions",
                {
                    "model": self.resolve_model(model),
                    "messages": [{"role": "user", "content": "hi"}],
                    "max_tokens": 1,
                },
                timeout=timeout or min(self.timeout, 30.0),
            )
            return True
        except LLMError as exc:
            logger.info("%s warmup failed: %s", self.name, exc)
            return False

    def warm_prompt_prefix(
        self,
        messages: list[dict],
        model: str | None = None,
        schema: dict | None = None,
        timeout: float | None = None,
    ) -> bool:
        """No-op: there is no local cache to prime.

        A hosted endpoint is stateless per request, so a "warm" prompt saves
        nothing — the full prompt is preprocessed on every call regardless.
        Sending it twice would double the cost for no gain, so this returns
        True without a request.
        """
        return True

    def model_status(self, model: str | None = None) -> dict:
        wanted = (model or self.default_model or "").strip()
        base = {
            "running": False,
            "provider": self.name,
            "configured_model": wanted,
            "resolved_model": "",
            "installed_models": [],
            "error": "",
        }
        if not self.api_key:
            base["error"] = (
                f"No API key for the {self.name!r} provider "
                f"(set its key env var, or CP_LLM_PROVIDER=ollama to run locally)"
            )
            return base
        base["error"] = ""
        base["resolved_model"] = self.resolve_model(wanted)
        try:
            base["installed_models"] = self.installed_models()
        except LLMError as exc:
            base["error"] = str(exc)
        base["running"] = True
        return base

    # -- completions ------------------------------------------------------- #
    def _payload(
        self,
        messages: list[dict],
        model: str | None,
        temperature: float | None,
        num_predict: int | None,
        json_mode: bool,
        schema: dict | None,
        stream: bool,
    ) -> dict:
        body: dict = {
            "model": self.resolve_model(model),
            "messages": messages,
            "temperature": self.default_temperature if temperature is None else temperature,
            "max_tokens": self.default_max_tokens if num_predict is None else num_predict,
            "stream": stream,
        }
        if json_mode:
            wanted = schema if schema is not None else question_schema()
            if self.strict_schema and wanted:
                # Best effort: rejected by some deployments, and validated after
                # generation rather than during it, so it is a bonus not a gate.
                body["response_format"] = {
                    "type": "json_schema",
                    "json_schema": {"name": "question", "strict": True, "schema": wanted},
                }
            else:
                # The documented JSON mode. Still not a grammar, which is why
                # enforces_schema is False and the contract is restated in prose.
                body["response_format"] = {"type": "json_object"}
        return body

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
        body = self._payload(
            messages, model, temperature, num_predict, json_mode, schema, stream=False
        )
        data = self._request("POST", "/chat/completions", body, timeout=timeout)
        content = self._content(data)
        return content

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
        body = self._payload(
            messages, model, temperature, num_predict, json_mode, schema, stream=True
        )
        parts: list[str] = []
        for delta in self._stream_deltas(body, timeout=timeout):
            parts.append(delta)
            try:
                on_delta(delta)
            except Exception:  # a UI callback must never break generation
                logger.debug("stream callback raised", exc_info=True)
        if not parts:
            raise LLMResponseError(f"{self.name} returned an empty stream")
        return "".join(parts)

    # -- HTTP -------------------------------------------------------------- #
    def _content(self, data: dict) -> str:
        if data.get("error"):
            raise LLMResponseError(f"{self.name} error: {data['error']}")
        choices = data.get("choices") or []
        if not choices:
            raise LLMResponseError(f"{self.name} returned no choices")
        message = choices[0].get("message") or {}
        content = message.get("content")
        if not isinstance(content, str):
            raise LLMResponseError(f"{self.name} response contained no message content")
        return content

    def _stream_deltas(self, body: dict, timeout: float | None = None):
        url = f"{self.base_url}/chat/completions"
        key = self._require_key()
        request = urllib.request.Request(
            url, data=json.dumps(body).encode("utf-8"), method="POST"
        )
        request.add_header("Content-Type", "application/json")
        request.add_header("Accept", "text/event-stream")
        request.add_header("Authorization", f"Bearer {key}")
        try:
            with urllib.request.urlopen(request, timeout=timeout or self.timeout) as response:
                for raw_line in response:
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if not line or not line.startswith("data:"):
                        continue
                    chunk = line[5:].strip()
                    if chunk == "[DONE]":
                        break
                    try:
                        parsed = json.loads(chunk)
                    except json.JSONDecodeError:
                        continue
                    if parsed.get("error"):
                        raise LLMResponseError(f"{self.name} error: {parsed['error']}")
                    for choice in parsed.get("choices") or []:
                        piece = (choice.get("delta") or {}).get("content")
                        if isinstance(piece, str) and piece:
                            yield piece
        except urllib.error.HTTPError as exc:
            detail, status = self._http_detail(exc)
            if status in (401, 403):
                raise LLMUnavailableError(
                    f"{self.name} rejected the API key (HTTP {status}): {detail}"
                ) from exc
            if status == 404:
                raise LLMModelNotFoundError(detail or f"{self.name} HTTP 404") from exc
            raise LLMResponseError(f"{self.name} HTTP {status}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise LLMUnavailableError(f"Cannot reach {self.name} at {url} ({exc.reason})") from exc
        except (TimeoutError, OSError) as exc:
            raise LLMUnavailableError(f"{self.name} request to {url} failed: {exc}") from exc

    def _request(
        self,
        method: str,
        path: str,
        body: dict | None = None,
        timeout: float | None = None,
    ) -> dict:
        url = f"{self.base_url}{path}"
        key = self._require_key()
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = urllib.request.Request(url, data=data, method=method)
        request.add_header("Content-Type", "application/json")
        request.add_header("Accept", "application/json")
        request.add_header("Authorization", f"Bearer {key}")
        try:
            with urllib.request.urlopen(request, timeout=timeout or self.timeout) as response:
                raw = response.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            detail, status = self._http_detail(exc)
            if status in (401, 403):
                raise LLMUnavailableError(
                    f"{self.name} rejected the API key (HTTP {status}): {detail}"
                ) from exc
            if status == 404:
                raise LLMModelNotFoundError(detail or f"{self.name} HTTP 404") from exc
            if status == 429:
                raise LLMResponseError(f"{self.name} rate limited: {detail}") from exc
            raise LLMResponseError(f"{self.name} HTTP {status}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise LLMUnavailableError(f"Cannot reach {self.name} at {url} ({exc.reason})") from exc
        except (TimeoutError, OSError) as exc:
            raise LLMUnavailableError(f"{self.name} request to {url} failed: {exc}") from exc

        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise LLMResponseError(f"{self.name} returned non-JSON payload: {raw[:200]}") from exc
        if not isinstance(parsed, dict):
            raise LLMResponseError(f"{self.name} returned an unexpected payload shape")
        return parsed

    @staticmethod
    def _http_detail(exc: urllib.error.HTTPError) -> tuple[str, int]:
        detail = ""
        try:
            body = json.loads(exc.read().decode("utf-8", errors="replace"))
            error = body.get("error")
            detail = error.get("message", "") if isinstance(error, dict) else str(error or "")
        except Exception:
            detail = exc.reason if isinstance(exc.reason, str) else str(exc.reason)
        return detail, exc.code
