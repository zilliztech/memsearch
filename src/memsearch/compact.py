"""Memory compact — compress and summarize chunks using an LLM.

Supports OpenAI (default), Anthropic, and Gemini as LLM backends.
API keys are read from environment variables:
    OPENAI_API_KEY / OPENAI_BASE_URL
    ANTHROPIC_API_KEY
    GOOGLE_API_KEY
"""

from __future__ import annotations

import os
from typing import Any

from .config import resolve_env_ref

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
) -> str:
    """Summarize preformatted text with a memsearch-managed LLM provider."""
    provider = "openai" if llm_provider == "openai-compatible" else llm_provider
    if provider == "openai":
        return await _compact_openai(prompt, model or DEFAULT_OPENAI_MODEL, base_url=base_url, api_key=api_key)
    if provider == "anthropic":
        extra: dict[str, Any] = {}
        if base_url is not None:
            extra["base_url"] = base_url
        if api_key is not None:
            extra["api_key"] = api_key
        return await _compact_anthropic(prompt, model or "claude-sonnet-5-5", **extra)
    if provider == "gemini":
        extra = {}
        if base_url is not None:
            extra["base_url"] = base_url
        if api_key is not None:
            extra["api_key"] = api_key
        return await _compact_gemini(prompt, model or "gemini-3-flash-preview", **extra)
    raise ValueError(
        f"Unknown LLM provider type {llm_provider!r}. Available: openai, openai-compatible, anthropic, gemini"
    )


def openai_chat_kwargs(model: str) -> dict[str, str]:
    """Model options shared by text summaries and tool-assisted maintenance."""
    kwargs = {"model": model}
    if model == "gpt-6-luna":
        # GPT-6 Luna supports Chat Completions function calls with reasoning disabled.
        kwargs["reasoning_effort"] = "none"
    return kwargs


async def _compact_openai(prompt: str, model: str, *, base_url: str | None = None, api_key: str | None = None) -> str:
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
    )
    return resp.choices[0].message.content or ""


async def _compact_anthropic(
    prompt: str, model: str, *, base_url: str | None = None, api_key: str | None = None
) -> str:
    import anthropic

    kwargs: dict[str, Any] = {}
    if api_key:
        kwargs["api_key"] = resolve_env_ref(api_key)
    if base_url:
        kwargs["base_url"] = resolve_env_ref(base_url)
    client = anthropic.AsyncAnthropic(**kwargs)  # falls back to ANTHROPIC_API_KEY
    kwargs_req: dict[str, Any] = {}
    if model == "claude-sonnet-5-5":
        # Without tools, this mode skips thinking and returns only text.
        # extra_body supports the minimum Anthropic SDK version as well.
        kwargs_req["extra_body"] = {"thinking": {"type": "between_tools"}}
    resp = await client.messages.create(
        model=model,
        max_tokens=4096,
        messages=[{"role": "user", "content": prompt}],
        **kwargs_req,
    )
    # A model may emit a ThinkingBlock before the TextBlock, in which case
    # content[0] has no .text and indexing it raises AttributeError. Pick the
    # first text block instead of assuming its position.
    for block in resp.content:
        if block.type == "text":
            return block.text
    raise ValueError("Anthropic response contained no text block")


async def _compact_gemini(
    prompt: str, model: str, *, base_url: str | None = None, api_key: str | None = None
) -> str:
    from google import genai

    kwargs: dict[str, Any] = {}
    if api_key:
        kwargs["api_key"] = resolve_env_ref(api_key)
    if base_url:
        kwargs["http_options"] = {"base_url": resolve_env_ref(base_url)}
    client = genai.Client(**kwargs)  # falls back to GOOGLE_API_KEY
    resp = await client.aio.models.generate_content(
        model=model,
        contents=prompt,
    )
    return resp.text or ""
