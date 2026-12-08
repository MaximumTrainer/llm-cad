"""``AnthropicClient`` and provider selection for ``generate-course`` (SPEC 10.5).

The Messages API is never called live here: requests go through the real
``anthropic`` SDK into a mock transport, so the test sees the exact body
the SDK would send.
"""

from __future__ import annotations

import json
from typing import Any

import anthropic
import httpx2
import pytest

from cad_mcp import cli
from cad_mcp.llm_client import (
    ANTHROPIC_DEFAULT_MODEL,
    ANTHROPIC_FABLE_MODEL,
    ANTHROPIC_OPUS_MODEL,
    DEFAULT_MODEL,
    OPENROUTER_FABLE_MODEL,
    OPENROUTER_OPUS_MODEL,
    PROVIDER_ENV,
    AnthropicClient,
    Message,
    ModelError,
    OpenAICompatibleClient,
    default_model_for,
    image_block,
    provider_for,
    text_block,
)

KEY = "sk-ant-secret-123"


def _reply(text: str, stop_reason: str = "end_turn", **extra: Any) -> dict[str, Any]:
    return {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": ANTHROPIC_DEFAULT_MODEL,
        "content": [{"type": "text", "text": text}] if text else [],
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": {"input_tokens": 10, "output_tokens": 5},
        **extra,
    }


def _sse_stream(
    blocks: list[dict[str, Any]],
    stop_reason: str,
    stop_details: dict[str, Any] | None = None,
) -> httpx2.Response:
    """A streaming Messages-API response that yields *blocks* in order,
    then a ``message_delta`` carrying *stop_reason* (and optionally
    *stop_details*). A block is one of::

        {"type": "text", "text": "..."}
        {"type": "thinking", "thinking": "...", "signature": "..."}

    The wire format matches what the real API emits for SSE streaming, so
    the SDK's stream manager assembles a ``BetaMessage`` from it exactly
    as it would from the live service."""
    message = {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": ANTHROPIC_DEFAULT_MODEL,
        "content": [],
        "stop_reason": None,
        "stop_sequence": None,
        "usage": {"input_tokens": 10, "output_tokens": 0},
    }
    events: list[tuple[str, dict[str, Any]]] = [
        ("message_start", {"type": "message_start", "message": message})
    ]
    for i, block in enumerate(blocks):
        if block["type"] == "text":
            events.append(
                (
                    "content_block_start",
                    {
                        "type": "content_block_start",
                        "index": i,
                        "content_block": {"type": "text", "text": ""},
                    },
                )
            )
            if block.get("text"):
                events.append(
                    (
                        "content_block_delta",
                        {
                            "type": "content_block_delta",
                            "index": i,
                            "delta": {"type": "text_delta", "text": block["text"]},
                        },
                    )
                )
        elif block["type"] == "thinking":
            events.append(
                (
                    "content_block_start",
                    {
                        "type": "content_block_start",
                        "index": i,
                        "content_block": {
                            "type": "thinking",
                            "thinking": "",
                            "signature": "",
                        },
                    },
                )
            )
            if block.get("thinking"):
                events.append(
                    (
                        "content_block_delta",
                        {
                            "type": "content_block_delta",
                            "index": i,
                            "delta": {
                                "type": "thinking_delta",
                                "thinking": block["thinking"],
                            },
                        },
                    )
                )
            if block.get("signature"):
                events.append(
                    (
                        "content_block_delta",
                        {
                            "type": "content_block_delta",
                            "index": i,
                            "delta": {
                                "type": "signature_delta",
                                "signature": block["signature"],
                            },
                        },
                    )
                )
        events.append(
            ("content_block_stop", {"type": "content_block_stop", "index": i})
        )
    delta: dict[str, Any] = {"stop_reason": stop_reason, "stop_sequence": None}
    if stop_details is not None:
        delta["stop_details"] = stop_details
    events.append(
        (
            "message_delta",
            {
                "type": "message_delta",
                "delta": delta,
                "usage": {"output_tokens": 5},
            },
        )
    )
    events.append(("message_stop", {"type": "message_stop"}))
    lines: list[str] = []
    for event_type, payload in events:
        lines.append(f"event: {event_type}")
        lines.append(f"data: {json.dumps(payload)}")
        lines.append("")
    body = ("\n".join(lines) + "\n").encode()
    return httpx2.Response(
        200, headers={"content-type": "text/event-stream"}, content=body
    )


def _client(handler: Any) -> AnthropicClient:
    sdk = anthropic.Anthropic(
        api_key=KEY,
        max_retries=0,
        http_client=anthropic.DefaultHttpxClient(
            transport=httpx2.MockTransport(handler)
        ),
    )
    return AnthropicClient(KEY, client=sdk)


CONVERSATION: list[Message] = [
    {"role": "system", "content": "You write CadQuery."},
    {"role": "user", "content": "Plan the course."},
    {"role": "assistant", "content": "{}"},
    {"role": "user", "content": "Fix the error."},
]


def test_sends_system_on_top_and_the_rest_unchanged() -> None:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return _sse_stream([{"type": "text", "text": "result = 1"}], "end_turn")

    text = _client(handler).complete(
        CONVERSATION, model=ANTHROPIC_DEFAULT_MODEL, seed=7
    )

    assert text == "result = 1"
    request = seen[0]
    assert request.url.path == "/v1/messages"
    body = json.loads(request.content)
    assert body["model"] == ANTHROPIC_DEFAULT_MODEL
    # Streaming is on so the SDK does not reject the full max_tokens budget.
    assert body["stream"] is True
    assert body["system"] == "You write CadQuery."
    assert [m["role"] for m in body["messages"]] == ["user", "assistant", "user"]
    assert body["output_config"] == {"effort": "high"}
    assert body["fallbacks"] == "default"
    # No sampling parameters: the current models reject them.
    assert "seed" not in body and "temperature" not in body
    assert "server-side-fallback-2026-07-01" in request.headers["anthropic-beta"]
    assert request.headers["x-api-key"] == KEY


def test_sends_a_render_as_a_base64_image_block() -> None:
    """The self-critique round shows the model its own render (#57 FR4)."""
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return _sse_stream([{"type": "text", "text": "{}"}], "end_turn")

    critique: Message = {
        "role": "user",
        "content": [image_block("QUJD"), text_block("Grade it.")],
    }
    _client(handler).complete([*CONVERSATION, critique], model="m", seed=0)
    body = json.loads(seen[0].content)
    assert body["messages"][-1]["content"] == [
        {
            "type": "image",
            "source": {"type": "base64", "media_type": "image/png", "data": "QUJD"},
        },
        {"type": "text", "text": "Grade it."},
    ]
    # Earlier text turns still go through as plain strings.
    assert body["messages"][0]["content"] == "Plan the course."


def test_joins_only_the_text_blocks() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return _sse_stream(
            [
                {"type": "thinking", "thinking": "reason", "signature": "s"},
                {"type": "text", "text": "part one "},
                {"type": "text", "text": "part two"},
            ],
            "end_turn",
        )

    assert (
        _client(handler).complete(CONVERSATION, model="m", seed=0)
        == "part one part two"
    )


def test_a_refusal_is_a_model_error() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return _sse_stream(
            [],
            "refusal",
            stop_details={
                "type": "refusal",
                "category": "cyber",
                "explanation": "x",
            },
        )

    with pytest.raises(ModelError, match=r"declined.*cyber"):
        _client(handler).complete(CONVERSATION, model="m", seed=0)


def test_an_empty_reply_is_a_model_error() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return _sse_stream([], "max_tokens")

    with pytest.raises(ModelError, match=r"empty reply.*max_tokens"):
        _client(handler).complete(CONVERSATION, model="m", seed=0)


def test_http_errors_never_leak_the_key() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            401,
            json={
                "type": "error",
                "error": {"type": "authentication_error", "message": KEY},
            },
        )

    with pytest.raises(ModelError) as exc:
        _client(handler).complete(CONVERSATION, model="m", seed=0)
    assert "401" in str(exc.value)
    assert KEY not in str(exc.value)


def test_provider_follows_the_key_unless_told(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(PROVIDER_ENV, raising=False)
    assert provider_for("sk-ant-api03-x") == "anthropic"
    assert provider_for("sk-or-v1-x") == "openai-compatible"
    monkeypatch.setenv(PROVIDER_ENV, "anthropic")
    assert provider_for("sk-or-v1-x") == "anthropic"
    monkeypatch.setenv(PROVIDER_ENV, "bogus")
    with pytest.raises(ValueError, match=PROVIDER_ENV):
        provider_for("k")
    assert default_model_for("anthropic") == ANTHROPIC_DEFAULT_MODEL
    assert default_model_for("openai-compatible") == DEFAULT_MODEL


@pytest.mark.parametrize(
    ("key", "client_type", "model"),
    [
        ("sk-ant-x", AnthropicClient, ANTHROPIC_DEFAULT_MODEL),
        ("sk-or-v1-x", OpenAICompatibleClient, DEFAULT_MODEL),
    ],
)
def test_cli_picks_the_client_and_default_model_from_the_key(
    key: str,
    client_type: type,
    model: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    monkeypatch.setenv("LLM_CAD_MODEL_API_KEY", key)
    monkeypatch.delenv(PROVIDER_ENV, raising=False)
    monkeypatch.delenv("CAD_MCP_DETAIL", raising=False)
    seen: dict[str, Any] = {}

    def fake_generate(
        course: Any, out: Any, *, client: Any, model: str, **_: Any
    ) -> Any:
        seen["client"], seen["model"] = client, model
        raise SystemExit(0)

    monkeypatch.setattr(cli.course_gen, "load_course", lambda path: object())
    monkeypatch.setattr(cli.course_gen, "generate", fake_generate)
    args = cli.build_parser().parse_args(
        [
            "generate-course",
            "--course-json",
            str(tmp_path / "c.json"),
            "--out",
            str(tmp_path / "o"),
        ]
    )
    with pytest.raises(SystemExit):
        cli.generate_course(args)
    assert isinstance(seen["client"], client_type)
    assert seen["model"] == model


def test_default_model_follows_the_quality_tier() -> None:
    """High and ultra detail default to Fable; low and medium to Opus."""
    assert ANTHROPIC_FABLE_MODEL == "claude-fable-5-2"
    assert ANTHROPIC_OPUS_MODEL == "claude-opus-5-5"
    assert OPENROUTER_FABLE_MODEL == "anthropic/claude-fable-5.2"
    assert OPENROUTER_OPUS_MODEL == "anthropic/claude-opus-5.5"
    for preset in ("high", "ultra"):
        assert default_model_for("anthropic", preset) == ANTHROPIC_FABLE_MODEL
        assert default_model_for("openai-compatible", preset) == OPENROUTER_FABLE_MODEL
    for preset in ("low", "medium"):
        assert default_model_for("anthropic", preset) == ANTHROPIC_OPUS_MODEL
        assert default_model_for("openai-compatible", preset) == OPENROUTER_OPUS_MODEL
    # No preset named: the default preset (high), so Fable.
    assert ANTHROPIC_DEFAULT_MODEL == ANTHROPIC_FABLE_MODEL
    assert DEFAULT_MODEL == OPENROUTER_FABLE_MODEL


@pytest.mark.parametrize("command", ["generate-course", "generate-mountain-kit"])
@pytest.mark.parametrize(
    ("flags", "env", "model"),
    [
        ([], None, ANTHROPIC_FABLE_MODEL),
        (["--detail", "ultra"], None, ANTHROPIC_FABLE_MODEL),
        (["--detail", "high"], None, ANTHROPIC_FABLE_MODEL),
        (["--detail", "medium"], None, ANTHROPIC_OPUS_MODEL),
        (["--detail", "low"], None, ANTHROPIC_OPUS_MODEL),
        ([], "low", ANTHROPIC_OPUS_MODEL),
        (["--detail", "ultra"], "low", ANTHROPIC_FABLE_MODEL),
        (["--detail", "low", "--model", "claude-sonnet-5-5"], None, "claude-sonnet-5-5"),
    ],
)
def test_cli_default_model_follows_detail(
    command: str,
    flags: list[str],
    env: str | None,
    model: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    monkeypatch.setenv("LLM_CAD_MODEL_API_KEY", "sk-ant-x")
    monkeypatch.delenv(PROVIDER_ENV, raising=False)
    if env is None:
        monkeypatch.delenv("CAD_MCP_DETAIL", raising=False)
    else:
        monkeypatch.setenv("CAD_MCP_DETAIL", env)
    seen: dict[str, Any] = {}

    def fake_generate(*_: Any, model: str, **__: Any) -> Any:
        seen["model"] = model
        raise SystemExit(0)

    if command == "generate-course":
        monkeypatch.setattr(cli.course_gen, "load_course", lambda path: object())
        monkeypatch.setattr(cli.course_gen, "generate", fake_generate)
        argv = ["generate-course", "--course-json", str(tmp_path / "c.json")]
        run = cli.generate_course
    else:
        monkeypatch.setattr(cli.mountain_kit, "generate", fake_generate)
        argv = ["generate-mountain-kit"]
        run = cli.generate_mountain_kit
    args = cli.build_parser().parse_args(
        [*argv, "--out", str(tmp_path / "o"), *flags]
    )
    with pytest.raises(SystemExit):
        run(args)
    assert seen["model"] == model


def test_cli_rejects_an_unknown_provider(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("LLM_CAD_MODEL_API_KEY", "k")
    monkeypatch.setenv(PROVIDER_ENV, "bogus")
    out = tmp_path / "o"
    args = cli.build_parser().parse_args(
        [
            "generate-course",
            "--course-json",
            str(tmp_path / "c.json"),
            "--out",
            str(out),
        ]
    )
    assert cli.generate_course(args) == cli.EXIT_USAGE
    assert not out.exists()
    assert PROVIDER_ENV in capsys.readouterr().err
