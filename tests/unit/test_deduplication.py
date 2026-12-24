"""Unit tests for local candidate deduplication, merge prompts, and safe enrichment."""

from pkm.ai.prompts import (
    ExtractedKnowledgeCandidate,
    KnowledgeCategory,
    MergeAction,
    MergeDecisionResponse,
    build_merge_system_prompt,
    build_merge_user_prompt,
)
from pkm.domain.enums import KnowledgeType, LearningStatus
from pkm.knowledge import (
    ExistingKnowledgeSummary,
    KnowledgeMergeService,
    compute_item_fields_hash,
    compute_knowledge_content_hash,
)
from pkm.processing import DeduplicationConfig, KnowledgeDeduplicator


def _make_existing(
    *,
    item_id: str,
    title: str,
    category: str = "Technical Knowledge",
    subcategory: str | None = "Databases",
    summary: str = "WAL allows concurrent readers and writers in SQLite.",
    detailed_explanation: str = (
        "SQLite Write-Ahead Logging appends changes to a separate WAL file instead of "
        "modifying the main database pages directly, letting readers proceed concurrently."
    ),
    key_takeaways: list[str] | None = None,
    practical_applications: list[str] | None = None,
    learning_status: LearningStatus = LearningStatus.EXPLORED,
    confidence: float = 0.85,
) -> ExistingKnowledgeSummary:
    content_hash = compute_item_fields_hash(
        title=title,
        category=category,
        subcategory=subcategory,
        knowledge_type=KnowledgeType.CONCEPT,
        summary=summary,
        detailed_explanation=detailed_explanation,
    )
    return ExistingKnowledgeSummary(
        id=item_id,
        title=title,
        category=category,
        subcategory=subcategory,
        knowledge_type=KnowledgeType.CONCEPT,
        summary=summary,
        detailed_explanation=detailed_explanation,
        key_takeaways=key_takeaways if key_takeaways is not None else ["Concurrent readers"],
        practical_applications=(
            practical_applications if practical_applications is not None else ["Local CLI apps"]
        ),
        learning_status=learning_status,
        confidence=confidence,
        content_hash=content_hash,
    )


def test_deduplicator_exact_hash_title_and_keyword_candidate_matching() -> None:
    """Deduplicator matches exact hashes, normalized titles, and keyword overlaps accurately."""
    dedup = KnowledgeDeduplicator(DeduplicationConfig(similarity_threshold=0.35, max_candidates=2))
    existing = [
        _make_existing(item_id="know_wal", title="SQLite WAL Mode"),
        _make_existing(
            item_id="know_docker",
            title="Docker Multi-Stage Builds",
            subcategory="Containers",
            summary="Use multiple FROM stages to keep final container images minimal.",
        ),
    ]

    # Exact content-hash match.
    exact_cand = ExtractedKnowledgeCandidate(
        title="SQLite WAL Mode",
        category=KnowledgeCategory.TECHNICAL_KNOWLEDGE,
        subcategory="Databases",
        summary=existing[0].summary,
        detailed_explanation=existing[0].detailed_explanation,
        knowledge_type=KnowledgeType.CONCEPT,
    )
    assert dedup.find_exact_hash_match(compute_knowledge_content_hash(exact_cand), existing) == (
        existing[0]
    )

    # Normalized title match with different explanation -> exact_title_match=True, score=1.0.
    same_title_cand = ExtractedKnowledgeCandidate(
        title="  sqlite wal mode!! ",
        category=KnowledgeCategory.TECHNICAL_KNOWLEDGE,
        subcategory="Databases",
        summary="Checkpointing flushes WAL frames back into the main SQLite file.",
        detailed_explanation="Use PRAGMA wal_checkpoint(TRUNCATE) to reclaim WAL file space.",
    )
    matches = dedup.find_candidates(same_title_cand, existing)
    assert len(matches) == 1
    assert matches[0].existing.id == "know_wal"
    assert matches[0].exact_title_match is True
    assert matches[0].score == 1.0

    # Related topic with overlapping title/summary keywords -> ranked match.
    related_cand = ExtractedKnowledgeCandidate(
        title="SQLite WAL Checkpointing",
        category=KnowledgeCategory.TECHNICAL_KNOWLEDGE,
        subcategory="Databases",
        summary="WAL checkpointing controls when SQLite writes WAL frames back.",
        detailed_explanation="Passive vs truncate checkpoints control WAL growth.",
    )
    related_matches = dedup.find_candidates(related_cand, existing)
    assert len(related_matches) == 1
    assert related_matches[0].existing.id == "know_wal"
    assert related_matches[0].exact_title_match is False

    # Completely unrelated topic in the same category -> 0 candidates (0 AI calls!).
    unrelated_cand = ExtractedKnowledgeCandidate(
        title="Kubernetes Pod Disruption Budgets",
        category=KnowledgeCategory.TECHNICAL_KNOWLEDGE,
        subcategory="Orchestration",
        summary="PDBs limit voluntary evictions during cluster node drains.",
        detailed_explanation="Set minAvailable or maxUnavailable on critical workloads.",
    )
    assert dedup.find_candidates(unrelated_cand, existing) == []


def test_merge_service_never_degrades_detailed_notes_or_downgrades_mastery() -> None:
    """Safe enrichment preserves detail, upgrades mastery monotonically, and unions lists."""
    existing = _make_existing(
        item_id="know_wal",
        title="SQLite WAL Mode",
        detailed_explanation=(
            "SQLite Write-Ahead Logging appends changes to a separate WAL file instead of "
            "modifying main database pages directly, allowing concurrent readers and one writer "
            "with durable crash recovery across checkpoints."
        ),
        key_takeaways=["Concurrent readers", "Crash-safe WAL file"],
        practical_applications=["Local CLI apps"],
        learning_status=LearningStatus.PRACTICED,
        confidence=0.82,
    )
    incoming = ExtractedKnowledgeCandidate(
        title="SQLite WAL Checkpoints",
        category=KnowledgeCategory.TECHNICAL_KNOWLEDGE,
        subcategory="Databases",
        summary="Short WAL tip.",
        detailed_explanation="Always back up WAL databases via sqlite3.Connection.backup().",
        key_takeaways=["crash-safe wal file", "Use Connection.backup() for backups"],
        practical_applications=["Scheduled nightly backups"],
        learning_status=LearningStatus.EXPLORED,
        confidence=0.91,
    )
    # Even if AI suggests a shorter explanation, KnowledgeMergeService must protect existing depth!
    shorter_ai_decision = MergeDecisionResponse.model_validate(
        {
            "action": "enrich-existing",
            "target_knowledge_id": "know_wal",
            "reason": "Adds backup guidance.",
            "merged_summary": "Tiny.",
            "merged_detailed_explanation": "Too short summary.",
            "additional_key_takeaways": ["Never cp live WAL files"],
            "additional_practical_applications": ["Disaster recovery drills"],
        }
    )
    assert shorter_ai_decision.action == MergeAction.ENRICH_EXISTING

    merged = KnowledgeMergeService().merge(
        existing,
        incoming,
        ai_decision=shorter_ai_decision,
        schema_version="1.0",
        prompt_version="extract_v1",
        model_used="openai/gpt-oss-120b",
    )

    assert merged.target_knowledge_id == "know_wal"
    assert merged.content_changed is True
    assert existing.detailed_explanation in merged.detailed_explanation
    assert "sqlite3.Connection.backup()" in merged.detailed_explanation
    assert merged.summary == existing.summary  # Rejected tiny AI summary.
    assert merged.learning_status == LearningStatus.PRACTICED  # Never downgraded to EXPLORED.
    assert merged.confidence == 0.91
    assert merged.key_takeaways == [
        "Concurrent readers",
        "Crash-safe WAL file",
        "Use Connection.backup() for backups",
        "Never cp live WAL files",
    ]
    assert merged.practical_applications == [
        "Local CLI apps",
        "Scheduled nightly backups",
        "Disaster recovery drills",
    ]


def test_merge_prompt_formatting() -> None:
    """Merge prompt builders include candidate fields and existing match IDs."""
    existing = _make_existing(item_id="know_123", title="SQLite WAL Mode")
    cand = ExtractedKnowledgeCandidate(
        title="SQLite WAL Checkpointing",
        category=KnowledgeCategory.TECHNICAL_KNOWLEDGE,
        summary="Explains WAL checkpoint modes.",
        detailed_explanation="Passive vs truncate checkpoints.",
    )
    matches = KnowledgeDeduplicator().find_candidates(cand, [existing])
    sys_prompt = build_merge_system_prompt()
    user_prompt = build_merge_user_prompt(cand, matches)

    assert "enrich_existing" in sys_prompt
    assert "know_123" in user_prompt
    assert "SQLite WAL Checkpointing" in user_prompt
