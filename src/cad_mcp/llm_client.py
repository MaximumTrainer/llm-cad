"""Model clients for headless generation (SPEC 10.5).

The MCP server never calls an LLM: the host does, and drives the tools.
``llm-cad generate-course`` runs with no host in the loop, so it needs
its own client. Two are provided:

* ``AnthropicClient`` calls Claude through the Anthropic Messages API
  with the official ``anthropic`` SDK. Chosen for an Anthropic key
  (``sk-ant-...``) or ``LLM_CAD_MODEL_PROVIDER=anthropic``.
* ``OpenAICompatibleClient`` speaks the OpenAI-compatible
  ``/chat/completions`` shape, which OpenRouter (the default for any
  other key) and most providers accept.

The API key comes from ``LLM_CAD_MODEL_API_KEY`` and is only ever placed
in the ``Authorization`` header. It is never logged, never included in
an exception message, and never written to ``report.json``.
"""

from __future__ import annotations

import os
import time
from typing import Any, Final, Protocol

import anthropic
import httpx
from anthropic.types.beta import BetaMessageParam

API_KEY_ENV = "LLM_CAD_MODEL_API_KEY"
BASE_URL_ENV = "LLM_CAD_MODEL_BASE_URL"
PROVIDER_ENV = "LLM_CAD_MODEL_PROVIDER"
PROVIDER_ANTHROPIC = "anthropic"
PROVIDER_OPENAI_COMPATIBLE = "openai-compatible"
PROVIDERS = (PROVIDER_ANTHROPIC, PROVIDER_OPENAI_COMPATIBLE)
DEFAULT_BASE_URL = "https://openrouter.ai/api/v1"

# The default model follows the run's quality tier, the --detail preset:
# Claude Fable for `high` and `ultra` (the most capable model, for the
# runs that ask for the most), Claude Opus for `low` and `medium`.
# Callers that need reproducibility pin --model explicitly anyway.
ANTHROPIC_FABLE_MODEL = "claude-fable-5-2"
ANTHROPIC_OPUS_MODEL = "claude-opus-5-5"
# The same models by their OpenRouter ids, for any other key.
OPENROUTER_FABLE_MODEL = "anthropic/claude-fable-5.2"
OPENROUTER_OPUS_MODEL = "anthropic/claude-opus-5.5"
#: Detail presets whose default model is Fable; the rest get Opus.
FABLE_PRESETS: Final = frozenset({"high", "ultra"})
# The defaults at the default preset (`high`).
DEFAULT_MODEL = OPENROUTER_FABLE_MODEL
ANTHROPIC_DEFAULT_MODEL = ANTHROPIC_FABLE_MODEL
# Room for adaptive thinking plus a CadQuery reply. High-effort thinking
# on claude-opus-5-5 can burn most of a smaller budget before the first
# JSON byte, so the mountain kit's lod0+lod1 payload kept hitting
# `max_tokens` (empty reply) and truncated JSON at 16 000, and even at
# 21 000. 32 000 is the current claude-opus-5-5 output ceiling; the
# client streams so the non-streaming 10-minute timeout check does not
# refuse it (``_calculate_nonstreaming_timeout`` caps a blocking request
# at ~21 333 but streaming lifts that).
ANTHROPIC_MAX_TOKENS = 32000
# Writing CadQuery that runs first time is intelligence-sensitive work.
ANTHROPIC_EFFORT: Final = "high"
# Server-side fallback on a policy decline (Messages API beta).
ANTHROPIC_FALLBACK_BETA: Final = "server-side-fallback-2026-07-01"

REQUEST_TIMEOUT_S = 180.0
MAX_TOKENS = 8192
# Transient provider failures (rate limit, overload) are retried; a 4xx
# that is the caller's fault is not, because retrying cannot fix it.
_RETRY_STATUSES = frozenset({408, 409, 429, 500, 502, 503, 504})
_RETRY_DELAYS_S = (2.0, 8.0)

#: One conversation turn: ``{"role": ..., "content": ...}``. Content is
#: text, or -- for the self-critique round, which shows the model its own
#: render (issue #57 FR4) -- a list of provider-neutral blocks, each
#: ``{"type": "text", "text": str}`` or ``{"type": "image", "media_type":
#: "image/png", "data": <base64>}``. Each client translates the blocks to
#: its provider's shape.
Message = dict[str, Any]


def text_block(text: str) -> dict[str, str]:
    return {"type": "text", "text": text}


def image_block(png_base64: str, media_type: str = "image/png") -> dict[str, str]:
    return {"type": "image", "media_type": media_type, "data": png_base64}


def text_of(message: Message) -> str:
    """The text of a turn, whichever shape its content has."""
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(b.get("text", ""))
            for b in content
            if isinstance(b, dict) and b.get("type") == "text"
        )
    return ""


def _anthropic_content(content: Any) -> Any:
    if not isinstance(content, list):
        return content
    blocks: list[dict[str, Any]] = []
    for block in content:
        if block.get("type") == "image":
            blocks.append(
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": block["media_type"],
                        "data": block["data"],
                    },
                }
            )
        else:
            blocks.append({"type": "text", "text": block.get("text", "")})
    return blocks


def _openai_content(content: Any) -> Any:
    if not isinstance(content, list):
        return content
    parts: list[dict[str, Any]] = []
    for block in content:
        if block.get("type") == "image":
            url = f"data:{block['media_type']};base64,{block['data']}"
            parts.append({"type": "image_url", "image_url": {"url": url}})
        else:
            parts.append({"type": "text", "text": block.get("text", "")})
    return parts


class ModelError(RuntimeError):
    """The model call failed in a way the caller should report."""


class ModelClient(Protocol):
    """Anything that turns a conversation into the assistant's reply."""

    def complete(self, messages: list[Message], *, model: str, seed: int) -> str: ...


def api_key_from_env() -> str | None:
    key = os.environ.get(API_KEY_ENV, "").strip()
    return key or None


def provider_for(api_key: str) -> str:
    """Which client a key needs: ``LLM_CAD_MODEL_PROVIDER`` wins, else an
    Anthropic key (``sk-ant-``) means the Messages API."""
    chosen = os.environ.get(PROVIDER_ENV, "").strip().lower()
    if chosen:
        if chosen not in PROVIDERS:
            raise ValueError(
                f"{PROVIDER_ENV} must be one of {PROVIDERS}, got {chosen!r}"
            )
        return chosen
    return (
        PROVIDER_ANTHROPIC
        if api_key.startswith("sk-ant-")
        else PROVIDER_OPENAI_COMPATIBLE
    )


def default_model_for(provider: str, preset: str) -> str:
    """The model a run uses when ``--model`` is not given: Fable for the
    ``high`` and ``ultra`` detail presets, Opus for ``low`` and ``medium``,
    by its Messages API id or its OpenRouter id."""
    fable = preset in FABLE_PRESETS
    if provider == PROVIDER_ANTHROPIC:
        return ANTHROPIC_FABLE_MODEL if fable else ANTHROPIC_OPUS_MODEL
    return OPENROUTER_FABLE_MODEL if fable else OPENROUTER_OPUS_MODEL


class AnthropicClient:
    """Claude through the Anthropic Messages API.

    System turns become the top-level ``system`` prompt; the rest of the
    conversation passes through unchanged. Thinking is adaptive (always on
    for the current Fable and Opus) at ``high`` effort, and a policy decline falls
    back server-side to the model's default fallback. The Messages API has
    no ``seed``, so *seed* is accepted for the protocol and not sent: as
    with any provider, byte-identical output is guaranteed for the
    pipeline after the reply, not for the reply itself.

    The SDK retries 408/409/429/5xx and connection errors itself. Errors
    are reported by type and status only, so nothing from the request
    headers can reach a log or ``report.json``.
    """

    def __init__(
        self, api_key: str, *, client: anthropic.Anthropic | None = None
    ) -> None:
        self._client = client or anthropic.Anthropic(
            api_key=api_key, timeout=REQUEST_TIMEOUT_S, max_retries=len(_RETRY_DELAYS_S)
        )

    def complete(self, messages: list[Message], *, model: str, seed: int) -> str:
        del seed  # not a Messages API parameter; see the class docstring
        system = "\n\n".join(text_of(m) for m in messages if m["role"] == "system")
        conversation: list[BetaMessageParam] = [
            {
                "role": "assistant" if m["role"] == "assistant" else "user",
                "content": _anthropic_content(m["content"]),
            }
            for m in messages
            if m["role"] != "system"
        ]
        try:
            with self._client.beta.messages.stream(
                model=model,
                max_tokens=ANTHROPIC_MAX_TOKENS,
                messages=conversation,
                output_config={"effort": ANTHROPIC_EFFORT},
                betas=[ANTHROPIC_FALLBACK_BETA],
                fallbacks="default",
                system=system or anthropic.omit,
            ) as stream:
                response = stream.get_final_message()
        except anthropic.APIStatusError as exc:
            raise ModelError(
                f"model request returned HTTP {exc.status_code} ({type(exc).__name__})"
            ) from None
        except anthropic.APIError as exc:
            raise ModelError(f"model request failed: {type(exc).__name__}") from None

        if response.stop_reason == "refusal":
            details = getattr(response, "stop_details", None)
            category = getattr(details, "category", None)
            raise ModelError(f"model declined the request (category: {category})")
        text = "".join(block.text for block in response.content if block.type == "text")
        if not text.strip():
            raise ModelError(
                f"model returned an empty reply (stop_reason: {response.stop_reason})"
            )
        return text


class OpenAICompatibleClient:
    """``POST {base_url}/chat/completions`` with temperature 0 and a seed.

    ``seed`` is forwarded to the provider, which makes sampling
    reproducible where the provider supports it. Providers only promise
    best effort, so byte-identical output across runs is guaranteed for
    the pipeline *after* the model reply, not for the reply itself.
    """

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._api_key = api_key
        self._base_url = (
            base_url or os.environ.get(BASE_URL_ENV, "").strip() or DEFAULT_BASE_URL
        ).rstrip("/")
        self._transport = transport

    def complete(self, messages: list[Message], *, model: str, seed: int) -> str:
        body: dict[str, Any] = {
            "model": model,
            "messages": [
                {**m, "content": _openai_content(m.get("content"))} for m in messages
            ],
            "temperature": 0,
            "seed": seed,
            "max_tokens": MAX_TOKENS,
        }
        headers = {"Authorization": f"Bearer {self._api_key}"}
        url = f"{self._base_url}/chat/completions"

        last_status: int | None = None
        with httpx.Client(
            timeout=REQUEST_TIMEOUT_S, transport=self._transport
        ) as client:
            for delay in (*_RETRY_DELAYS_S, None):
                try:
                    resp = client.post(url, json=body, headers=headers)
                except httpx.HTTPError as exc:
                    # The exception text can echo the request; keep only
                    # its type so nothing from the headers can leak.
                    if delay is None:
                        raise ModelError(
                            f"model request failed: {type(exc).__name__}"
                        ) from None
                    time.sleep(delay)
                    continue
                last_status = resp.status_code
                if resp.status_code in _RETRY_STATUSES and delay is not None:
                    time.sleep(delay)
                    continue
                if resp.status_code != 200:
                    raise ModelError(
                        f"model request returned HTTP {resp.status_code}: "
                        f"{resp.text[:300]}"
                    )
                return _content_of(resp.json())
        raise ModelError(f"model request failed after retries (HTTP {last_status})")


def _content_of(payload: Any) -> str:
    try:
        content = payload["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        raise ModelError("model response had no choices[0].message.content") from None
    if not isinstance(content, str) or not content.strip():
        raise ModelError("model returned an empty reply")
    return content
