"""Versioned knowledge extraction prompts, canonical categories, and output schemas."""

from collections.abc import Sequence
from enum import StrEnum
from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field, field_validator

from pkm.domain.enums import KnowledgeType, LearningStatus
from pkm.domain.models import NormalizedMessage

SCHEMA_VERSION = "1.0"
EXTRACTION_PROMPT_VERSION = "extract_v1"


class PromptChunkLike(Protocol):
    """Structural contract for a conversation chunk formatted into an extraction prompt."""

    @property
    def conversation_title(self) -> str: ...

    @property
    def chunk_index(self) -> int: ...

    @property
    def total_chunks(self) -> int: ...

    @property
    def start_sequence(self) -> int: ...

    @property
    def end_sequence(self) -> int: ...

    @property
    def carry_forward_context(self) -> str | None: ...

    @property
    def messages(self) -> Sequence[NormalizedMessage]: ...


class KnowledgeCategory(StrEnum):
    """Official top-level knowledge categories defined in PROJECT_SPEC.md."""

    TECHNICAL_KNOWLEDGE = "Technical Knowledge"
    GENERAL_KNOWLEDGE = "General Knowledge"
    CAREER_PROFESSIONAL = "Career & Professional"
    FINANCE_INVESTMENT = "Finance & Investment"
    HEALTH_FITNESS = "Health & Fitness"
    PERSONAL_DEVELOPMENT = "Personal Development"
    PROJECTS_PROBLEM_SOLVING = "Projects & Problem Solving"
    LEARNING_RESOURCES = "Learning Resources"
    OTHER = "Other"


_CATEGORY_LOOKUP: dict[str, KnowledgeCategory] = {
    cat.value.lower(): cat for cat in KnowledgeCategory
}
_KNOWLEDGE_TYPE_LOOKUP: dict[str, KnowledgeType] = {
    kt.value.lower(): kt for kt in KnowledgeType
}
_LEARNING_STATUS_LOOKUP: dict[str, LearningStatus] = {
    ls.value.lower(): ls for ls in LearningStatus
}


def normalize_category(raw: str | KnowledgeCategory) -> KnowledgeCategory:
    """Map raw category text to a canonical KnowledgeCategory (defaulting to Other)."""
    if isinstance(raw, KnowledgeCategory):
        return raw
    cleaned = " ".join(str(raw).strip().split()).lower()
    return _CATEGORY_LOOKUP.get(cleaned, KnowledgeCategory.OTHER)


def _clean_str_list(values: list[str]) -> list[str]:
    seen: set[str] = set()
    cleaned: list[str] = []
    for item in values:
        text = " ".join(str(item).strip().split())
        if not text:
            continue
        key = text.lower()
        if key not in seen:
            seen.add(key)
            cleaned.append(text)
    return cleaned


class ConversationAssessment(BaseModel):
    """Top-level durability assessment returned alongside extracted knowledge items."""

    model_config = ConfigDict(frozen=True)

    contains_durable_knowledge: bool
    reason: str = Field(min_length=1)


class ExtractedKnowledgeCandidate(BaseModel):
    """Single self-contained knowledge note extracted from a conversation chunk."""

    model_config = ConfigDict(frozen=True)

    title: str = Field(min_length=1)
    category: KnowledgeCategory = KnowledgeCategory.OTHER
    subcategory: str | None = None
    summary: str = Field(min_length=1)
    detailed_explanation: str = Field(min_length=1)
    key_takeaways: list[str] = Field(default_factory=list)
    practical_applications: list[str] = Field(default_factory=list)
    knowledge_type: KnowledgeType = KnowledgeType.CONCEPT
    learning_status: LearningStatus = LearningStatus.EXPLORED
    confidence: float = Field(default=0.75, ge=0.0, le=1.0)
    related_topics: list[str] = Field(default_factory=list)
    source_message_ids: list[str] = Field(default_factory=list)
    evidence: list[str] = Field(default_factory=list)

    @field_validator("title", "summary", "detailed_explanation", mode="before")
    @classmethod
    def strip_required_text(cls, value: object) -> str:
        return str(value).strip()

    @field_validator("subcategory", mode="before")
    @classmethod
    def clean_optional_subcategory(cls, value: object) -> str | None:
        if value is None:
            return None
        cleaned = " ".join(str(value).strip().split())
        return cleaned or None

    @field_validator("category", mode="before")
    @classmethod
    def coerce_category(cls, value: object) -> KnowledgeCategory:
        if isinstance(value, KnowledgeCategory):
            return value
        return normalize_category(str(value))

    @field_validator("knowledge_type", mode="before")
    @classmethod
    def coerce_knowledge_type(cls, value: object) -> KnowledgeType:
        if isinstance(value, KnowledgeType):
            return value
        normalized = str(value).strip().lower().replace("-", "_").replace(" ", "_")
        return _KNOWLEDGE_TYPE_LOOKUP.get(normalized, KnowledgeType.CONCEPT)

    @field_validator("learning_status", mode="before")
    @classmethod
    def coerce_learning_status(cls, value: object) -> LearningStatus:
        if isinstance(value, LearningStatus):
            return value
        normalized = str(value).strip().lower().replace("-", "_").replace(" ", "_")
        return _LEARNING_STATUS_LOOKUP.get(normalized, LearningStatus.EXPLORED)

    @field_validator(
        "key_takeaways",
        "practical_applications",
        "related_topics",
        "source_message_ids",
        "evidence",
        mode="before",
    )
    @classmethod
    def normalize_string_lists(cls, value: object) -> list[str]:
        if value is None:
            return []
        if isinstance(value, str):
            return _clean_str_list([value])
        if isinstance(value, list):
            return _clean_str_list([str(item) for item in value])
        return []


class ExtractionResponse(BaseModel):
    """Versioned structured payload returned by the AI for one conversation chunk."""

    model_config = ConfigDict(frozen=True)

    schema_version: str = SCHEMA_VERSION
    conversation_assessment: ConversationAssessment
    knowledge_items: list[ExtractedKnowledgeCandidate] = Field(default_factory=list)


def build_extraction_system_prompt() -> str:
    """Return the versioned system prompt for structured knowledge extraction."""
    categories = ", ".join(cat.value for cat in KnowledgeCategory)
    types = ", ".join(kt.value for kt in KnowledgeType)
    statuses = ", ".join(ls.value for ls in LearningStatus)
    return (
        f"You are a precise Personal Knowledge Management (PKM) extraction engine "
        f"(prompt_version={EXTRACTION_PROMPT_VERSION}, schema_version={SCHEMA_VERSION}).\n"
        "Analyze the conversation chunk and extract ONLY durable, reusable, self-contained "
        "knowledge items worth remembering later across any domain (technical, career, finance, "
        "health, projects, general concepts, decisions, troubleshooting).\n\n"
        "Rules:\n"
        "1. Each knowledge item must be understandable standalone without reading the chat.\n"
        "2. Do not fabricate facts or secrets; preserve [REDACTED:...] placeholders as-is.\n"
        "3. If the chunk contains no durable learning, set contains_durable_knowledge=false "
        "and return an empty knowledge_items array.\n"
        f"4. Allowed category values: {categories}.\n"
        f"5. Allowed knowledge_type values: {types}.\n"
        f"6. Allowed learning_status values: {statuses}. Apply learning_status conservatively: "
        "default to 'explored' when the user merely asks; use 'understood', 'practiced', or "
        "'mastered' ONLY when explicit evidence in the user's messages demonstrates it.\n"
        "7. Cite exact short message alias IDs from the [m0|...], [m1|...] tags in "
        "source_message_ids and include brief supporting evidence quotes or summaries in "
        "evidence.\n"
        "8. Return valid JSON strictly conforming to the requested schema."
    )


def build_extraction_prompt_with_aliases(
    chunk: PromptChunkLike,
) -> tuple[str, dict[str, str]]:
    """Format a chunk using compact `[m0|role]` aliases and return `(prompt, alias_to_ref)`."""
    lines: list[str] = [
        f"Conversation Title: {chunk.conversation_title}",
        f"Chunk: {chunk.chunk_index + 1} of {chunk.total_chunks} "
        f"(messages #{chunk.start_sequence}..#{chunk.end_sequence})",
    ]
    if chunk.carry_forward_context:
        lines.append(f"Carry-Forward Context: {chunk.carry_forward_context}")

    alias_map: dict[str, str] = {}
    lines.append("\nMessages:")
    for idx, msg in enumerate(chunk.messages):
        alias = f"m{idx}"
        canonical_ref = msg.source_message_id or msg.message_id or f"seq:{msg.sequence_number}"
        alias_map[alias] = canonical_ref
        lines.append(f"[{alias}|{msg.role.value}]\n{msg.content}")

    return "\n\n".join(lines), alias_map


def build_extraction_user_prompt(chunk: PromptChunkLike) -> str:
    """Format a normalized, redacted conversation chunk into an extraction user prompt."""
    prompt, _ = build_extraction_prompt_with_aliases(chunk)
    return prompt
