"""Text file helpers."""

from __future__ import annotations

import logging
from pathlib import Path

logger = logging.getLogger(__name__)


def read_utf8_text_replace(path: str | Path) -> str:
    """Read text as UTF-8, replacing invalid byte sequences.

    Markdown memory files are expected to be UTF-8, but hooks may append
    agent/tool output that contains malformed bytes. Keep indexing usable
    and preserve as much surrounding text as possible. Strip a leading byte
    order mark after decoding so error offsets refer to the original file.
    """
    p = Path(path)
    data = p.read_bytes()
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as e:
        logger.warning(
            "File %s contains invalid UTF-8 at byte %d; replacing invalid bytes",
            p,
            e.start,
        )
        text = data.decode("utf-8", errors="replace")
    return text.removeprefix("\ufeff")
