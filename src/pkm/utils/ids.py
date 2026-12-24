"""Identifier generation utilities."""

import uuid


def new_id(prefix: str | None = None) -> str:
    """Generate a unique string identifier, optionally prefixed."""
    raw = uuid.uuid4().hex
    return f"{prefix}_{raw}" if prefix else raw

