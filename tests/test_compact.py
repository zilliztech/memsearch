from __future__ import annotations

import asyncio
import json
import sys
import time
from types import SimpleNamespace

import httpx
import openai
import pytest

from memsearch import compact as compact_module
from memsearch.config import ConfigEnvVarError, LLMProviderConfig, SummarizeConfig


@pytest.mark.asyncio
async def test_compact_chunks_returns_empty_string_for_empty_input() -> None:
    assert await compact_module.compact_chunks([]) == ""


@pytest.mark.asyncio
async def test_compact_chunks_dispatches_to_openai(monkeypatch) -> None:
    captured: dict[str, str | None] = {}

    async def fake_openai(prompt: str, model: str, *, base_url: str | None = None, api_key: str | None = None) -> str:
        captured["prompt"] = prompt
        captured["model"] = model
        captured["base_url"] = base_url
        captured["api_key"] = api_key
        return "openai-summary"

    monkeypatch.setattr(compact_module, "_compact_openai", fake_openai)

    result = await compact_module.compact_chunks(
        [{"content": "alpha"}, {"content": "beta"}],
        llm_provider="openai",
        model="gpt-test",
        base_url="https://example.invalid/v1",
        api_key="env:OPENAI_API_KEY",
    )

    assert result == "openai-summary"
    assert captured == {
        "prompt": compact_module.COMPACT_PROMPT.format(chunks="alpha\n\n---\n\nbeta"),
        "model": "gpt-test",
        "base_url": "https://example.invalid/v1",
        "api_key": "env:OPENAI_API_KEY",
    }


@pytest.mark.asyncio
async def test_openai_compact_uses_default_temperature(monkeypatch) -> None:
    captured: dict[str, object] = {}

    class FakeCompletions:
        async def create(self, **kwargs):
            captured.update(kwargs)
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="summary"))])

    class FakeAsyncOpenAI:
        def __init__(self, **kwargs):
            captured["client_kwargs"] = kwargs
            self.chat = SimpleNamespace(completions=FakeCompletions())

    monkeypatch.setitem(sys.modules, "openai", SimpleNamespace(AsyncOpenAI=FakeAsyncOpenAI))

    result = await compact_module._compact_openai("prompt", "gpt-5-mini")

    assert result == "summary"
    assert captured["model"] == "gpt-5-mini"
    assert "temperature" not in captured


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content",
    [
        [SimpleNamespace(type="text", text="summary")],
        [
            SimpleNamespace(type="thinking", thinking="considering...", signature="sig"),
            SimpleNamespace(type="text", text="summary"),
        ],
        [
            SimpleNamespace(type="thinking", thinking="considering...", signature="sig"),
            SimpleNamespace(type="redacted_thinking", data="redacted"),
            SimpleNamespace(type="text", text="summary"),
        ],
    ],
    ids=["text-first", "thinking-first", "multiple-non-text-blocks"],
)
async def test_anthropic_compact_returns_first_text_block(monkeypatch, content) -> None:
    """Anthropic responses may contain non-text blocks before their text."""

    class FakeMessages:
        async def create(self, **kwargs):
            return SimpleNamespace(content=content)

    class FakeAsyncAnthropic:
        def __init__(self, **kwargs):
            self.messages = FakeMessages()

    monkeypatch.setitem(sys.modules, "anthropic", SimpleNamespace(AsyncAnthropic=FakeAsyncAnthropic))

    assert await compact_module._compact_anthropic("prompt", "claude-test") == "summary"


@pytest.mark.asyncio
async def test_anthropic_compact_raises_when_no_text_block(monkeypatch) -> None:
    """A successful compact must not silently accept a response without text."""

    class FakeMessages:
        async def create(self, **kwargs):
            return SimpleNamespace(
                content=[
                    SimpleNamespace(type="thinking", thinking="...", signature="sig"),
                    SimpleNamespace(type="redacted_thinking", data="redacted"),
                ]
            )

    class FakeAsyncAnthropic:
        def __init__(self, **kwargs):
            self.messages = FakeMessages()

    monkeypatch.setitem(sys.modules, "anthropic", SimpleNamespace(AsyncAnthropic=FakeAsyncAnthropic))

    with pytest.raises(ValueError, match="Anthropic response contained no text block"):
        await compact_module._compact_anthropic("prompt", "claude-test")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "block, missing_attribute",
    [
        (SimpleNamespace(text="summary"), "type"),
        (SimpleNamespace(type="text"), "text"),
    ],
)
async def test_anthropic_compact_rejects_malformed_blocks(monkeypatch, block, missing_attribute) -> None:
    """Malformed SDK objects must remain visible as protocol errors."""

    class FakeMessages:
        async def create(self, **kwargs):
            return SimpleNamespace(content=[block])

    class FakeAsyncAnthropic:
        def __init__(self, **kwargs):
            self.messages = FakeMessages()

    monkeypatch.setitem(sys.modules, "anthropic", SimpleNamespace(AsyncAnthropic=FakeAsyncAnthropic))

    with pytest.raises(AttributeError, match=missing_attribute):
        await compact_module._compact_anthropic("prompt", "claude-test")


@pytest.mark.asyncio
async def test_compact_chunks_dispatches_to_anthropic(monkeypatch) -> None:
    captured: dict[str, str] = {}

    async def fake_anthropic(prompt: str, model: str) -> str:
        captured["prompt"] = prompt
        captured["model"] = model
        return "anthropic-summary"

    monkeypatch.setattr(compact_module, "_compact_anthropic", fake_anthropic)

    result = await compact_module.compact_chunks(
        [{"content": "memory chunk"}],
        llm_provider="anthropic",
    )

    assert result == "anthropic-summary"
    assert captured["model"] == "claude-sonnet-5-5"
    assert "memory chunk" in captured["prompt"]


@pytest.mark.asyncio
async def test_summarize_text_dispatches_to_anthropic(monkeypatch) -> None:
    captured: dict[str, str] = {}

    async def fake_anthropic(prompt: str, model: str) -> str:
        captured["prompt"] = prompt
        captured["model"] = model
        return "anthropic-note"

    monkeypatch.setattr(compact_module, "_compact_anthropic", fake_anthropic)

    result = await compact_module.summarize_text("note text", llm_provider="anthropic")

    assert result == "anthropic-note"
    assert captured == {"prompt": "note text", "model": "claude-sonnet-5-5"}


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["summarize", "compact"])
@pytest.mark.parametrize("model", [None, "claude-sonnet-5-5", "claude-sonnet-4-6", "custom-model"])
async def test_anthropic_summary_request_thinking_policy(monkeypatch, operation, model) -> None:
    anthropic = pytest.importorskip("anthropic")
    httpx = pytest.importorskip("httpx")
    requests = []

    def respond(request):
        body = json.loads(request.content)
        requests.append(body)
        return httpx.Response(
            200,
            json={
                "id": "msg_test",
                "type": "message",
                "role": "assistant",
                "model": body["model"],
                "content": [{"type": "text", "text": "memory summary"}],
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": {"input_tokens": 10, "output_tokens": 3},
            },
        )

    async with anthropic.AsyncAnthropic(
        api_key="test-key",
        base_url="https://example.invalid",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    ) as client:
        monkeypatch.setattr(anthropic, "AsyncAnthropic", lambda: client)
        if operation == "summarize":
            result = await compact_module.summarize_text("Remember this.", llm_provider="anthropic", model=model)
        else:
            result = await compact_module.compact_chunks(
                [{"content": "Remember this."}], llm_provider="anthropic", model=model
            )

    assert result == "memory summary"
    assert len(requests) == 1
    body = requests[0]
    assert body["model"] == (model or "claude-sonnet-5-5")
    assert body["max_tokens"] == 4096
    assert "tools" not in body
    if model in (None, "claude-sonnet-5-5"):
        assert body["thinking"] == {"type": "between_tools"}
    else:
        assert "thinking" not in body


@pytest.mark.asyncio
async def test_compact_chunks_dispatches_to_gemini(monkeypatch) -> None:
    captured: dict[str, str] = {}

    async def fake_gemini(prompt: str, model: str) -> str:
        captured["prompt"] = prompt
        captured["model"] = model
        return "gemini-summary"

    monkeypatch.setattr(compact_module, "_compact_gemini", fake_gemini)

    result = await compact_module.compact_chunks(
        [{"content": "memory chunk"}],
        llm_provider="gemini",
        prompt_template="Summarize:\n{chunks}",
    )

    assert result == "gemini-summary"
    assert captured == {
        "prompt": "Summarize:\nmemory chunk",
        "model": "gemini-3-flash-preview",
    }


@pytest.mark.asyncio
async def test_compact_chunks_rejects_prompt_without_chunks_placeholder() -> None:
    with pytest.raises(ValueError, match=r"prompt_template must include the \{chunks\} placeholder"):
        await compact_module.compact_chunks(
            [{"content": "x"}],
            prompt_template="Summarize the memory carefully.",
        )


@pytest.mark.asyncio
async def test_compact_chunks_rejects_unknown_provider() -> None:
    with pytest.raises(ValueError, match="Unknown LLM provider"):
        await compact_module.compact_chunks([{"content": "x"}], llm_provider="unknown")


class FakeStatusError(Exception):
    """Shaped like an OpenAI/Anthropic status error, with a message that echoes the key."""

    def __init__(self, status: int) -> None:
        super().__init__(f"Incorrect API key provided: {SECRET}")
        self.status_code = status


SECRET = "sk-secret-value"
GEMINI = LLMProviderConfig(type="gemini", model="backup-1")
GROQ = LLMProviderConfig(
    type="openai-compatible", model="backup-2", base_url="https://groq.invalid/v1", api_key="env:GROQ_API_KEY"
)


@pytest.fixture
def providers(monkeypatch):
    """Stub every provider. ``replies`` maps a model to its text, an exception, or a delay in seconds."""
    replies: dict[str, object] = {}
    calls: list[tuple[str, dict]] = []

    async def fake(prompt: str, model: str, **kwargs) -> str:
        calls.append((model, kwargs))
        reply = replies[model]
        if isinstance(reply, float):
            await asyncio.sleep(reply)
            return "too late"
        if isinstance(reply, Exception):
            raise reply
        return reply

    for name in ("_compact_openai", "_compact_anthropic", "_compact_gemini"):
        monkeypatch.setattr(compact_module, name, fake)
    monkeypatch.setenv("GOOGLE_API_KEY", "test-google")
    monkeypatch.setenv("GROQ_API_KEY", "test-groq")
    return SimpleNamespace(replies=replies, calls=calls)


async def _summarize_with(*fallback: LLMProviderConfig, **limits) -> str:
    return await compact_module.summarize_with_fallback(
        "note",
        llm_provider="openai",
        model="primary",
        api_key=SECRET,
        settings=SummarizeConfig(fallback=list(fallback), **limits),
    )


@pytest.mark.asyncio
async def test_no_fallback_keeps_the_single_unlimited_call(providers) -> None:
    error = FakeStatusError(429)
    providers.replies["primary"] = error

    with pytest.raises(FakeStatusError) as excinfo:
        await _summarize_with()

    assert excinfo.value is error
    assert providers.calls == [("primary", {"base_url": None, "api_key": SECRET})]


@pytest.mark.asyncio
async def test_fallback_not_used_when_primary_works(providers) -> None:
    providers.replies["primary"] = "- done"

    assert await _summarize_with(GEMINI) == "- done"
    assert [model for model, _ in providers.calls] == ["primary"]


def _sdk_connection_errors() -> list[Exception]:
    request = httpx.Request("POST", "https://example.invalid")
    return [
        openai.APIConnectionError(request=request),
        openai.APITimeoutError(request=request),
        httpx.ConnectError("refused"),
        httpx.ReadTimeout("slow"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        *(FakeStatusError(status) for status in (408, 409, 425, 429, 500, 503, 529)),
        TimeoutError(),
        asyncio.TimeoutError(),
        ConnectionResetError(),
        *_sdk_connection_errors(),
        compact_module.EmptyResponseError("no text block"),
        "",
        " \n",
    ],
    ids=repr,
)
async def test_fallback_after_retryable_failure(providers, failure) -> None:
    providers.replies.update({"primary": failure, "backup-1": failure, "backup-2": "- saved"})

    assert await _summarize_with(GEMINI, GROQ) == "- saved"
    assert [model for model, _ in providers.calls] == ["primary", "backup-1", "backup-2"]
    assert providers.calls[-1][1]["base_url"] == "https://groq.invalid/v1"
    assert providers.calls[-1][1]["api_key"] == "env:GROQ_API_KEY"


@pytest.mark.asyncio
async def test_fallback_after_gemini_status_error(providers) -> None:
    errors = pytest.importorskip("google.genai.errors")
    providers.replies.update(
        {
            "primary": errors.ServerError(503, {"error": {"message": "high demand"}}),
            "backup-1": errors.ClientError(429, {"error": {"status": "RESOURCE_EXHAUSTED"}}),
            "backup-2": "- saved",
        }
    )

    assert await _summarize_with(GEMINI, GROQ) == "- saved"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [*(FakeStatusError(s) for s in (400, 401, 403, 404)), TypeError()], ids=repr)
async def test_other_errors_stop_the_chain(providers, failure) -> None:
    providers.replies["primary"] = failure

    with pytest.raises(compact_module.SummarizeError):
        await _summarize_with(GEMINI)

    assert [model for model, _ in providers.calls] == ["primary"]


@pytest.mark.asyncio
async def test_unset_primary_key_is_still_a_config_error(monkeypatch) -> None:
    monkeypatch.delenv("UNSET_KEY", raising=False)

    with pytest.raises(ConfigEnvVarError, match="UNSET_KEY"):
        await compact_module.summarize_with_fallback(
            "note", llm_provider="openai", api_key="env:UNSET_KEY", settings=SummarizeConfig(fallback=[GEMINI])
        )


@pytest.mark.asyncio
async def test_tiers_without_a_key_are_skipped(providers, monkeypatch) -> None:
    for name in ("GROQ_API_KEY", "GOOGLE_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    last = LLMProviderConfig(type="anthropic", model="backup-3", api_key="literal-key")
    providers.replies.update({"primary": FakeStatusError(429), "backup-3": "- saved"})

    assert await _summarize_with(GEMINI, GROQ, last) == "- saved"
    assert [model for model, _ in providers.calls] == ["primary", "backup-3"]
    assert providers.calls[-1][1]["api_key"] == "literal-key"


@pytest.mark.asyncio
async def test_slow_tier_is_cut_off(providers) -> None:
    providers.replies.update({"primary": 30.0, "backup-1": "- saved"})

    started = time.monotonic()
    assert await _summarize_with(GEMINI, tier_timeout_seconds=1, attempt_timeout_seconds=5) == "- saved"
    assert time.monotonic() - started < 5
    # An attempt never outlives its tier.
    assert [kwargs["timeout"] for _, kwargs in providers.calls] == [1, 1]


@pytest.mark.asyncio
async def test_total_budget_stops_the_chain(providers) -> None:
    providers.replies.update({"primary": 30.0, "backup-1": "- never reached"})

    started = time.monotonic()
    with pytest.raises(compact_module.SummarizeError, match="time budget used up"):
        await _summarize_with(GEMINI, timeout_seconds=1)
    assert time.monotonic() - started < 5
    assert [model for model, _ in providers.calls] == ["primary"]


@pytest.mark.asyncio
async def test_failure_report_and_log_never_contain_provider_text(providers, caplog) -> None:
    providers.replies.update({"primary": FakeStatusError(429), "backup-1": FakeStatusError(503), "backup-2": "- saved"})

    await _summarize_with(GEMINI, GROQ)
    assert "openai-compatible/backup-2" in caplog.text
    assert "openai/primary: FakeStatusError (HTTP 429)" in caplog.text

    providers.replies["backup-2"] = FakeStatusError(401)
    with pytest.raises(compact_module.SummarizeError) as excinfo:
        await _summarize_with(GEMINI, GROQ)
    assert str(excinfo.value) == (
        "Summarize failed: openai/primary: FakeStatusError (HTTP 429); gemini/backup-1: FakeStatusError (HTTP 503); "
        "openai-compatible/backup-2: FakeStatusError (HTTP 401)"
    )
    for text in (caplog.text, str(excinfo.value)):
        assert SECRET not in text
        assert "groq.invalid" not in text


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["openai", "anthropic", "gemini"])
async def test_attempt_timeout_and_key_reach_the_provider(monkeypatch, provider) -> None:
    """The attempt limit applies to each request, and a tier's own key is resolved and used."""
    seen: dict[str, object] = {}

    class FakeClient:
        def __init__(self, **kwargs) -> None:
            seen.update(kwargs)
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))
            self.messages = SimpleNamespace(create=self.create)
            self.aio = SimpleNamespace(models=SimpleNamespace(generate_content=self.hang))

        async def create(self, **kwargs):
            seen["timeout"] = kwargs["timeout"]
            raise TimeoutError

        async def hang(self, **kwargs):
            await asyncio.sleep(30)

    monkeypatch.setenv("TIER_KEY", "resolved-key")
    monkeypatch.setitem(sys.modules, "openai", SimpleNamespace(AsyncOpenAI=FakeClient))
    monkeypatch.setitem(sys.modules, "anthropic", SimpleNamespace(AsyncAnthropic=FakeClient))
    genai = SimpleNamespace(Client=FakeClient)
    monkeypatch.setitem(sys.modules, "google", SimpleNamespace(genai=genai))
    monkeypatch.setitem(sys.modules, "google.genai", genai)

    with pytest.raises((TimeoutError, asyncio.TimeoutError)):
        await compact_module._generate("note", provider, None, base_url=None, api_key="env:TIER_KEY", timeout=0.05)

    assert seen["api_key"] == "resolved-key"
    if provider != "gemini":
        assert seen["timeout"] == 0.05
