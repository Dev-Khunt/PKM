"""Fast local exact-hash and keyword/category candidate matching for deduplication."""

import re
from collections.abc import Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass

from pydantic import BaseModel, ConfigDict, Field

from pkm.ai.prompts.extraction import ExtractedKnowledgeCandidate
from pkm.knowledge.merge_service import CandidateMatch, ExistingKnowledgeSummary
from pkm.normalization.hashing import compute_text_fingerprint

_TOKEN_RE = re.compile(r"[a-z0-9]{2,}")
_STOPWORDS: frozenset[str] = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "from",
        "that",
        "this",
        "into",
        "over",
        "under",
        "using",
        "used",
        "how",
        "what",
        "when",
        "where",
        "why",
        "are",
        "was",
        "were",
        "can",
        "will",
        "not",
        "your",
        "about",
        "between",
        "within",
        "more",
        "less",
        "than",
        "also",
        "such",
        "each",
        "other",
    }
)


def _tokenize(text: str) -> set[str]:
    return {tok for tok in _TOKEN_RE.findall(text.lower()) if tok not in _STOPWORDS}


def _jaccard(a: AbstractSet[str], b: AbstractSet[str]) -> float:
    if not a or not b:
        return 0.0
    union = a | b
    return len(a & b) / len(union)


class DeduplicationConfig(BaseModel):
    """Thresholds controlling local candidate retrieval prior to AI merge decisions."""

    model_config = ConfigDict(frozen=True)

    similarity_threshold: float = Field(default=0.35, ge=0.0, le=1.0)
    max_candidates: int = Field(default=3, ge=1, le=10)


@dataclass(frozen=True, slots=True)
class _IndexedNote:
    title_fp: str
    title_tokens: frozenset[str]
    body_tokens: frozenset[str]
    category_lower: str
    subcategory_lower: str


class KnowledgeDeduplicator:
    """Find exact duplicates and top local candidate matches without external embeddings."""

    def __init__(self, config: DeduplicationConfig | None = None) -> None:
        self._config = config or DeduplicationConfig()
        # Cache pre-tokenized existing notes keyed by (id, content_hash) so updates auto-invalidate.
        self._index_cache: dict[tuple[str, str], _IndexedNote] = {}

    def _get_indexed(self, existing: ExistingKnowledgeSummary) -> _IndexedNote:
        cache_key = (existing.id, existing.content_hash)
        cached = self._index_cache.get(cache_key)
        if cached is not None:
            return cached
        indexed = _IndexedNote(
            title_fp=compute_text_fingerprint(existing.title),
            title_tokens=frozenset(_tokenize(existing.title)),
            body_tokens=frozenset(
                _tokenize(f"{existing.title} {existing.summary} {existing.subcategory or ''}")
            ),
            category_lower=existing.category.lower(),
            subcategory_lower=(existing.subcategory or "").strip().lower(),
        )
        self._index_cache[cache_key] = indexed
        return indexed

    def find_exact_hash_match(
        self,
        candidate_hash: str,
        existing_items: Sequence[ExistingKnowledgeSummary],
    ) -> ExistingKnowledgeSummary | None:
        """Return an existing active item with an identical content hash, if any."""
        for item in existing_items:
            if item.content_hash == candidate_hash:
                return item
        return None

    def find_candidates(
        self,
        candidate: ExtractedKnowledgeCandidate,
        existing_items: Sequence[ExistingKnowledgeSummary],
    ) -> list[CandidateMatch]:
        """Score and return top similar existing notes above the configured threshold."""
        if not existing_items:
            return []

        cand_title_fp = compute_text_fingerprint(candidate.title)
        cand_title_tokens = _tokenize(candidate.title)
        cand_body_tokens = _tokenize(
            f"{candidate.title} {candidate.summary} "
            f"{' '.join(candidate.related_topics)} {candidate.subcategory or ''}"
        )
        cand_cat = candidate.category.value.lower()
        cand_sub = (candidate.subcategory or "").strip().lower()

        matches: list[CandidateMatch] = []
        for existing in existing_items:
            idx = self._get_indexed(existing)
            if idx.title_fp == cand_title_fp:
                matches.append(
                    CandidateMatch(existing=existing, score=1.0, exact_title_match=True)
                )
                continue

            title_sim = _jaccard(cand_title_tokens, idx.title_tokens)
            body_sim = _jaccard(cand_body_tokens, idx.body_tokens)

            # Require at least some lexical overlap so same-category unrelated topics never match.
            if title_sim == 0.0 and body_sim == 0.0:
                continue

            cat_bonus = 0.12 if idx.category_lower == cand_cat else 0.0
            sub_bonus = (
                0.08
                if (cand_sub and idx.subcategory_lower and cand_sub == idx.subcategory_lower)
                else 0.0
            )

            score = min(1.0, (0.55 * title_sim) + (0.25 * body_sim) + cat_bonus + sub_bonus)
            if score >= self._config.similarity_threshold:
                matches.append(
                    CandidateMatch(
                        existing=existing,
                        score=round(score, 4),
                        exact_title_match=False,
                    )
                )

        matches.sort(key=lambda m: (m.exact_title_match, m.score), reverse=True)
        return matches[: self._config.max_candidates]
