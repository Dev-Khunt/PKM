# PKM Project Log & Timeline

Tracks completed phases, files changed, verification evidence, and next steps per [AGENT.md](../AGENT.md).

---

## 2026-12-10 — Phase 0: Foundation

- **Status:** Completed
- **Summary of Changes:**
  - Initialized Python 3.12+ project with `pyproject.toml`, `uv.lock`, `.gitignore`, `.env.example`, and `README.md`.
  - Implemented `pydantic-settings` configuration (`Settings`, `get_settings`) with IANA timezone validation and `SecretStr` masking.
  - Implemented UTC-formatted, secret-scrubbing logging (`configure_logging`, `mask_secrets`, `SecretMaskingFilter`).
  - Implemented minimal Typer CLI (`pkm version`, `pkm check-config`) and entry point (`pkm.main:main`).
  - Added unit tests for settings validation, secret masking, and CLI commands.
- **Files Created:**
  - `pyproject.toml`, `uv.lock`, `.gitignore`, `.env.example`, `README.md`, `docs/PROJECT_LOG.md`
  - `src/pkm/__init__.py`, `src/pkm/main.py`
  - `src/pkm/config/__init__.py`, `src/pkm/config/settings.py`, `src/pkm/config/logging.py`
  - `src/pkm/cli/__init__.py`, `src/pkm/cli/commands.py`
  - `tests/unit/test_settings.py`, `tests/unit/test_logging_and_cli.py`
- **Verification Evidence:**
  - `uv run pytest` → `8 passed in 0.41s`
  - `uv run ruff check .` → `All checks passed!`
  - `uv run mypy src` → `Success: no issues found in 7 source files`
  - `uv run pkm check-config` → `Config OK | env=development | tz=Asia/Kolkata | provider=groq | model=openai/gpt-oss-120b`
- **Next Planned Step:**
  - Propose and obtain approval for **Phase 1 — Database Foundation** (synchronous SQLAlchemy 2.x, SQLite WAL PRAGMAs, Alembic migrations, core v1 tables, repositories, and `sqlite3.Connection.backup()`).


---

## 2026-12-10 — Phase 1: Database Foundation

- **Status:** Completed
- **Summary of Changes:**
  - Added `sqlalchemy>=2.0,<3.0` and `alembic>=1.13,<2.0` to `pyproject.toml` and synced `uv.lock`.
  - Added domain enums (`Platform`, `CollectionStatus`, `ProcessingStatus`, `JobStatus`, `KnowledgeType`, `LearningStatus`, `SyncStatus`, `RunStatus`, etc.) and UTC/ID utilities.
  - Implemented synchronous SQLAlchemy engine & session factory with SQLite PRAGMAs (`journal_mode=WAL`, `busy_timeout=5000`, `foreign_keys=ON`) and automatic parent directory creation.
  - Defined ORM models for all 11 core v1 tables (`accounts`, `conversations`, `messages`, `processing_jobs`, `knowledge_items`, `knowledge_sources`, `checkpoints`, `ai_usage`, `sync_jobs`, `daily_runs`, `system_events`), including partial unique indexes for nullable source/message IDs.
  - Configured Alembic with `render_as_batch=True` and generated initial migration `941f36f4feea_initial_schema.py`.
  - Implemented repositories (`AccountRepository`, `ConversationRepository`, `KnowledgeRepository`, `JobRepository`, `CheckpointRepository`, `RunRepository`) and online backup via `sqlite3.Connection.backup()`.
  - Added `pkm db upgrade` and `pkm backup` CLI commands and database integration tests.
- **Files Created / Modified:**
  - `pyproject.toml`, `uv.lock`, `alembic.ini`, `alembic/env.py`, `alembic/script.py.mako`, `alembic/versions/941f36f4feea_initial_schema.py`
  - `src/pkm/domain/__init__.py`, `src/pkm/domain/enums.py`
  - `src/pkm/utils/__init__.py`, `src/pkm/utils/dates.py`, `src/pkm/utils/ids.py`
  - `src/pkm/database/__init__.py`, `src/pkm/database/base.py`, `src/pkm/database/session.py`, `src/pkm/database/backup.py`
  - `src/pkm/database/models/__init__.py`, `src/pkm/database/models/sources.py`, `src/pkm/database/models/knowledge.py`, `src/pkm/database/models/operations.py`
  - `src/pkm/database/repositories/__init__.py`, `src/pkm/database/repositories/accounts.py`, `src/pkm/database/repositories/conversations.py`, `src/pkm/database/repositories/knowledge.py`, `src/pkm/database/repositories/operations.py`
  - `src/pkm/cli/commands.py`, `tests/integration/test_database.py`
- **Verification Evidence:**
  - `uv run pytest` → `14 passed in 1.33s`
  - `uv run ruff check src tests` → `All checks passed!`
  - `uv run mypy src` → `Success: no issues found in 25 source files`
  - `uv run pkm db --help` → Exited 0 showing `upgrade` command
- **Next Planned Step:**
  - Propose and obtain approval for **Phase 2 — ChatGPT Collection** (parameterized `ChatGPTCollector` using Playwright Sync `channel="chrome"`, manual auth command, top-N sidebar reader, conversation parser, and graceful `auth_required`/`blocked` handling).

---

## 2026-12-10 — Phase 2: ChatGPT Collection

- **Status:** Completed
- **Summary of Changes:**
  - Added `playwright>=1.48,<2.0` to `pyproject.toml` and synced `uv.lock`.
  - Added `AccountConfig` and browser/diagnostic configuration (`chatgpt_base_url`, `chatgpt_headless`, `browser_timeout_ms`, `diagnostics_dir`) to `Settings` and `.env.example`.
  - Added typed collector exceptions (`AuthRequiredError`, `BlockedByChallengeError`, `ProfileLockedError`, `CollectionTimeoutError`, `DomExtractionError`) in `src/pkm/domain/exceptions.py`.
  - Defined the shared `Collector` interface and DTOs (`CollectedConversation`, `CollectedMessage`, `AccountCollectionResult`) in `src/pkm/collectors/base.py`.
  - Implemented `ChatGPTCollector` using Playwright Sync (`channel="chrome"`), `0700` persistent profiles, `SingletonLock` detection, auth/Turnstile challenge detection with diagnostic HTML/screenshot capture (no bypass attempts), top-N sidebar parsing, and code-fence-preserving conversation HTML parsing.
  - Implemented `CollectionService` (`src/pkm/collectors/service.py`) with per-account failure isolation, transactional SQLite persistence, hash-based deduplication, conditional `ProcessingJob` enqueueing, and safe checkpoint advancement.
  - Added `pkm auth <account_key>` and `pkm collect` CLI commands plus unit and integration tests using HTML fixtures and stub collectors.
- **Files Created / Modified:**
  - `pyproject.toml`, `uv.lock`, `.env.example`
  - `src/pkm/config/settings.py`, `src/pkm/domain/__init__.py`, `src/pkm/domain/exceptions.py`
  - `src/pkm/collectors/__init__.py`, `src/pkm/collectors/base.py`, `src/pkm/collectors/service.py`
  - `src/pkm/collectors/chatgpt/__init__.py`, `src/pkm/collectors/chatgpt/browser_session.py`, `src/pkm/collectors/chatgpt/conversation_list.py`, `src/pkm/collectors/chatgpt/conversation_parser.py`, `src/pkm/collectors/chatgpt/collector.py`
  - `src/pkm/cli/commands.py`
  - `tests/fixtures/chatgpt/sidebar.html`, `tests/fixtures/chatgpt/conversation.html`, `tests/unit/test_chatgpt_parser.py`, `tests/integration/test_chatgpt_collector.py`
- **Verification Evidence:**
  - `uv run pytest` → `21 passed in 1.67s`
  - `uv run ruff check src tests` → `All checks passed!`
  - `uv run mypy src` → `Success: no issues found in 34 source files`
  - `uv run pkm collect --help` → Exited 0 showing `--account`, `--top-n`, and `--headless` options
- **Next Planned Step:**
  - User manual authentication & live smoke test (`pkm auth account_a`, `pkm auth account_b`, `pkm collect --top-n 2`), then propose and obtain approval for **Phase 3 — Normalization, Redaction & Eligibility**.

---

## 2026-12-10 — Phase 2 (Calibration): Live ChatGPT 2026 DOM & Virtualized Turn Fixes

- **Status:** Completed
- **Summary of Changes:**
  - Fixed false-positive challenge blocking by removing passive `/cdn-cgi/challenge-platform/scripts/jsd/` telemetry from `_CHALLENGE_HTML_MARKERS` and adding `wait_for_app_or_gate()` for React hydration before checking auth/challenges.
  - Updated `conversation_parser.py` to support ChatGPT's 2026 DOM (`data-chatgpt-search-unit-key`, `data-chatgpt-search-message-ids`), strip non-content UI elements (`button`, `svg`, `sr-only`, `data-markdown-copy="exclude"`), and ignore inline SVG `<title>ChatGPT</title>` tags outside `<head>`.
  - Added top-to-bottom timeline scroll capture (`_capture_turn_snapshots`) and chronological turn-slot merging (`merge_conversation_snapshots`) so virtualized long conversations hydrate and preserve every `user` and `assistant` turn in order.
  - Added unit tests for passive telemetry non-blocking, 2026 DOM parsing, and out-of-order virtualized snapshot merging.
- **Files Modified:**
  - `src/pkm/collectors/chatgpt/browser_session.py`
  - `src/pkm/collectors/chatgpt/conversation_parser.py`
  - `src/pkm/collectors/chatgpt/collector.py`
  - `tests/unit/test_chatgpt_parser.py`
- **Verification Evidence:**
  - `uv run pytest` → `23 passed in 1.75s`
  - `uv run ruff check src tests` → `All checks passed!`
  - `uv run mypy src` → `Success: no issues found in 34 source files`
  - Live `uv run pkm collect --top-n 2`:
    - First calibrated pass captured all 4 chats (`account_a`: 2 chats, `account_b`: 2 chats, including all 10 turns `0..9` of `Remote Access Topics` in exact chronological order).
    - Repeat pass (`uv run pkm collect --top-n 2`) → `[account_a] status=collected fetched=2 changed=0 unchanged=2` and `[account_b] status=collected fetched=2 changed=0 unchanged=2`.
- **Next Planned Step:**
  - Propose and obtain approval for **Phase 3 — Normalization, Redaction & Eligibility**.

---

## 2026-12-21 — Phase 2 (Optimization): Bottom-Up Incremental Anchor Collection & Streaming Parser

- **Status:** Completed
- **Summary of Changes:**
  - Fixed pre-existing syntax/indentation errors in `src/pkm/database/session.py` (duplicate incomplete `resolve_sqlite_path` and missing closing `)`), `src/pkm/config/logging.py` (`formatTime` indent), and `src/pkm/collectors/chatgpt/conversation_list.py` (leading space on module docstring).
  - Extended collector contracts (`src/pkm/collectors/base.py`, `src/pkm/collectors/__init__.py`) with `build_raw_payload`, `StoredMessageAnchor`, `StoredConversationAnchor`, optional `is_incremental`/`matched_prefix_count` fields on `CollectedConversation`, and `known_conversations` parameter on `Collector.collect_recent`.
  - Added repository anchor and tail-persistence helpers (`ConversationAnchorRow`, `MessageAnchorRow`, `list_messages`, `touch_unchanged_conversation`, `replace_messages_from`, and SQL window-based `get_conversation_anchors`) in `src/pkm/database/repositories/conversations.py` while keeping `database/` decoupled from `collectors/`.
  - Implemented `ConversationSnapshotAccumulator` (streaming snapshot parsing with immediate HTML disposal and chronological run-merging for both `"down"` and `"up"` scroll directions), `find_anchor_match` (UUID+hash primary match, regenerated-reply fallback to `tail[-2]`, and 2-message consecutive verification for ID-less legacy DOMs), and `build_incremental_conversation` in `src/pkm/collectors/chatgpt/conversation_parser.py`.
  - Updated `ChatGPTCollector` (`src/pkm/collectors/chatgpt/collector.py`) to jump to bottom and scroll upward for known long chats, stopping immediately once a persisted anchor matches; falls back cleanly to full capture (reusing the full bottom-up scan if `y == 0` is reached, or top-down scan if `max_steps` is hit).
  - Wired anchor loading, unchanged shortcut (`touch_unchanged_conversation` preserving `raw_payload`), tail-only `replace_messages_from` merging (preserving unchanged prefix `Message.id`s), `incremental_count` stats, and `--full-refresh` CLI flag across `src/pkm/collectors/service.py` and `src/pkm/cli/commands.py`.
  - Added unit tests for bottom-up accumulation, anchor matching, incremental states, and `ChatGPTCollector._collect_conversation` (via fake `Page` stub) plus an end-to-end SQLite integration test covering unchanged shortcuts, appends, tail regeneration, and `--full-refresh`.
- **Files Touched:**
  - `src/pkm/database/session.py`, `src/pkm/config/logging.py`, `src/pkm/collectors/chatgpt/conversation_list.py`
  - `src/pkm/collectors/base.py`, `src/pkm/collectors/__init__.py`
  - `src/pkm/database/repositories/conversations.py`, `src/pkm/database/repositories/__init__.py`
  - `src/pkm/collectors/chatgpt/conversation_parser.py`, `src/pkm/collectors/chatgpt/collector.py`
  - `src/pkm/collectors/service.py`, `src/pkm/cli/commands.py`
  - `tests/unit/test_chatgpt_parser.py`, `tests/integration/test_chatgpt_collector.py`
  - `docs/PROJECT_LOG.md`
- **Verification Evidence:**
  - `uv run pytest` → `28 passed in 1.90s`
  - `uv run ruff check src tests` → `All checks passed!`
  - `uv run mypy src` → `Success: no issues found in 34 source files`
  - `uv run pkm collect --help` → Exited 0 showing `--full-refresh` option
  - `uv run pkm check-config` → `Config OK | env=development | tz=Asia/Kolkata | provider=groq | model=openai/gpt-oss-120b`
- **Next Planned Step:**
  - Propose and obtain approval for **Phase 3 — Normalization, Redaction & Eligibility**.

---

## 2026-12-21 — Phase 2 (Bug Fixes): Anchor Safety, `reached_top` Guard & Scroll Clamping

- **Status:** Completed
- **Summary of Changes:**
  - Fixed off-by-one truncation risk in `ChatGPTCollector._collect_incremental_bottom_up` (`src/pkm/collectors/chatgpt/collector.py`) by tracking `reached_top` explicitly instead of checking `y == 0` after the post-step decrement when `max_steps` is exhausted.
  - Fixed silent tail-deletion hazard in `find_anchor_match` (`src/pkm/collectors/chatgpt/conversation_parser.py`) by extracting `_match_anchor_at` and only allowing `tail[-2]` fallback when `tail[-1]` has positive evidence of in-place replacement (same `source_message_id` mounted with changed content/role); unhydrated `tail[-1]` now returns `None` cleanly.
  - Fixed browser `scrollTop` clamping overshoot in `ChatGPTCollector` (`_read_scroll_meta`, `_collect_incremental_bottom_up`, `_collect_full_top_down`): preserved real `clientHeight` (only defaulting non-positive values to `500`), initialized bottom-up `y` at `max(scrollHeight - clientHeight, 0)`, and capped top-down scroll positions at `max_scroll_top` so viewports are not duplicated.
  - Passed already-built `seen_messages` into `build_incremental_conversation(..., messages=...)` to avoid redundant `build_messages()` hashing/model allocation on anchor hit.
  - Updated `_FakeTimelinePage` in `tests/unit/test_chatgpt_parser.py` to clamp `scrollTop` like a real browser and added regression tests for unhydrated `tail[-1]`, `max_steps` fallback without truncation, and small `clientHeight` clamping.
- **Files Touched:**
  - `src/pkm/collectors/chatgpt/conversation_parser.py`
  - `src/pkm/collectors/chatgpt/collector.py`
  - `tests/unit/test_chatgpt_parser.py`
  - `docs/PROJECT_LOG.md`
- **Verification Evidence:**
  - `uv run pytest -v` → `30 passed in 2.05s`
  - `uv run ruff check src tests` → `All checks passed!`
  - `uv run mypy src` → `Success: no issues found in 34 source files`
  - Read-only smoke check against live `pkm.db` anchor and 1.5 MB diagnostic `page.html` → verified exact unchanged anchor match (`msgs=0`, matching `content_hash`).
- **Next Planned Step:**
  - Propose and obtain approval for **Phase 3 — Normalization, Redaction & Eligibility**.

---

## 2026-12-21 — Phase 3: Normalization, Redaction & Eligibility

- **Status:** Completed
- **Summary of Changes:**
  - Added immutable shared domain models (`NormalizedMessage`, `NormalizedConversation`) in `src/pkm/domain/models.py` to decouple `normalization/` and `processing/` from `collectors/` and `database/`.
  - Extracted canonical SHA-256 hashing (`sha256_text`, `compute_message_hash`, `compute_conversation_hash`, `compute_text_fingerprint`) into `src/pkm/normalization/hashing.py` and re-exported existing collector helpers from `src/pkm/collectors/base.py` with identical hash format.
  - Implemented single-pass markdown-safe normalization (`RawMessageInput`, `normalize_title`, `normalize_text`, `normalize_conversation`) in `src/pkm/normalization/content_normalizer.py` preserving fenced code blocks (` ``` ` / `~~~`), indentation, nested lists, and tables.
  - Implemented deterministic pre-AI secret redaction (`SecretRedactor`, `RedactionRule`, `RedactionResult`) in `src/pkm/normalization/redactor.py` covering private keys, DB URI passwords, OpenAI/Anthropic/Groq/GitHub/Google/Slack/AWS keys, JWTs, bearer tokens, generic secret assignments (skipping placeholders), and custom regex/literal rules.
  - Implemented deterministic eligibility filtering (`EligibilityFilter`, `EligibilityConfig`, `EligibilityDecision`) in `src/pkm/processing/eligibility.py` covering exclusion keywords, minimum turn/length thresholds, greetings/acknowledgements, and conservative one-off mechanical transform detection.
  - Implemented token-aware chronological chunking (`ConversationChunker`, `ChunkingConfig`, `ConversationChunk`, `estimate_tokens`) in `src/pkm/processing/chunking.py` with carry-forward context, deterministic `chunk_hash`, and balanced fenced code block splitting for oversized messages.
  - Added `NoDecode` Phase 3 configuration fields (`redaction_extra_patterns`, `eligibility_exclusion_keywords`, `eligibility_min_total_chars`, `eligibility_min_assistant_chars`, `chunk_max_tokens`) with regex compile validation to `src/pkm/config/settings.py` and `.env.example`.
- **Files Touched:**
  - `src/pkm/domain/models.py`, `src/pkm/domain/__init__.py`
  - `src/pkm/normalization/__init__.py`, `src/pkm/normalization/hashing.py`, `src/pkm/normalization/content_normalizer.py`, `src/pkm/normalization/redactor.py`
  - `src/pkm/processing/__init__.py`, `src/pkm/processing/eligibility.py`, `src/pkm/processing/chunking.py`
  - `src/pkm/collectors/base.py`, `src/pkm/config/settings.py`, `.env.example`
  - `tests/unit/test_normalization.py`, `tests/unit/test_redactor.py`, `tests/unit/test_eligibility.py`, `tests/unit/test_chunking.py`, `tests/unit/test_settings.py`
  - `docs/PROJECT_LOG.md`
- **Verification Evidence:**
  - `uv run pytest -v` → `67 passed in 1.98s`
  - `uv run ruff check src tests` → `All checks passed!`
  - `uv run mypy src` → `Success: no issues found in 42 source files`
  - `uv run pkm check-config` → `Config OK | env=development | tz=Asia/Kolkata | provider=groq | model=openai/gpt-oss-120b`
  - Read-only smoke test on live `pkm.db` (`Remote Access Topics`, 10 messages incl. 27k-char reply) → `DB hash parity OK | msgs=10 | redactions={} | eligible=True (pending) | chunks=9` (all chunks ≤ 2,918 estimated tokens with carry-forward context on chunks 2–9).
- **Next Planned Step:**
  - Propose and obtain approval for **Phase 4 — AI Abstraction & Groq Integration**.

---

## 2026-12-21 — Phase 0/1/3 Updates & Phase 4: AI Abstraction, Groq Primary & OpenRouter Free-Tier Fallback

- **Status:** Completed
- **Summary of Changes:**
  - **Earlier-phase updates & ADR:**
    - Added `docs/DECISIONS.md` (`ADR-001`) and synced `PROJECT_SPEC.md` Sections 11 & 21 for automatic OpenRouter free-tier fallback (`z-ai/glm-5.3:free`).
    - Updated `src/pkm/config/settings.py`, `.env.example`, and `src/pkm/cli/commands.py` with `"openrouter"` provider support, fallback budgets/cooldown settings, and a strict `:free`-only validator blocking paid OpenRouter models.
    - Added `AIUsageRepository` (`record`, per-provider `get_daily_tokens`, `list_recent`) to `src/pkm/database/repositories/operations.py` and exported it from `src/pkm/database/repositories/__init__.py`.
    - Added dedicated `openrouter_api_key` (`sk-or-v1-...` → `[REDACTED:OPENROUTER_KEY]`) redaction rule to `src/pkm/normalization/redactor.py`.
  - **Phase 4 AI layer (`src/pkm/ai/`):**
    - Added synchronous `httpx>=0.27,<1.0` to `pyproject.toml` and `uv.lock`.
    - Added typed AI exceptions (`AIProviderError`, `AIAuthError`, `AIRateLimitError`, `AIDailyBudgetExceededError`, `AITransientError`, `AIStructuredOutputError`) in `src/pkm/domain/exceptions.py`.
    - Implemented `AIProvider`, `AITokenUsage`, `AIResponseMeta` (`interfaces.py`) and JSON fence/wrapper/trailing-comma repair + Pydantic validation (`schemas.py`).
    - Implemented sliding-window TPM pacer + UTC daily budget guard (`rate_limiter.py`) and bounded exponential backoff with jitter + `Retry-After` support (`retry.py`).
    - Implemented shared synchronous `OpenAICompatibleProvider` (with persistent `httpx.Client` and cached `json_schema` → `json_object` fallback), `GroqProvider`, and free-only `OpenRouterProvider`.
    - Implemented `AIService` (`service.py`) and `create_ai_service` (`factory.py`) with seamless mid-run failover from Groq to OpenRouter (`z-ai/glm-5.3:free`), sticky failover on quota/auth exhaustion, bounded cooldown on 429/transient errors, and automatic `ai_usage` audit logging & daily budget seeding.
  - Added offline unit & mocked-HTTP integration tests (`test_ai_rate_limiter.py`, `test_ai_service.py`, `test_ai_providers.py`) plus updated `test_redactor.py` and `test_settings.py`.
- **Files Touched:**
  - `pyproject.toml`, `uv.lock`, `.env.example`, `PROJECT_SPEC.md`, `docs/DECISIONS.md`, `docs/PROJECT_LOG.md`
  - `src/pkm/config/settings.py`, `src/pkm/cli/commands.py`
  - `src/pkm/database/repositories/operations.py`, `src/pkm/database/repositories/__init__.py`
  - `src/pkm/normalization/redactor.py`
  - `src/pkm/domain/exceptions.py`, `src/pkm/domain/__init__.py`
  - `src/pkm/ai/__init__.py`, `src/pkm/ai/interfaces.py`, `src/pkm/ai/schemas.py`, `src/pkm/ai/rate_limiter.py`, `src/pkm/ai/retry.py`, `src/pkm/ai/service.py`, `src/pkm/ai/factory.py`
  - `src/pkm/ai/providers/__init__.py`, `src/pkm/ai/providers/openai_compatible.py`, `src/pkm/ai/providers/groq_provider.py`, `src/pkm/ai/providers/openrouter_provider.py`
  - `tests/unit/test_redactor.py`, `tests/unit/test_settings.py`, `tests/unit/test_ai_rate_limiter.py`, `tests/unit/test_ai_service.py`, `tests/integration/test_ai_providers.py`
- **Verification Evidence:**
  - `uv run pytest -v` → `80 passed in 2.36s` (100% offline mocked HTTP & mock provider tests)
  - `uv run ruff check src tests` → `All checks passed!`
  - `uv run mypy src` → `Success: no issues found in 53 source files`
  - `uv run pkm check-config` → `Config OK | env=development | tz=Asia/Kolkata | provider=groq | model=openai/gpt-oss-120b | fallback=openrouter/z-ai/glm-5.3:free`
- **Next Planned Step:**
  - Propose and obtain approval for **Phase 5 — Knowledge Extraction**.

---

## 2026-12-21 — Phase 5: Knowledge Extraction

- **Status:** Completed
- **Summary of Changes:**
  - Added versioned AI prompts and Pydantic v2 output schemas (`SCHEMA_VERSION="1.0"`, `EXTRACTION_PROMPT_VERSION="extract_v1"`, `RELEVANCE_PROMPT_VERSION="relevance_v1"`, `KnowledgeCategory`, `ConversationAssessment`, `ExtractedKnowledgeCandidate`, `ExtractionResponse`, `RelevanceAssessment`) in `src/pkm/ai/prompts/`.
  - Added repository lifecycle/lookup helpers (`JobRepository.get_by_id`, `list_pending_for_conversation`, `mark_running`, `mark_succeeded`, `mark_failed`, `mark_deferred`; `CheckpointRepository.delete`; `KnowledgeRepository.get_by_content_hash`; `ConversationRepository.update_processing_status`) with zero DB schema changes.
  - Implemented `KnowledgeExtractor` (`src/pkm/processing/extraction.py`) with per-chunk SQLite checkpointing (`scope="extraction_chunk"`) for mid-conversation resumption, `merge_chunk_candidates()` for within-conversation deduplication across chunks, and deterministic `compute_knowledge_content_hash()`.
  - Implemented `ProcessingPipeline` (`src/pkm/processing/pipeline.py`) orchestrating pending job pickup, normalization, deterministic eligibility filtering, pre-AI secret redaction (preserving raw DB untouched), AI extraction with Groq→OpenRouter free failover, atomic SQLite persistence (`knowledge_items` + resolved `knowledge_sources` + `sync_jobs` outbox + checkpoint cleanup), exact-duplicate idempotency, and `DEFERRED_BUDGET` handling.
  - Added `pkm process [--limit N] [--conversation-id ID]` CLI command in `src/pkm/cli/commands.py`.
  - Added offline unit & integration tests (`tests/unit/test_extraction.py`, `tests/integration/test_processing_pipeline.py`).
- **Files Touched:**
  - `src/pkm/utils/tokens.py`, `src/pkm/ai/service.py`, `src/pkm/processing/chunking.py` (extracted `estimate_tokens` into `utils/tokens.py` to keep `ai/` → `processing/` strictly acyclic)
  - `src/pkm/ai/prompts/__init__.py`, `src/pkm/ai/prompts/extraction.py`, `src/pkm/ai/prompts/relevance.py`
  - `src/pkm/processing/extraction.py`, `src/pkm/processing/pipeline.py`, `src/pkm/processing/__init__.py`
  - `src/pkm/database/repositories/accounts.py`, `src/pkm/database/repositories/operations.py`, `src/pkm/database/repositories/knowledge.py`, `src/pkm/database/repositories/conversations.py`
  - `src/pkm/cli/commands.py`
  - `tests/unit/test_extraction.py`, `tests/integration/test_processing_pipeline.py`
  - `docs/PROJECT_LOG.md`
- **Verification Evidence:**
  - `uv run pytest -v` → `86 passed in 3.06s` (100% offline mocked tests)
  - `uv run ruff check src tests` → `All checks passed!`
  - `uv run mypy src` → `Success: no issues found in 59 source files`
  - `uv run pkm process --help` → Exited `0` showing `--limit` and `--conversation-id` options
- **Next Planned Step:**
  - Propose and obtain approval for **Phase 6 — Deduplication & Merging**.

---

## 2026-12-22 — Phase 6: Deduplication & Merging

- **Status:** Completed
- **Summary of Changes:**
  - Added versioned semantic merge prompt and strict Pydantic output model (`MERGE_PROMPT_VERSION="merge_v1"`, `MergeAction`, `MergeDecisionResponse`, `build_merge_system_prompt`, `build_merge_user_prompt`) in `src/pkm/ai/prompts/merge.py`.
  - Implemented fast local candidate deduplication (`KnowledgeDeduplicator`, `DeduplicationConfig`) in `src/pkm/processing/deduplication.py` combining exact `content_hash` lookup, normalized title matching, and stopword-filtered title/summary/category/subcategory overlap scoring (spending 0 AI calls on unrelated topics).
  - Implemented non-destructive enrichment (`KnowledgeMergeService`, `ExistingKnowledgeSummary`, `CandidateMatch`, `MergedKnowledgeUpdate`, `compute_item_fields_hash`, `compute_knowledge_content_hash`) in `src/pkm/knowledge/merge_service.py` ensuring detailed explanations are never overwritten by shorter text, `learning_status` only advances monotonically, and takeaways/applications union cleanly.
  - Implemented `KnowledgeService` (`src/pkm/knowledge/service.py`) running read snapshot → dedup/AI merge outside DB write locks → single atomic SQLite commit for creates, safe enrichments, idempotent `knowledge_sources` links, and deduplicated `sync_jobs` outbox upserts.
  - Added `KnowledgeRepository.list_active_items()`, `update_item()`, and idempotent pending-job deduplication in `enqueue_sync_job()` (`src/pkm/database/repositories/knowledge.py`), wired `KnowledgeService` into `ProcessingPipeline` (`src/pkm/processing/pipeline.py`), and added `enriched=<count>` reporting to `pkm process` (`src/pkm/cli/commands.py`).
  - Added offline unit and integration tests (`tests/unit/test_deduplication.py`, `tests/integration/test_knowledge_service.py`).
- **Files Touched:**
  - `src/pkm/ai/prompts/merge.py`, `src/pkm/ai/prompts/__init__.py`
  - `src/pkm/database/repositories/knowledge.py`
  - `src/pkm/knowledge/__init__.py`, `src/pkm/knowledge/merge_service.py`, `src/pkm/knowledge/service.py`
  - `src/pkm/processing/deduplication.py`, `src/pkm/processing/extraction.py`, `src/pkm/processing/pipeline.py`, `src/pkm/processing/__init__.py`
  - `src/pkm/cli/commands.py`
  - `tests/unit/test_deduplication.py`, `tests/integration/test_knowledge_service.py`
  - `docs/PROJECT_LOG.md`
- **Verification Evidence:**
  - `uv run pytest -v` → `90 passed in 3.32s` (100% offline mocked tests)
  - `uv run ruff check src tests` → `All checks passed!`
  - `uv run mypy src` → `Success: no issues found in 64 source files`
  - `uv run pkm process --help` → Exited `0` cleanly
- **Next Planned Step:**
  - Propose and obtain approval for **Phase 7 — Google Sheets Integration**.

---

## 2026-12-22 — Security Hardening & Token/Latency Optimizations (Pre-Phase 7)

- **Status:** Completed
- **Summary of Changes:**
  - **Security & Privacy Hardening:**
    - Enforced owner-only filesystem permissions (`0700` dirs / `0600` DB, backup, and diagnostic files) in `src/pkm/database/session.py`, `src/pkm/database/backup.py`, and `src/pkm/collectors/chatgpt/browser_session.py`, and tightened existing local `data/database/`, `data/backups/`, and `logs/` permissions.
    - Upgraded `src/pkm/config/logging.py` (`mask_secrets` + `UtcFormatter.format`) to scrub full formatted records including `logger.exception(...)` tracebacks across all secret classes (private keys, DB URIs, OpenRouter/OpenAI/Anthropic/Groq/GitHub/Google/Slack/AWS/HuggingFace/Stripe keys, JWTs, Bearer & Basic Auth) and pinned `httpx`/`httpcore` loggers to `WARNING`.
    - Scrubbed persisted/echoed error strings via `mask_secrets()` in `src/pkm/processing/pipeline.py` and `src/pkm/cli/commands.py`.
    - Scrubbed diagnostic HTML in `save_diagnostics()` and added retention pruning (`max_retained=10`) in `src/pkm/collectors/chatgpt/browser_session.py`.
    - Added HuggingFace (`hf_...`), Stripe live (`sk_live_`/`rk_live_`), and `Authorization: Basic ...` rules to `src/pkm/normalization/redactor.py`.
  - **Token & Latency Optimizations:**
    - Added cached `get_compact_json_schema()` in `src/pkm/ai/schemas.py` and wired into `AIService.generate_structured()`, cutting `ExtractionResponse` schema size by `35.9%` (`~724 → ~465` tokens) and `MergeDecisionResponse` by `37.9%` (`~296 → ~184` tokens).
    - Replaced 36-char UUID prompt tags with compact `[m0|user]`/`[m1|assistant]` aliases (`build_extraction_prompt_with_aliases`) and transparent canonical ID resolution in `src/pkm/processing/extraction.py`.
    - Right-sized `max_output_tokens` (`1536` extraction, `512` merge) and trimmed merge prompt explanation previews to `700` chars (`src/pkm/ai/prompts/merge.py`, `src/pkm/knowledge/service.py`).
    - Added timeline-scoped `[data-app-action-timeline-scroll].innerHTML` snapshotting with `page.title()` in `ChatGPTCollector`, cached message `content_hash` in `ConversationSnapshotAccumulator._turn_slots`, and added auto-invalidating `(id, content_hash)` token caching in `KnowledgeDeduplicator`.
- **Files Touched:**
  - `src/pkm/config/logging.py`, `src/pkm/normalization/redactor.py`
  - `src/pkm/database/session.py`, `src/pkm/database/backup.py`
  - `src/pkm/collectors/chatgpt/browser_session.py`, `src/pkm/collectors/chatgpt/conversation_parser.py`, `src/pkm/collectors/chatgpt/collector.py`
  - `src/pkm/ai/schemas.py`, `src/pkm/ai/service.py`, `src/pkm/ai/prompts/extraction.py`, `src/pkm/ai/prompts/merge.py`, `src/pkm/ai/prompts/__init__.py`
  - `src/pkm/processing/extraction.py`, `src/pkm/processing/deduplication.py`, `src/pkm/processing/pipeline.py`
  - `src/pkm/knowledge/service.py`, `src/pkm/cli/commands.py`
  - `tests/unit/test_logging_and_cli.py`, `tests/unit/test_redactor.py`, `tests/unit/test_extraction.py`, `tests/unit/test_ai_service.py`
  - `docs/PROJECT_LOG.md`
- **Verification Evidence:**
  - `uv run pytest -v` → `95 passed in 3.41s`
  - `uv run ruff check src tests` → `All checks passed!`
  - `uv run mypy src` → `Success: no issues found in 64 source files`
  - `stat` confirmed `600` on `.env` & `data/database/pkm.db`, `700` on `data/database`, `data/backups`, `logs`, `logs/diagnostics`, `browser_profiles/account_*`.
- **Next Planned Step:**
  - Propose and obtain approval for **Phase 7 — Google Sheets Integration**.

---

## 2026-12-23 — Phase 7: Google Sheets Integration

- **Status:** Completed
- **Summary of Changes:**
  - Added `google-auth>=2.35,<3.0` (`google-auth==2.63.7`) to `pyproject.toml` and `uv.lock`, keeping the HTTP stack lean by implementing a synchronous `httpx`-backed `google.auth.transport.Request` adapter (no `requests` bloat).
  - Added typed `SheetsSyncError` and `SheetsAuthError` exceptions in `src/pkm/domain/exceptions.py` (exported via `src/pkm/domain/__init__.py`).
  - Hardened `src/pkm/config/logging.py` to mask Google OAuth2 bearer tokens (`ya29.*`), pin `google.auth` logging to `WARNING`, and preserve pytest `LogCaptureHandler` during `configure_logging()`; also fixed `alembic/env.py` (`disable_existing_loggers=False`) so running DB migrations never silently disables module loggers.
  - Extended repositories without N+1 queries:
    - `KnowledgeRepository` (`src/pkm/database/repositories/knowledge.py`): added `list_retryable_sync_jobs`, `get_sync_jobs_by_ids`, `mark_sync_job_succeeded`, `mark_sync_job_failed` (with `mask_secrets`), `get_items_by_ids`, `get_provenance_map`, `count_active_items`, and `count_sync_jobs_by_status`.
    - `JobRepository` & `AIUsageRepository` (`src/pkm/database/repositories/operations.py`): added `count_by_status` and `get_daily_tokens_by_provider`.
    - `AccountRepository` (`src/pkm/database/repositories/accounts.py`): added `list_collection_overviews` (`AccountCollectionOverview`).
  - Implemented `src/pkm/integrations/google_sheets/`:
    - `auth.py`: `ServiceAccountTokenProvider` with file existence/regular-file validation, POSIX `chmod 600` permission warning, cached OAuth2 token reuse, and `StaticTokenProvider` for tests.
    - `client.py`: Synchronous `GoogleSheetsClient` over persistent `httpx.Client` with spreadsheet ID validation, minimal partial-response `fields` metadata fetches, batched `ensure_sheets_exist` (with frozen row 1), `batch_get_values`, `batch_update_values` (`valueInputOption="RAW"`), `append_values` (`INSERT_ROWS`), `clear_values`, and bounded exponential backoff with jitter on `429`/`5xx`/network errors (never retrying `401`/`403`/`404`).
    - `mapper.py`: Exact 17-column `KNOWLEDGE_BASE_HEADERS`, `sanitize_sheet_cell` (neutralizing `=`, `+`, `-`, `@`, `\t`, `\r` and whitespace-padded formula injection, stripping NUL bytes, clamping cells safely below Sheets' 50,000-char limit), UTC → `APP_TIMEZONE` (`Asia/Kolkata`) formatting, Unicode bullet rendering (`• `), and `build_system_status_rows`.
    - `sync_service.py`: `GoogleSheetsSyncService` running short batched DB reads → pure network sync outside SQLite write locks (idle-run `A:A` skip optimization, duplicate-job collapsing per `entity_id`, header write before append, partial-outage isolation) → single atomic DB outcome commit → `System Status` tab refresh.
  - Added CLI command `pkm sync sheets [--limit N] [--retry-failed]` in `src/pkm/cli/commands.py` respecting `GOOGLE_SHEETS_ENABLED` and scrubbing errors.
  - Added 13 offline unit and integration tests (`tests/unit/test_sheets_mapper.py`, `tests/integration/test_sheets_sync.py`) simulating Google Sheets API v4 via `httpx.MockTransport` (zero live API calls).
- **Files Touched:**
  - `pyproject.toml`, `uv.lock`, `alembic/env.py`
  - `src/pkm/config/logging.py`, `src/pkm/domain/exceptions.py`, `src/pkm/domain/__init__.py`
  - `src/pkm/database/repositories/knowledge.py`, `src/pkm/database/repositories/operations.py`, `src/pkm/database/repositories/accounts.py`, `src/pkm/database/repositories/__init__.py`
  - `src/pkm/integrations/__init__.py`, `src/pkm/integrations/google_sheets/__init__.py`, `src/pkm/integrations/google_sheets/auth.py`, `src/pkm/integrations/google_sheets/client.py`, `src/pkm/integrations/google_sheets/mapper.py`, `src/pkm/integrations/google_sheets/sync_service.py`
  - `src/pkm/cli/commands.py`
  - `tests/unit/test_sheets_mapper.py`, `tests/integration/test_sheets_sync.py`
  - `docs/PROJECT_LOG.md`
- **Verification Evidence:**
  - `uv run pytest -v` → `108 passed in 4.24s` (100% offline mocked tests)
  - `uv run ruff check src tests` → `All checks passed!`
  - `uv run mypy src` → `Success: no issues found in 70 source files`
  - `uv run pkm sync sheets --help` → Exited `0` showing `--limit` and `--retry-failed`
- **Next Planned Step:**
  - Propose and obtain approval for **Phase 8 — Daily Orchestration & `systemd`**.

---

## 2026-12-23 — Phase 8: Daily Orchestration & `systemd`

- **Status:** Completed
- **Summary of Changes:**
  - Added `RunLockError` exception (`src/pkm/domain/exceptions.py`, exported via `src/pkm/domain/__init__.py`) and extended `JobRepository.requeue_by_statuses()`, `CheckpointRepository.list_by_scope()`, `RunRepository.get_by_id()`, and `RunRepository.finalize_run()` (with secret scrubbing) in `src/pkm/database/repositories/operations.py`.
  - Added optional `job_ids` targeting to `ProcessingPipeline.process_pending_jobs()` (`src/pkm/processing/pipeline.py`) so `pkm retry processing` executes only the exact re-queued jobs without affecting unrelated queued work.
  - Implemented `src/pkm/orchestration/`:
    - `lock.py`: POSIX non-blocking `fcntl.flock` `ProcessLock` with `0700`/`0600` owner-only permissions and safe no-unlink release semantics.
    - `checkpoints.py`: `OrchestrationCheckpoints` persisting `daily_run` and `sheets_sync` milestones in short SQLite transactions.
    - `status.py`: Local-only `load_system_status()` and `format_system_status_report()` rendering last daily run, per-account collection health, processing & Sheets queues, active knowledge items, and daily Groq/OpenRouter token usage vs budgets (zero network/AI calls).
    - `daily_run.py`: `DailyRunOrchestrator` coordinating `collect -> resume deferred & process -> sync sheets (with retry_failed=True)` under `ProcessLock`, computing `succeeded`/`partial`/`failed` status, finalizing `daily_runs`, and scrubbing all errors via `mask_secrets()`; plus `build_processing_pipeline()` and `retry_processing_jobs()`.
  - Added user-level `systemd` templates configured for **11:00 AM daily** (`OnCalendar=*-*-* 11:00:00`, `Persistent=true`, `UMask=0077`): `scripts/systemd/pkm-daily.service` and `scripts/systemd/pkm-daily.timer`.
  - Added CLI commands `pkm run daily`, `pkm retry processing`, and `pkm status` in `src/pkm/cli/commands.py`.
  - Added 7 offline unit and integration tests (`tests/unit/test_orchestration_lock.py`, `tests/integration/test_daily_orchestration.py`) covering flock concurrency, happy path, partial failure + secret scrubbing, deferred-job auto-resumption, targeted failed-job retry, CLI status, and `systemd` unit checks.
- **Files Touched:**
  - `src/pkm/domain/exceptions.py`, `src/pkm/domain/__init__.py`
  - `src/pkm/database/repositories/operations.py`, `src/pkm/processing/pipeline.py`
  - `src/pkm/orchestration/__init__.py`, `src/pkm/orchestration/lock.py`, `src/pkm/orchestration/checkpoints.py`, `src/pkm/orchestration/status.py`, `src/pkm/orchestration/daily_run.py`
  - `scripts/systemd/pkm-daily.service`, `scripts/systemd/pkm-daily.timer`
  - `src/pkm/cli/commands.py`
  - `tests/unit/test_orchestration_lock.py`, `tests/integration/test_daily_orchestration.py`
  - `docs/PROJECT_LOG.md`
- **Verification Evidence:**
  - `uv run pytest -v` → `115 passed in 4.91s` (100% offline mocked tests)
  - `uv run ruff check src tests` → `All checks passed!`
  - `uv run mypy src` → `Success: no issues found in 75 source files`
  - `uv run pkm run daily --help` & `uv run pkm retry processing --help` → Exited `0`
  - `uv run pkm status` → Exited `0` (read-only local SQLite health summary)
  - `systemd-analyze calendar "*-*-* 11:00:00"` → Verified (`Next elapse: Thu 2026-12-24 11:00:00 IST`)
- **Next Planned Step:**
  - Propose and obtain approval for **Phase 9 — Hardening** (final v1 phase).

---

## 2026-12-24 — Phase 9: Hardening & v1 Completion

- **Status:** Completed (All v1 Phases 0–9 Complete)
- **Summary of Changes:**
  - **Backup Verification, Retention & Disaster Recovery (`src/pkm/database/backup.py`, `src/pkm/cli/commands.py`):**
    - Upgraded `backup_sqlite_db()` with microsecond-unique ISO filenames, atomic temp-file staging, automatic read-only `PRAGMA integrity_check` verification (`verify_sqlite_backup()`), owner-only `0600`/`0700` permissions, and safe retention pruning (`prune_old_backups()` protecting the newly created backup).
    - Added `restore_sqlite_backup()` verifying backup integrity before replacing target DB, creating an optional pre-restore safety snapshot, clearing stale `-wal`/`-shm` sidecars, and re-verifying the restored database.
    - Updated `pkm backup` CLI with `--keep` (default `14`, `0` keeps all) and verification confirmation output.
  - **Redaction Rule Tuning (`src/pkm/normalization/redactor.py`):**
    - Added built-in `google_oauth_token` (`ya29.*`) masking before AI prompts.
    - Tuned `generic_secret_assignment` to cover `refresh_token`, `bot_token`, and `signing_secret` while stopping cleanly at `&`, `}`, `]`, `)` so URL query parameters and JSON structures keep trailing syntax intact.
  - **End-to-End Acceptance & Hardening Tests:**
    - Added `tests/acceptance/test_end_to_end_acceptance.py` exercising the complete v1 multi-account pipeline (`account_a` + `account_b`, embedded secret redaction, non-technical knowledge, casual chat skip, multi-chunk extraction, cross-account safe enrichment, Google Sheets 503 outage -> recovery, and 3rd-run full idempotency) with zero real API quota or live browsers.
    - Added `tests/integration/test_hardening.py` verifying backup/retention/disaster-recovery restore drills, Groq `429` -> free OpenRouter (`z-ai/glm-5.3:free`) failover with dual-budget clean deferral, and redaction false-positive audits.
  - **Operational Documentation (`README.md`):**
    - Wrote full setup, Google Sheets service account configuration, ChatGPT manual authentication, CLI command reference, 11:00 AM `systemd` user timer installation/rescheduling, and troubleshooting/recovery guide.
- **Files Touched:**
  - `src/pkm/database/backup.py`, `src/pkm/normalization/redactor.py`, `src/pkm/cli/commands.py`
  - `tests/acceptance/test_end_to_end_acceptance.py`, `tests/integration/test_hardening.py`
  - `README.md`, `docs/PROJECT_LOG.md`
- **Verification Evidence:**
  - `uv run pytest -v` → `119 passed in 5.73s` (unit + integration + end-to-end acceptance, 100% offline)
  - `uv run ruff check src tests` → `All checks passed!`
  - `uv run mypy src` → `Success: no issues found in 75 source files`
  - `uv run pkm backup --help` & `uv run pkm --help` → Exited `0` listing all v1 commands
- **Next Planned Step:**
  - v1 (Phases 0–9) is complete and ready for daily operational use; future v1.1 extensions (Gemini collector, ChatGPT export importer, Ollama provider, `knowledge_relations`, `knowledge_revisions`, weekly reports) can be planned whenever requested.

---

## 2026-12-24 — Sidebar Conversation ID Ignore Filter (Backfilling Top-N)

- **Status:** Completed
- **Summary of Changes:**
  - Added `CHATGPT_IGNORE_CONVERSATION_IDS` (`chatgpt_ignore_conversation_ids`) to `src/pkm/config/settings.py` (with `repr=False` so private IDs are never exposed in string representations or validation errors) and `.env.example`, accepting raw IDs, full `/c/<id>` URLs, CSV, or JSON arrays and normalizing/deduplicating case-insensitively.
  - Updated `parse_sidebar_html()` and `read_top_recent_conversations()` in `src/pkm/collectors/chatgpt/conversation_list.py` to skip ignored IDs **before** counting toward `top_n` (automatically backfilling the full `top_n` non-ignored chats) and logging only the skipped count (never exposing ignored IDs or titles).
  - Wired `ignore_conversation_ids` through `ChatGPTCollector` (`src/pkm/collectors/chatgpt/collector.py`), `pkm collect` (`src/pkm/cli/commands.py`), and `DailyRunOrchestrator` (`src/pkm/orchestration/daily_run.py`).
  - Updated `README.md` and added offline unit tests in `tests/unit/test_settings.py` and `tests/unit/test_chatgpt_parser.py`.
- **Files Touched:**
  - `src/pkm/config/settings.py`, `.env.example`
  - `src/pkm/collectors/chatgpt/conversation_list.py`, `src/pkm/collectors/chatgpt/collector.py`
  - `src/pkm/cli/commands.py`, `src/pkm/orchestration/daily_run.py`
  - `tests/unit/test_settings.py`, `tests/unit/test_chatgpt_parser.py`
  - `README.md`, `docs/PROJECT_LOG.md`
- **Verification Evidence:**
  - `uv run pytest -v` → `121 passed in 6.06s`
  - `uv run ruff check src tests` → `All checks passed!`
  - `uv run mypy src` → `Success: no issues found in 75 source files`
  - `uv run pkm check-config` → Exited `0` cleanly
- **Next Planned Step:**
  - User to add their two scheduled news conversation IDs to `.env`, run a test `pkm run daily`, and activate the 11:00 AM `systemd` user timer.

---

## 2026-12-24 — Groq Reasoning JSON Truncation & Processing Job Deduplication Fix

- **Status:** Completed
- **Summary of Changes:**
  - Increased `max_output_tokens` for reasoning models (`openai/gpt-oss-120b`): `merge_decision` from `512` → `1536` (`src/pkm/knowledge/service.py`) and `extract_knowledge` from `1536` → `2048` (`src/pkm/processing/extraction.py`) so reasoning + JSON output never truncates mid-object under Groq's server-side validator.
  - Hardened `OpenAICompatibleProvider.generate_structured()` (`src/pkm/ai/providers/openai_compatible.py`) to detect Groq HTTP 400 `json_validate_failed`, first attempting zero-cost local JSON repair on `error.failed_generation` and otherwise retrying once without server-side `response_format` using local JSON repair + Pydantic validation.
  - Made `JobRepository.create()` (`src/pkm/database/repositories/operations.py`) idempotently deduplicate pending `EXTRACT_KNOWLEDGE` jobs per `conversation_id`, and updated `ProcessingPipeline` (`src/pkm/processing/pipeline.py`) to never waste tokens re-running duplicate jobs for the same conversation within a run after a failure or deferral.
  - Added regression tests in `tests/integration/test_ai_providers.py` and `tests/integration/test_database.py`, and updated `tests/integration/test_chatgpt_collector.py` and `tests/integration/test_hardening.py`.
- **Files Touched:**
  - `src/pkm/knowledge/service.py`, `src/pkm/processing/extraction.py`
  - `src/pkm/ai/providers/openai_compatible.py`
  - `src/pkm/database/repositories/operations.py`, `src/pkm/processing/pipeline.py`
  - `tests/integration/test_ai_providers.py`, `tests/integration/test_database.py`, `tests/integration/test_chatgpt_collector.py`, `tests/integration/test_hardening.py`
  - `docs/PROJECT_LOG.md`
- **Verification Evidence:**
  - `uv run pytest -v` → `122 passed in 5.84s`
  - `uv run ruff check src tests` → `All checks passed!`
  - `uv run mypy src` → `Success: no issues found in 75 source files`
- **Next Planned Step:**
  - After the active 11:01 AM `systemd` daily run completes, run `uv run pkm retry processing` + `uv run pkm sync sheets` to clear the prior failed jobs with the fixed code.
