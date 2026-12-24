"""Lightweight token estimation helper shared across AI pacing and chunking."""

import math


def estimate_tokens(text: str, *, chars_per_token: float = 4.0) -> int:
    """Estimate token count for text using a conservative character-ratio heuristic."""
    if not text:
        return 0
    return max(1, math.ceil(len(text) / chars_per_token))
