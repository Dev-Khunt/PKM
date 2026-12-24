"""Token-aware chronological conversation chunking preserving fenced code blocks."""

import json
import re
from dataclasses import dataclass

from pydantic import BaseModel, ConfigDict, Field

from pkm.domain.enums import MessageRole
from pkm.domain.models import NormalizedConversation, NormalizedMessage
from pkm.normalization.hashing import compute_message_hash, sha256_text
from pkm.utils.tokens import estimate_tokens

__all__ = [
    "ChunkingConfig",
    "ConversationChunk",
    "ConversationChunker",
    "estimate_tokens",
]

_OPEN_FENCE_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})")


class ChunkingConfig(BaseModel):
    """Configuration controlling maximum chunk size and carry-forward context."""

    model_config = ConfigDict(frozen=True)

    max_chunk_tokens: int = Field(default=3_000, ge=200)
    carry_forward_max_chars: int = Field(default=400, ge=0)
    chars_per_token: float = Field(default=4.0, gt=0.0)
    message_overhead_tokens: int = Field(default=8, ge=0)


class ConversationChunk(BaseModel):
    """Chronological slice of a normalized conversation ready for AI extraction."""

    model_config = ConfigDict(frozen=True)

    chunk_index: int = Field(ge=0)
    total_chunks: int = Field(ge=1)
    conversation_title: str
    messages: list[NormalizedMessage]
    start_sequence: int = Field(ge=0)
    end_sequence: int = Field(ge=0)
    estimated_tokens: int = Field(ge=0)
    carry_forward_context: str | None = None
    chunk_hash: str


@dataclass(frozen=True, slots=True)
class _MarkdownSegment:
    is_code: bool
    lines: tuple[str, ...]
    fence_char: str = ""
    fence_len: int = 0
    open_line: str = ""
    close_line: str = ""

    def render(self) -> str:
        if not self.is_code:
            return "\n".join(self.lines)
        parts = [self.open_line, *self.lines]
        if self.close_line:
            parts.append(self.close_line)
        return "\n".join(parts)


def _is_closing_fence(line: str, fence_char: str, fence_len: int) -> bool:
    stripped = line.lstrip(" \t")
    if not stripped:
        return False
    count = 0
    for ch in stripped:
        if ch == fence_char:
            count += 1
        else:
            break
    if count < fence_len:
        return False
    return stripped[count:].strip(" \t") == ""


def _parse_markdown_segments(text: str) -> list[_MarkdownSegment]:
    """Split markdown text into atomic prose paragraphs and fenced code block segments."""
    segments: list[_MarkdownSegment] = []
    prose_buf: list[str] = []
    code_buf: list[str] = []
    fence_char: str | None = None
    fence_len = 0
    open_line = ""

    def _flush_prose() -> None:
        if prose_buf:
            segments.append(_MarkdownSegment(is_code=False, lines=tuple(prose_buf)))
            prose_buf.clear()

    for line in text.split("\n"):
        if fence_char is not None:
            if _is_closing_fence(line, fence_char, fence_len):
                segments.append(
                    _MarkdownSegment(
                        is_code=True,
                        lines=tuple(code_buf),
                        fence_char=fence_char,
                        fence_len=fence_len,
                        open_line=open_line,
                        close_line=line,
                    )
                )
                code_buf.clear()
                fence_char = None
                fence_len = 0
                open_line = ""
            else:
                code_buf.append(line)
            continue

        fence_match = _OPEN_FENCE_RE.match(line)
        if fence_match is not None:
            _flush_prose()
            marker = fence_match.group(1)
            fence_char = marker[0]
            fence_len = len(marker)
            open_line = line
            continue

        if line == "":
            _flush_prose()
            continue

        prose_buf.append(line)

    if fence_char is not None:
        # Unclosed code fence at EOF: close synthetically so downstream markdown stays valid.
        segments.append(
            _MarkdownSegment(
                is_code=True,
                lines=tuple(code_buf),
                fence_char=fence_char,
                fence_len=fence_len,
                open_line=open_line,
                close_line=fence_char * fence_len,
            )
        )
    else:
        _flush_prose()

    return segments


def _hard_slice_line(line: str, max_chars: int) -> list[str]:
    """Split a single overlong line on word boundaries, falling back to hard char slices."""
    if len(line) <= max_chars:
        return [line]

    chunks: list[str] = []
    remaining = line
    while len(remaining) > max_chars:
        split_at = remaining.rfind(" ", 0, max_chars + 1)
        if split_at <= 0:
            split_at = max_chars
            chunks.append(remaining[:split_at])
            remaining = remaining[split_at:]
        else:
            chunks.append(remaining[:split_at].rstrip(" "))
            remaining = remaining[split_at + 1 :].lstrip(" ")
    if remaining:
        chunks.append(remaining)
    return chunks


def _pack_lines_into_chunks(lines: tuple[str, ...], max_chars: int) -> list[str]:
    """Group lines into newline-joined chunks each fitting within `max_chars`."""
    effective_max = max(16, max_chars)
    parts: list[str] = []
    current: list[str] = []
    current_len = 0

    for raw_line in lines:
        for piece in _hard_slice_line(raw_line, effective_max):
            added = len(piece) if not current else len(piece) + 1
            if current and current_len + added > effective_max:
                parts.append("\n".join(current))
                current = [piece]
                current_len = len(piece)
            else:
                current.append(piece)
                current_len += added

    if current:
        parts.append("\n".join(current))
    return parts


class ConversationChunker:
    """Split long normalized conversations into ordered, token-bounded markdown chunks."""

    def __init__(self, config: ChunkingConfig | None = None) -> None:
        self._config = config or ChunkingConfig()

    def _message_tokens(self, msg: NormalizedMessage) -> int:
        return self._config.message_overhead_tokens + estimate_tokens(
            msg.content, chars_per_token=self._config.chars_per_token
        )

    def _clone_part(self, original: NormalizedMessage, content: str) -> NormalizedMessage:
        return original.model_copy(
            update={
                "content": content,
                "content_hash": compute_message_hash(original.role, content),
            }
        )

    def _split_oversized_segment(
        self, segment: _MarkdownSegment, max_content_chars: int
    ) -> list[str]:
        if not segment.is_code:
            return _pack_lines_into_chunks(segment.lines, max_content_chars)

        close_line = segment.close_line or (segment.fence_char * segment.fence_len)
        wrapper_chars = len(segment.open_line) + len(close_line) + 2
        inner_max_chars = max(16, max_content_chars - wrapper_chars)
        body_parts = _pack_lines_into_chunks(segment.lines, inner_max_chars)
        if not body_parts:
            return [segment.render()]
        return [f"{segment.open_line}\n{body}\n{close_line}" for body in body_parts]

    def _split_oversized_message(
        self, msg: NormalizedMessage, *, max_msg_tokens: int
    ) -> list[NormalizedMessage]:
        content_token_budget = max(16, max_msg_tokens - self._config.message_overhead_tokens)
        max_content_chars = max(32, int(content_token_budget * self._config.chars_per_token))

        segments = _parse_markdown_segments(msg.content)
        atomic_pieces: list[str] = []
        for segment in segments:
            rendered = segment.render()
            if len(rendered) <= max_content_chars:
                atomic_pieces.append(rendered)
            else:
                atomic_pieces.extend(self._split_oversized_segment(segment, max_content_chars))

        grouped_texts: list[str] = []
        current_pieces: list[str] = []
        current_len = 0

        for piece in atomic_pieces:
            added = len(piece) if not current_pieces else len(piece) + 2
            if current_pieces and current_len + added > max_content_chars:
                grouped_texts.append("\n\n".join(current_pieces))
                current_pieces = [piece]
                current_len = len(piece)
            else:
                current_pieces.append(piece)
                current_len += added

        if current_pieces:
            grouped_texts.append("\n\n".join(current_pieces))

        return [self._clone_part(msg, part_text) for part_text in grouped_texts]

    def _build_carry_forward(self, prev_messages: list[NormalizedMessage]) -> str | None:
        max_chars = self._config.carry_forward_max_chars
        if max_chars <= 0 or not prev_messages:
            return None

        start_seq = prev_messages[0].sequence_number
        end_seq = prev_messages[-1].sequence_number
        prefix = f"Prior chunk covered messages #{start_seq}..#{end_seq}."

        last_user = next(
            (m.content for m in reversed(prev_messages) if m.role == MessageRole.USER),
            None,
        )
        if not last_user:
            return prefix[:max_chars]

        compact_prompt = " ".join(last_user.split())
        combined = f"{prefix} Last user prompt: {compact_prompt}"
        if len(combined) <= max_chars:
            return combined
        if max_chars <= 3:
            return combined[:max_chars]
        return combined[: max_chars - 3].rstrip() + "..."

    def chunk(self, conversation: NormalizedConversation) -> list[ConversationChunk]:
        """Partition a normalized conversation into ordered chunks within token budget."""
        if not conversation.messages:
            return []

        title_tokens = estimate_tokens(
            conversation.title, chars_per_token=self._config.chars_per_token
        )
        carry_allowance = (
            estimate_tokens(
                "x" * self._config.carry_forward_max_chars,
                chars_per_token=self._config.chars_per_token,
            )
            if self._config.carry_forward_max_chars > 0
            else 0
        )
        body_budget = max(100, self._config.max_chunk_tokens - title_tokens - carry_allowance)

        expanded: list[NormalizedMessage] = []
        for msg in conversation.messages:
            if self._message_tokens(msg) <= body_budget:
                expanded.append(msg)
            else:
                expanded.extend(
                    self._split_oversized_message(msg, max_msg_tokens=body_budget)
                )

        raw_groups: list[list[NormalizedMessage]] = []
        current_group: list[NormalizedMessage] = []
        current_tokens = 0

        for item in expanded:
            item_tokens = self._message_tokens(item)
            if current_group and current_tokens + item_tokens > body_budget:
                raw_groups.append(current_group)
                current_group = [item]
                current_tokens = item_tokens
            else:
                current_group.append(item)
                current_tokens += item_tokens

        if current_group:
            raw_groups.append(current_group)

        total_chunks = len(raw_groups)
        chunks: list[ConversationChunk] = []

        for idx, group in enumerate(raw_groups):
            carry_forward = (
                self._build_carry_forward(raw_groups[idx - 1]) if idx > 0 else None
            )
            start_seq = group[0].sequence_number
            end_seq = group[-1].sequence_number
            carry_tokens = (
                estimate_tokens(carry_forward, chars_per_token=self._config.chars_per_token)
                if carry_forward
                else 0
            )
            total_est = (
                title_tokens
                + carry_tokens
                + sum(self._message_tokens(msg) for msg in group)
            )
            chunk_hash = sha256_text(
                json.dumps(
                    {
                        "chunk_index": idx,
                        "title": conversation.title,
                        "start_sequence": start_seq,
                        "end_sequence": end_seq,
                        "messages": [
                            (msg.sequence_number, msg.role.value, msg.content_hash)
                            for msg in group
                        ],
                    },
                    sort_keys=True,
                )
            )
            chunks.append(
                ConversationChunk(
                    chunk_index=idx,
                    total_chunks=total_chunks,
                    conversation_title=conversation.title,
                    messages=group,
                    start_sequence=start_seq,
                    end_sequence=end_seq,
                    estimated_tokens=total_est,
                    carry_forward_context=carry_forward,
                    chunk_hash=chunk_hash,
                )
            )

        return chunks
