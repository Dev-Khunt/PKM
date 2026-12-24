"""Shared domain enumerations."""

from enum import StrEnum


class Platform(StrEnum):
    """Supported conversation source platforms."""

    CHATGPT = "chatgpt"
    GEMINI = "gemini"


class CollectionStatus(StrEnum):
    """Status of raw conversation collection."""

    COLLECTED = "collected"
    PARTIAL = "partial"
    FAILED = "failed"
    AUTH_REQUIRED = "auth_required"
    BLOCKED = "blocked"


class ProcessingStatus(StrEnum):
    """Lifecycle status of conversation processing."""

    PENDING = "pending"
    SKIPPED_LOW_VALUE = "skipped_low_value"
    SKIPPED_EXCLUDED = "skipped_excluded"
    PROCESSED = "processed"
    FAILED = "failed"
    DEFERRED_BUDGET = "deferred_budget"


class MessageRole(StrEnum):
    """Role of a message author within a conversation."""

    USER = "user"
    ASSISTANT = "assistant"
    SYSTEM = "system"
    TOOL = "tool"


class JobType(StrEnum):
    """Background/pipeline processing job categories."""

    EXTRACT_KNOWLEDGE = "extract_knowledge"
    REPROCESS_CONVERSATION = "reprocess_conversation"


class JobStatus(StrEnum):
    """Execution status of a processing job."""

    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    DEFERRED = "deferred"


class KnowledgeType(StrEnum):
    """Classification of extracted knowledge items."""

    CONCEPT = "concept"
    PROCEDURE = "procedure"
    PROBLEM_SOLUTION = "problem_solution"
    DECISION = "decision"
    COMPARISON = "comparison"
    REFERENCE = "reference"
    INSIGHT = "insight"
    LEARNING_RESOURCE = "learning_resource"
    PROJECT_NOTE = "project_note"


class LearningStatus(StrEnum):
    """Conservative assessment of user mastery."""

    EXPLORED = "explored"
    UNDERSTOOD = "understood"
    PRACTICED = "practiced"
    MASTERED = "mastered"


class SyncOperation(StrEnum):
    """Outbox sync action types."""

    UPSERT = "upsert"
    ARCHIVE = "archive"


class SyncStatus(StrEnum):
    """Outbox sync job status."""

    PENDING = "pending"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class RunStatus(StrEnum):
    """Overall daily pipeline run outcome."""

    RUNNING = "running"
    SUCCEEDED = "succeeded"
    PARTIAL = "partial"
    FAILED = "failed"

