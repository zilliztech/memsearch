"""Tokenizer setup shared by the ONNX embedder and reranker."""

from __future__ import annotations

from typing import Any


def load_onnx_tokenizer(path: str, *, max_length: int, padding: bool) -> Any:
    """Return a batch encoder. The reranker handles padding in its NumPy feed."""
    from tokenizers import Tokenizer

    tokenizer = Tokenizer.from_file(path)
    if hasattr(tokenizer, "enable_padding"):
        if padding:
            tokenizer.enable_padding(pad_id=1, pad_token="<pad>")
        else:
            tokenizer.no_padding()
        tokenizer.enable_truncation(max_length=max_length)
        return tokenizer

    # tokenizers 1.x moves encoding to a compiled tokenizer. Compile once per model.
    from tokenizers import Padding, Truncation

    tokenizer.padding = Padding(pad_id=1, pad_token="<pad>") if padding else None
    tokenizer.truncation = Truncation(max_length=max_length)
    return tokenizer.compile()
