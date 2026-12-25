"""Memory compact — compress and summarize chunks using an LLM.

Supports OpenAI (default), Anthropic, and Gemini as LLM backends.
API keys are read from environment variables:
    OPENAI_API_KEY / OPENAI_BASE_URL
    ANTHROPIC_API_KEY
    GOOGLE_API_KEY
"""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Any

from .config import ConfigEnvVarError, LLMProviderConfig, SummarizeConfig, resolve_env_ref

logger = logging.getLogger(__name__)

DEFAULT_OPENAI_MODEL = "gpt-6-luna"

COMPACT_PROMPT = """\
You are a knowledge compression assistant. Given the following chunks of text \
from a knowledge base, create a concise but comprehensive summary that preserves \
all key facts, decisions, code patterns, and actionable insights.

Chunks:
{chunks}

Write a clear, well-structured markdown summary. Use headings and bullet points. \
Preserve technical details, code snippets, and specific decisions."""


async def compact_chunks(
    chunks: list[dict[str, Any]],
    *,
    llm_provider: str = "openai",
    model: str | None = None,
    prompt_template: str | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
) -> str:
    """Compress *chunks* into a summary using an LLM.

    Parameters
    ----------
    chunks:
        List of chunk dicts (must contain ``"content"`` key).
    llm_provider:
        One of ``"openai"``, ``"anthropic"``, ``"gemini"``.
    model:
        Override the default model for the provider.
    prompt_template:
        Custom prompt template.  Must contain ``{chunks}`` placeholder.
        Defaults to the built-in ``COMPACT_PROMPT``.
    base_url:
        Custom base URL for OpenAI-compatible API endpoints.  Only used
        when *llm_provider* is ``"openai"``.
    api_key:
        API key for the LLM provider.  Only used when *llm_provider* is
        ``"openai"``.

    Returns
    -------
    str
        The compressed summary markdown.
    """
    if not chunks:
        return ""
    combined = "\n\n---\n\n".join(c["content"] for c in chunks)
    template = prompt_template or COMPACT_PROMPT
    if "{chunks}" not in template:
        raise ValueError("prompt_template must include the {chunks} placeholder")
    prompt = template.format(chunks=combined)

    if llm_provider == "openai":
        return await _compact_openai(prompt, model or DEFAULT_OPENAI_MODEL, base_url=base_url, api_key=api_key)
    elif llm_provider == "anthropic":
        return await _compact_anthropic(prompt, model or "claude-sonnet-5-5")
    elif llm_provider == "gemini":
        return await _compact_gemini(prompt, model or "gemini-3-flash-preview")
    else:
        raise ValueError(f"Unknown LLM provider {llm_provider!r}. Available: openai, anthropic, gemini")


async def summarize_text(
    prompt: str,
    *,
    llm_provider: str,
    model: str | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
    timeout: float | None = None,
) -> str:
    """Summarize preformatted text with a memsearch-managed LLM provider.

    *api_key* is only used for OpenAI types; Anthropic and Gemini read their
    key from the environment. *timeout* limits each request, in seconds.
    """
    if llm_provider not in ("openai", "openai-compatible"):
        api_key = None
    return await _generate(prompt, llm_provider, model, base_url=base_url, api_key=api_key, timeout=timeout)


async def _generate(
    prompt: str,
    llm_provider: str,
    model: str | None,
    *,
    base_url: str | None,
    api_key: str | None,
    timeout: float | None,
) -> str:
    provider = "openai" if llm_provider == "openai-compatible" else llm_provider
    options: dict[str, Any] = {}
    if api_key:
        options["api_key"] = api_key
    if timeout:
        options["timeout"] = timeout
    if provider == "openai":
        return await _compact_openai(prompt, model or DEFAULT_OPENAI_MODEL, base_url=base_url, **options)
    if provider == "anthropic":
        return await _compact_anthropic(prompt, model or "claude-sonnet-5-5", **options)
    if provider == "gemini":
        return await _compact_gemini(prompt, model or "gemini-3-flash-preview", **options)
    raise ValueError(
        f"Unknown LLM provider type {llm_provider!r}. Available: openai, openai-compatible, anthropic, gemini"
    )


class SummarizeError(RuntimeError):
    """No configured provider returned a summary.

    The message holds only provider names, exception types and HTTP statuses.
    Provider error text is left out because it can echo credentials.
    """


class EmptyResponseError(ValueError):
    """The provider answered without any text."""


# Read by each SDK when a tier has no api_key of its own.
_KEY_ENV_VARS = {
    "openai": ("OPENAI_API_KEY",),
    "openai-compatible": ("OPENAI_API_KEY",),
    "anthropic": ("ANTHROPIC_API_KEY",),
    "gemini": ("GOOGLE_API_KEY", "GEMINI_API_KEY"),
}

# Matched by name because the Anthropic and Gemini SDKs are optional: the
# OpenAI/Anthropic connection error, then the httpx and aiohttp ones that
# google-genai lets through.
_CONNECTION_ERRORS = {"APIConnectionError", "TransportError", "ClientConnectionError"}


def _has_key(tier: LLMProviderConfig) -> bool:
    if not tier.api_key:
        return any(os.environ.get(name) for name in _KEY_ENV_VARS[tier.type])
    try:
        return bool(resolve_env_ref(tier.api_key))
    except ConfigEnvVarError:
        return False


def _http_status(exc: Exception) -> int | None:
    # OpenAI and Anthropic use status_code; google-genai uses code.
    for value in (getattr(exc, "status_code", None), getattr(exc, "code", None)):
        if isinstance(value, int):
            return value
    return None


def _is_retryable(exc: Exception) -> bool:
    """Whether another provider may succeed where this one failed."""
    status = _http_status(exc)
    if status is not None:
        return status in (408, 409, 425, 429) or status >= 500
    if isinstance(exc, (EmptyResponseError, TimeoutError, asyncio.TimeoutError, ConnectionError)):
        return True
    return any(cls.__name__ in _CONNECTION_ERRORS for cls in type(exc).__mro__)


async def summarize_with_fallback(
    prompt: str,
    *,
    llm_provider: str,
    model: str | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
    settings: SummarizeConfig,
) -> str:
    """Summarize *prompt*, trying ``settings.fallback`` in order if the given provider fails.

    Moves on after a rate limit, server error, timeout, connection error or
    empty answer. Any other error stops the chain. Without fallback tiers this
    is a plain :func:`summarize_text` call.
    """
    if not settings.fallback:
        return await summarize_text(prompt, llm_provider=llm_provider, model=model, base_url=base_url, api_key=api_key)

    primary = LLMProviderConfig(type=llm_provider, model=model or "", base_url=base_url or "", api_key=api_key or "")
    loop = asyncio.get_running_loop()
    deadline = loop.time() + settings.timeout_seconds
    failures: list[str] = []
    for tier in (primary, *settings.fallback):
        if tier is not primary and not _has_key(tier):
            continue
        remaining = deadline - loop.time()
        if remaining <= 0:
            failures.append("time budget used up")
            break
        tier_timeout = min(settings.tier_timeout_seconds, remaining)
        call = summarize_text if tier is primary else _generate
        label = f"{tier.type}/{tier.model or 'default'}"
        try:
            summary = await asyncio.wait_for(
                call(
                    prompt,
                    llm_provider=tier.type,
                    model=tier.model or None,
                    base_url=tier.base_url or None,
                    api_key=tier.api_key or None,
                    timeout=min(settings.attempt_timeout_seconds, tier_timeout),
                ),
                tier_timeout,
            )
            if not summary.strip():
                raise EmptyResponseError
        except Exception as exc:
            # An unset env: reference or unusable provider setting: report it as without fallbacks.
            if type(exc) in (ConfigEnvVarError, ValueError):
                raise
            status = _http_status(exc)
            failures.append(f"{label}: {type(exc).__name__}" + (f" (HTTP {status})" if status else ""))
            if not _is_retryable(exc):
                break
        else:
            if failures:
                logger.warning("Summarized by fallback %s after %s", label, "; ".join(failures))
            return summary
    raise SummarizeError(f"Summarize failed: {'; '.join(failures)}")


def openai_chat_kwargs(model: str) -> dict[str, str]:
    """Model options shared by text summaries and tool-assisted maintenance."""
    kwargs = {"model": model}
    if model == "gpt-6-luna":
        # GPT-6 Luna supports Chat Completions function calls with reasoning disabled.
        kwargs["reasoning_effort"] = "none"
    return kwargs


async def _compact_openai(
    prompt: str,
    model: str,
    *,
    base_url: str | None = None,
    api_key: str | None = None,
    timeout: float | None = None,
) -> str:
    import openai

    kwargs: dict = {}
    resolved_base_url = resolve_env_ref(base_url) if base_url else os.environ.get("OPENAI_BASE_URL")
    if resolved_base_url:
        kwargs["base_url"] = resolved_base_url
    if api_key:
        kwargs["api_key"] = resolve_env_ref(api_key)

    client = openai.AsyncOpenAI(**kwargs)
    resp = await client.chat.completions.create(
        messages=[{"role": "user", "content": prompt}],
        **openai_chat_kwargs(model),
        **({"timeout": timeout} if timeout else {}),
    )
    return resp.choices[0].message.content or ""


async def _compact_anthropic(
    prompt: str, model: str, *, api_key: str | None = None, timeout: float | None = None
) -> str:
    import anthropic

    # Without a key the SDK reads ANTHROPIC_API_KEY.
    client = anthropic.AsyncAnthropic(**({"api_key": resolve_env_ref(api_key)} if api_key else {}))
    kwargs: dict[str, Any] = {"timeout": timeout} if timeout else {}
    if model == "claude-sonnet-5-5":
        # Without tools, this mode skips thinking and returns only text.
        # extra_body supports the minimum Anthropic SDK version as well.
        kwargs["extra_body"] = {"thinking": {"type": "between_tools"}}
    resp = await client.messages.create(
        model=model,
        max_tokens=4096,
        messages=[{"role": "user", "content": prompt}],
        **kwargs,
    )
    # A model may emit a ThinkingBlock before the TextBlock, in which case
    # content[0] has no .text and indexing it raises AttributeError. Pick the
    # first text block instead of assuming its position.
    for block in resp.content:
        if block.type == "text":
            return block.text
    raise EmptyResponseError("Anthropic response contained no text block")


async def _compact_gemini(prompt: str, model: str, *, api_key: str | None = None, timeout: float | None = None) -> str:
    from google import genai

    # Without a key the SDK reads GOOGLE_API_KEY or GEMINI_API_KEY.
    client = genai.Client(**({"api_key": resolve_env_ref(api_key)} if api_key else {}))
    # The SDK also sends its own timeout option to the server, so limit the call here.
    resp = await asyncio.wait_for(
        client.aio.models.generate_content(
            model=model,
            contents=prompt,
        ),
        timeout,
    )
    return resp.text or ""
