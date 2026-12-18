"""Embedding providers — protocol, factory, and concrete implementations."""

from __future__ import annotations

import threading
from typing import Protocol, runtime_checkable


@runtime_checkable
class EmbeddingProvider(Protocol):
    """Minimal interface every embedding backend must satisfy."""

    @property
    def model_name(self) -> str: ...

    @property
    def dimension(self) -> int: ...

    @property
    def batch_size(self) -> int: ...

    async def embed(self, texts: list[str]) -> list[list[float]]: ...


# Provider registry: name -> (module_path, class_name)
_PROVIDERS: dict[str, tuple[str, str]] = {
    "openai": ("memsearch.embeddings.openai", "OpenAIEmbedding"),
    "google": ("memsearch.embeddings.google", "GoogleEmbedding"),
    "voyage": ("memsearch.embeddings.voyage", "VoyageEmbedding"),
    "jina": ("memsearch.embeddings.jina", "JinaEmbedding"),
    "mistral": ("memsearch.embeddings.mistral", "MistralEmbedding"),
    "ollama": ("memsearch.embeddings.ollama", "OllamaEmbedding"),
    "local": ("memsearch.embeddings.local", "LocalEmbedding"),
    "onnx": ("memsearch.embeddings.onnx", "OnnxEmbedding"),
}

# Default model for each provider (mirrors the __init__ defaults in each class).
# Kept here so callers can resolve the effective model without importing heavy deps.
DEFAULT_MODELS: dict[str, str] = {
    "openai": "text-embedding-3-small",
    "google": "gemini-embedding-001",
    "voyage": "voyage-3-lite",
    "jina": "jina-embeddings-v4",
    "mistral": "mistral-embed",
    "ollama": "nomic-embed-text",
    "local": "all-MiniLM-L6-v2",
    "onnx": "gpahal/bge-m3-onnx-int8",
}

_INSTALL_HINTS: dict[str, str] = {
    "openai": "pip install memsearch  (or: uv add memsearch)",
    "google": 'pip install "memsearch[google]"  (or: uv add "memsearch[google]")',
    "voyage": 'pip install "memsearch[voyage]"  (or: uv add "memsearch[voyage]")',
    "jina": 'pip install "memsearch[jina]"  (or: uv add "memsearch[jina]")',
    "mistral": 'pip install "memsearch[mistral]"  (or: uv add "memsearch[mistral]")',
    "ollama": 'pip install "memsearch[ollama]"  (or: uv add "memsearch[ollama]")',
    "local": 'pip install "memsearch[local]"  (or: uv add "memsearch[local]")',
    "onnx": 'pip install "memsearch[onnx]"  (or: uv add "memsearch[onnx]")',
}

# Cache of provider instances keyed by their full factory configuration.
# Constructing a provider can be expensive (the onnx provider loads a model
# into a fresh ``ort.InferenceSession``; the local provider loads a
# sentence-transformers model), so a process serving several collections with
# identical embedding settings shares one instance instead of loading one
# model copy per ``MemSearch`` instance. Keyed on every argument that changes
# construction (including ``api_key``) so distinct configurations never share.
_provider_cache: dict[tuple[str, str | None, int, str | None, str | None], EmbeddingProvider] = {}
_provider_cache_lock = threading.Lock()


def get_provider(
    name: str = "openai",
    *,
    model: str | None = None,
    batch_size: int = 0,
    base_url: str | None = None,
    api_key: str | None = None,
) -> EmbeddingProvider:
    """Instantiate an embedding provider by name.

    Parameters
    ----------
    name:
        One of "openai", "google", "voyage", "ollama", "local", "onnx".
    model:
        Override the default model for the provider.
    batch_size:
        Maximum number of texts per embedding API call.
        ``0`` means use the provider's built-in default.
    base_url:
        Override the API base URL (currently only used by the openai provider).
    api_key:
        Override the API key (currently only used by the openai provider).

    Instances are cached at module level and shared: repeated calls with the
    same ``(name, model, batch_size, base_url, api_key)`` return the same
    object. Pass distinct arguments (or construct the provider class
    directly) when an isolated instance is required.
    """
    if name not in _PROVIDERS:
        raise ValueError(f"Unknown embedding provider {name!r}. Available: {', '.join(sorted(_PROVIDERS))}")

    cache_key = (name, model, batch_size, base_url, api_key)
    # The lock is held for the whole lookup + construction so concurrent
    # initializers requesting the same configuration cannot each load their
    # own model copy (construction is one-time init cost per configuration).
    with _provider_cache_lock:
        cached = _provider_cache.get(cache_key)
        if cached is not None:
            return cached

        module_path, class_name = _PROVIDERS[name]
        try:
            import importlib

            mod = importlib.import_module(module_path)
        except ImportError as exc:
            hint = _INSTALL_HINTS.get(name, "")
            raise ImportError(f"Embedding provider {name!r} requires extra dependencies. Install with: {hint}") from exc

        cls = getattr(mod, class_name)
        kwargs: dict = {}
        if model is not None:
            kwargs["model"] = model
        if batch_size > 0:
            kwargs["batch_size"] = batch_size
        if name == "openai":
            if base_url:
                kwargs["base_url"] = base_url
            if api_key:
                kwargs["api_key"] = api_key
        elif name in ("jina", "mistral") and api_key:
            kwargs["api_key"] = api_key
        provider = cls(**kwargs)
        _provider_cache[cache_key] = provider
        return provider


__all__ = ["DEFAULT_MODELS", "EmbeddingProvider", "get_provider"]
