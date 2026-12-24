"""Versioned AI merge-decision prompt and strict Pydantic output schema."""

from collections.abc import Sequence
from enum import StrEnum
from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field, field_validator

from pkm.ai.prompts.extraction import ExtractedKnowledgeCandidate

MERGE_PROMPT_VERSION = "merge_v1"


class MergeAction(StrEnum):
    """Decision returned by the AI when comparing a candidate against existing notes."""

    CREATE_NEW = "create_new"
    ENRICH_EXISTING = "enrich_existing"
    SKIP_DUPLICATE = "skip_duplicate"


_ACTION_LOOKUP: dict[str, MergeAction] = {action.value: action for action in MergeAction}


def _clean_list(values: object) -> list[str]:
    if values is None:
        return []
    if isinstance(values, str):
        cleaned = " ".join(values.strip().split())
        return [cleaned] if cleaned else []
    if isinstance(values, list):
        out: list[str] = []
        seen: set[str] = set()
        for item in values:
            text = " ".join(str(item).strip().split())
            if text and text.lower() not in seen:
                seen.add(text.lower())
                out.append(text)
        return out
    return []


class MergeDecisionResponse(BaseModel):
    """Structured merge decision deciding whether to create, enrich, or skip."""

    model_config = ConfigDict(frozen=True)

    action: MergeAction = MergeAction.CREATE_NEW
    target_knowledge_id: str | None = None
    reason: str = Field(min_length=1)
    merged_title: str | None = None
    merged_summary: str | None = None
    merged_detailed_explanation: str | None = None
    additional_key_takeaways: list[str] = Field(default_factory=list)
    additional_practical_applications: list[str] = Field(default_factory=list)

    @field_validator("action", mode="before")
    @classmethod
    def coerce_action(cls, value: object) -> MergeAction:
        if isinstance(value, MergeAction):
            return value
        normalized = str(value).strip().lower().replace("-", "_").replace(" ", "_")
        return _ACTION_LOOKUP.get(normalized, MergeAction.CREATE_NEW)

    @field_validator(
        "target_knowledge_id",
        "merged_title",
        "merged_summary",
        "merged_detailed_explanation",
        mode="before",
    )
    @classmethod
    def clean_optional_text(cls, value: object) -> str | None:
        if value is None:
            return None
        cleaned = str(value).strip()
        return cleaned or None

    @field_validator("reason", mode="before")
    @classmethod
    def clean_reason(cls, value: object) -> str:
        cleaned = " ".join(str(value).strip().split())
        return cleaned or "No reason provided."

    @field_validator(
        "additional_key_takeaways", "additional_practical_applications", mode="before"
    )
    @classmethod
    def clean_lists(cls, value: object) -> list[str]:
        return _clean_list(value)


class ExistingNoteLike(Protocol):
    """Structural contract for an existing knowledge note formatted into a merge prompt."""

    @property
    def id(self) -> str: ...

    @property
    def title(self) -> str: ...

    @property
    def category(self) -> str: ...

    @property
    def subcategory(self) -> str | None: ...

    @property
    def summary(self) -> str: ...

    @property
    def detailed_explanation(self) -> str: ...

    @property
    def key_takeaways(self) -> list[str]: ...


class MatchLike(Protocol):
    """Structural contract for a ranked candidate match passed to `build_merge_user_prompt`."""

    @property
    def existing(self) -> ExistingNoteLike: ...

    @property
    def score(self) -> float: ...


def build_merge_system_prompt() -> str:
    """Return the versioned system prompt for semantic deduplication and enrichment."""
    return (
        f"You are a Personal Knowledge Management (PKM) deduplication and merge engine "
        f"(prompt_version={MERGE_PROMPT_VERSION}).\n"
        "Compare one NEW extracted knowledge item against 1-3 SIMILAR existing notes.\n"
        "Choose exactly one action:\n"
        "- 'skip_duplicate': the existing note already covers the exact same topic and the "
        "new item adds no genuinely new facts, examples, or applications.\n"
        "- 'enrich_existing': both cover the same core topic, AND the new item adds genuinely "
        "new details, takeaways, or practical applications worth folding into the existing note.\n"
        "- 'create_new': the new item covers a distinct concept, procedure, or decision that "
        "deserves its own separate note.\n\n"
        "Rules:\n"
        "1. When choosing 'enrich_existing' or 'skip_duplicate', set target_knowledge_id to the "
        "exact ID of the matching existing note.\n"
        "2. When choosing 'enrich_existing', NEVER delete or shorten valuable detail from the "
        "existing note; produce merged_summary and merged_detailed_explanation that preserve all "
        "existing substance while integrating the new information cleanly.\n"
        "3. Return valid JSON strictly matching the schema."
    )


def build_merge_user_prompt(
    candidate: ExtractedKnowledgeCandidate, matches: Sequence[MatchLike]
) -> str:
    """Format an incoming candidate and top existing matches for an AI merge decision."""
    lines: list[str] = [
        "=== NEW CANDIDATE ===",
        f"Title: {candidate.title}",
        f"Category: {candidate.category.value} / {candidate.subcategory or 'None'}",
        f"Type: {candidate.knowledge_type.value}",
        f"Summary: {candidate.summary}",
        f"Detailed Explanation: {candidate.detailed_explanation[:700]}",
        f"Key Takeaways: {candidate.key_takeaways}",
        f"Practical Applications: {candidate.practical_applications}",
        "",
        "=== EXISTING SIMILAR NOTES ===",
    ]

    for idx, match in enumerate(matches, start=1):
        ex = match.existing
        lines.extend(
            [
                f"Candidate #{idx} (id={ex.id}, similarity={match.score:.2f}):",
                f"  Title: {ex.title}",
                f"  Category: {ex.category} / {ex.subcategory or 'None'}",
                f"  Summary: {ex.summary}",
                f"  Detailed Explanation: {ex.detailed_explanation[:700]}",
                f"  Key Takeaways: {ex.key_takeaways}",
            ]
        )

    return "\n".join(lines)
