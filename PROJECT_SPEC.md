# Personal Knowledge Management System (PKM)

## Product Scope, Architecture & Engineering Specification

**Purpose:** Primary project brief for an IDE coding agent or developer. Defines product goals, constraints, architecture, data model, workflows, security, implementation phases, and acceptance criteria.

**Status:** Refined Architecture Baseline (v1.1)  
**Initial deployment:** Local Ubuntu/Linux computer  
**Primary user:** One person using two personal ChatGPT accounts  
**Initial AI provider:** GroqCloud  
**Initial model:** `openai/gpt-oss-120b` (verify current availability, structured-output support, and account access)  
**Primary database:** SQLite (WAL mode)  
**Online knowledge interface:** Google Sheets  
**Implementation language:** Python 3.12+ (Synchronous core)

---

# 1. Executive Summary

Build a local-first, automated Personal Knowledge Management system that collects useful learning and insights from two of the user's own ChatGPT accounts, processes conversations with an AI model, organizes extracted knowledge, and synchronizes it to Google Sheets.

The system must do more than summarize chats. It should gradually build a durable, searchable, connected knowledge base over time.

The application should:

1. Collect the top-N most recently active conversations (default 5 per account, configurable) from two separately authenticated ChatGPT browser profiles.
2. Preserve source conversation and message data locally.
3. Identify conversations that contain durable, useful knowledge.
4. Extract technical and non-technical learning, explanations, decisions, practical solutions, and useful insights.
5. Categorize and deduplicate extracted knowledge, enriching existing records when new information is discovered.
6. Track source references, `prompt_version`, `model_used`, and processing history.
7. Synchronize knowledge to Google Sheets in batches without creating duplicate rows.
8. Run automatically on a daily schedule via `systemd` user timers (`Persistent=true`) so missed runs catch up after wake/boot.
9. Recover safely from interrupted runs, rate limits, expired sessions, and temporary integration failures.
10. Keep the AI provider replaceable so Groq can later be replaced by local Ollama or another provider without rewriting business logic.

The system is intended for personal use on one computer. Do not introduce distributed infrastructure, microservices, Kubernetes, async DB complexity, or a web frontend in the initial version.

---

# 2. Product Goals

## 2.1 Primary goals

- **Automatic capture:** Collect the top-N recent conversations from both configured ChatGPT accounts daily without manual intervention, while respecting authenticated user sessions and bot/CAPTCHA boundaries.
- **Broad learning coverage:** Capture useful learning from all relevant subjects, not only programming or technical topics.
- **Long-term retention:** Store knowledge in a structured SQLite database independent of Google Sheets.
- **Useful synthesis:** Turn conversational information into self-contained notes that remain understandable without reopening the original chat.
- **Traceability:** Every knowledge item must link back to its source conversation(s) and record `prompt_version` / `model_used`.
- **Incremental processing:** Compute deterministic content hashes and skip AI processing for unchanged conversations.
- **Provider independence:** Make AI provider/model changes configuration-driven.
- **Low cost:** Target ₹0 API expenditure initially by staying within provider free-tier limits via proactive rate pacing and daily token budgets.
- **Reliability:** Never lose collected data merely because AI processing or Google Sheets synchronization fails.

## 2.2 Secondary / v1.1+ goals

- Collecting top-N (default `5`) recent conversations from Google Gemini (`gemini.google.com`) via a `GeminiCollector` behind the shared `Collector` interface.
- Importing official ChatGPT data exports (`conversations.json`) as a historical backfill or recovery path.
- Knowledge relationships (`knowledge_relations`) and revision history (`knowledge_revisions`).
- Attachment metadata/text extraction (`attachments`).
- Semantic search and local embeddings (`nomic-embed-text` via Ollama).
- Weekly learning reports and spaced-repetition revision recommendations.
- Local LLM inference through Ollama.
- A local dashboard or web interface.

## 2.3 Non-goals for the initial release

- Scraping the entire ChatGPT sidebar history via infinite scroll.
- Bypassing CAPTCHAs, Cloudflare Turnstile, or anti-bot gates.
- A general-purpose chatbot or public multi-user SaaS.
- Depending on undocumented ChatGPT internal APIs as the primary integration.
- Treating Google Sheets as the authoritative database or syncing 10 separate category tabs from Python.

---

# 3. User Context and Operating Environment

The system runs on the user's personal Linux/Ubuntu computer.

- Two ChatGPT accounts are accessible through separate browser profiles on the same computer.
- The initial AI inference provider is GroqCloud, so the local computer does not need to run large models locally.
- The computer does not need to be awake at 2:00 AM: using a `systemd` user timer with `Persistent=true` ensures any missed run executes automatically after the next boot or wake.

---

# 4. Core Product Principles

1. **Local database is the source of truth.** Google Sheets is a synchronized user-facing view, not the authoritative store.
2. **Collection and processing are separate.** Raw data must be persisted before AI processing begins.
3. **Idempotency everywhere.** Re-running a job must not create duplicate conversations, messages, knowledge items, or spreadsheet rows.
4. **Incremental by default.** Check only the top-N recent sidebar chats daily and skip AI calls when `content_hash` is unchanged.
5. **Traceable knowledge.** Every extracted note retains source provenance, `schema_version`, `prompt_version`, and `model_used`.
6. **Conservative learning assessment.** Asking a question does not prove that the user understood or mastered the topic.
7. **No fabricated content.** The AI must not add information unsupported by the source conversation.
8. **Provider abstraction.** Business logic must not depend on Groq-specific SDK response objects.
9. **Resilient synchronization.** A Google Sheets outage must not block local knowledge persistence.
10. **Privacy-aware processing.** Redact secrets/credentials deterministically before sending text to external AI services, and support configurable exclusions.
11. **Synchronous simplicity.** Keep the CLI, database, HTTP client, and Playwright collector synchronous to avoid unnecessary async/SQLite locking complexity.

---

# 5. High-Level Architecture

```text
                         LOCAL LINUX COMPUTER
┌─────────────────────────────────────────────────────────────────────┐
│                  DAILY SCHEDULER (systemd --user)                   │
│             Timer (Persistent=true) + flock concurrency lock        │
└──────────────────────────────┬──────────────────────────────────────┘
                               │
                               ▼
┌─────────────────────────────────────────────────────────────────────┐
│                     APPLICATION ORCHESTRATOR                        │
│       Run tracking • checkpoints • job coordination • recovery      │
└──────────────────────────────┬──────────────────────────────────────┘
                               │
                               ▼
┌─────────────────────────────────────────────────────────────────────┐
│                         COLLECTION LAYER                            │
│    Shared Collector interface (Playwright Sync, real Chrome)        │
│    ChatGPTCollector (v1, Top-N) • GeminiCollector (v1.1+, Top-5)    │
└──────────────────────────────┬──────────────────────────────────────┘
                               │
                               ▼
┌─────────────────────────────────────────────────────────────────────┐
│                      NORMALIZATION & REDACTION                      │
│     Normalize • hash • regex secret redaction • preserve raw data   │
└──────────────────────────────┬──────────────────────────────────────┘
                               │
                               ▼
┌─────────────────────────────────────────────────────────────────────┐
│                     SQLITE DATABASE (WAL Mode)                      │
│       Accounts • conversations • messages • jobs • checkpoints      │
└──────────────────────────────┬──────────────────────────────────────┘
                               │
                               ▼
┌─────────────────────────────────────────────────────────────────────┐
│                       PROCESSING PIPELINE                           │
│  Eligibility filter → chunking → AI extraction → JSON repair/Pydantic│
│  → categorization → deduplication → knowledge upsert                │
└──────────────────────────────┬──────────────────────────────────────┘
                               │
                               ▼
┌─────────────────────────────────────────────────────────────────────┐
│                           AI SERVICE                                │
│         Provider interface • token-bucket pacer • budgets           │
│                                                                     │
│                 ┌─────────────────────────┐                         │
│                 │       AIProvider        │                         │
│                 └────────────┬────────────┘                         │
│                              │                                      │
│                 ┌────────────┴────────────┐                         │
│                 ▼                         ▼                         │
│          GroqCloud provider        Ollama provider (v1.1+)          │
│          openai/gpt-oss-120b       Future local model               │
└──────────────────────────────┬──────────────────────────────────────┘
                               │
                               ▼
┌─────────────────────────────────────────────────────────────────────┐
│                    GOOGLE SHEETS INTEGRATION                         │
│      Transactional outbox • ID-based upsert • batchUpdate API       │
└──────────────────────────────┬──────────────────────────────────────┘
                               │
                               ▼
┌─────────────────────────────────────────────────────────────────────┐
│                   GOOGLE SHEETS KNOWLEDGE BASE                      │
│    Master "Knowledge Base" tab (FILTER() views) • "System Status"   │
└─────────────────────────────────────────────────────────────────────┘
```

---

# 6. Technology Stack

| Area | Technology | Reason |
| :--- | :--- | :--- |
| Language | Python 3.12+ | User preference; strong automation and AI ecosystem |
| Browser automation | Playwright Sync API (`channel="chrome"`) | Persistent authenticated browser contexts without async overhead |
| AI provider | GroqCloud | Initial hosted inference provider |
| Initial AI model | `openai/gpt-oss-120b` | Initial model selection; verify current availability and limits |
| Future AI provider | Ollama | Local model support in v1.1+ |
| Data validation | Pydantic v2 | Typed validation for settings and AI/domain data |
| Database | SQLite (WAL mode) | Local, persistent, zero-server |
| ORM | SQLAlchemy 2.x (sync) | Clean database models and repository access |
| Migrations | Alembic | Versioned schema migrations |
| Google Sheets | Google Sheets API Python client | Batched spreadsheet synchronization |
| Scheduling | `systemd` user timer (`Persistent=true`) + `flock` | Catches up missed runs after sleep/power-off |
| Logging | Python `logging` | Structured operational logs |
| Testing | Pytest | Unit and integration tests |
| HTTP | `httpx` (sync) or provider SDK | Provider API calls |
| Configuration | `pydantic-settings` | Environment-driven settings |
| CLI | Typer | Clean manual and scheduled commands |

Pin compatible dependency versions in `pyproject.toml` and use a lock file (`uv.lock` or `poetry.lock` / `pip-tools`).

---

# 7. Repository and Module Structure (Lean v1)

Keep the structure modular without creating empty placeholders for deferred v1.1 features.

```text
personal-knowledge-system/
│
├── src/
│   └── pkm/
│       ├── __init__.py
│       ├── main.py
│       ├── config/
│       │   ├── settings.py
│       │   └── logging.py
│       ├── domain/
│       │   ├── enums.py
│       │   ├── models.py
│       │   └── exceptions.py
│       ├── collectors/
│       │   ├── base.py
│       │   ├── chatgpt/
│       │   │   ├── collector.py          # Single parameterized collector for all accounts
│       │   │   ├── browser_session.py
│       │   │   ├── conversation_list.py  # Top-N sidebar reader
│       │   │   └── conversation_parser.py
│       │   └── gemini/                   # (v1.1+) Top-5 recent Gemini collector
│       │       └── collector.py
│       ├── normalization/
│       │   ├── content_normalizer.py
│       │   ├── redactor.py               # Regex secret/PII sanitization before AI
│       │   └── hashing.py
│       ├── ai/
│       │   ├── interfaces.py
│       │   ├── factory.py
│       │   ├── service.py
│       │   ├── schemas.py
│       │   ├── rate_limiter.py           # Proactive token-bucket / TPM pacer + daily budget
│       │   ├── retry.py
│       │   ├── providers/
│       │   │   └── groq_provider.py
│       │   └── prompts/
│       │       ├── relevance.py
│       │       ├── extraction.py
│       │       └── merge.py
│       ├── processing/
│       │   ├── pipeline.py
│       │   ├── eligibility.py
│       │   ├── chunking.py
│       │   ├── extraction.py
│       │   └── deduplication.py
│       ├── knowledge/
│       │   ├── service.py
│       │   └── merge_service.py
│       ├── database/
│       │   ├── base.py
│       │   ├── session.py                # SQLite PRAGMAs (WAL, busy_timeout, FK)
│       │   ├── backup.py                 # sqlite3.Connection.backup()
│       │   ├── models/
│       │   └── repositories/
│       ├── integrations/
│       │   └── google_sheets/
│       │       ├── auth.py
│       │       ├── client.py
│       │       ├── mapper.py
│       │       └── sync_service.py       # Batched upsert via batchUpdate
│       ├── orchestration/
│       │   ├── daily_run.py
│       │   ├── lock.py                   # flock / process lock
│       │   └── checkpoints.py
│       ├── cli/
│       │   └── commands.py
│       └── utils/
│           ├── dates.py
│           └── ids.py
├── tests/
│   ├── unit/
│   ├── integration/
│   └── fixtures/
├── data/
│   ├── database/
│   ├── backups/
│   └── exports/
├── browser_profiles/
│   ├── account_a/
│   └── account_b/
├── logs/
├── scripts/
│   └── systemd/                          # pkm-daily.service & pkm-daily.timer
├── alembic/
├── .env.example
├── .gitignore
├── alembic.ini
├── pyproject.toml
├── README.md
└── PROJECT_SPEC.md
```

---

# 8. Collection Layer: Two ChatGPT Accounts (Top-N Strategy)

## 8.1 Config-driven account model

Do not create separate modules per account. Configure accounts via `AccountConfig` in settings:

- `account_a` → `browser_profiles/account_a`
- `account_b` → `browser_profiles/account_b`

Do not share cookies or browser storage between profiles. Never store passwords in `.env`, source code, or the database; authenticate manually in each persistent profile during initial setup.

## 8.2 Top-N daily collection workflow

Because ChatGPT sorts the sidebar by most recently active, **do not scroll/paginate the entire history**. For each enabled account:

1. Launch Playwright Sync API using the real Chrome binary (`channel="chrome"`) with the account's persistent `user_data_dir`.
2. Navigate to the ChatGPT interface.
3. Verify authentication. If a login screen, expired session, or Cloudflare/CAPTCHA challenge is detected, **stop immediately** for that account, record `auth_required` / `blocked` status with diagnostics, and **never attempt to bypass the challenge**.
4. Read only the **top `MAX_RECENT_CHATS_PER_RUN`** (default `5`, configurable) conversations from the sidebar.
5. Open each of those top-N conversations and extract metadata and visible messages.
6. Normalize content and compute deterministic `content_hash`.
7. If `(account_id, source_conversation_id)` already exists in SQLite with an identical `content_hash`, update `last_collected_at` and **skip creating a processing job** (already up to date).
8. If new or changed, persist the raw/normalized records locally and enqueue/mark for processing.
9. Update the account checkpoint only after durable SQLite persistence.

A failure for Account A must never prevent attempting Account B.

## 8.3 Resilience & optional future backfill

- Use conservative timeouts, bounded retries, and HTML/screenshot diagnostics on selector failures.
- If the user misses several days and needs to catch up, bumping `MAX_RECENT_CHATS_PER_RUN` (e.g., to `15`) handles recent days cleanly.
- Support for importing official ChatGPT data exports (`conversations.json`) can be added in v1.1+ as a clean adapter behind the same collector interface for historical backfills.

## 8.4 Data to capture

- **Conversation fields:** `account_id`, `source_conversation_id` (if available from URL/DOM), `title`, `source_url`, `source_created_at`, `source_updated_at`, `first_collected_at`, `last_collected_at`, `content_hash`, `collection_status`, `processing_status`, `raw_payload`.
- **Message fields:** `conversation_id`, `source_message_id` (nullable), `role` (`user`, `assistant`, `tool`/`system`), `content`, `sequence_number`, `source_timestamp` (nullable), `content_hash`, `created_at`.

## 8.5 Multi-platform extension: Gemini (`v1.1`, Top-5)

The `collectors/base.py` interface and `accounts.platform` column are designed so Google Gemini (`gemini.google.com`) plugs in without changing normalization, AI extraction, deduplication, or Google Sheets sync:

- **Account & Profile:** Add an `AccountConfig` entry with `platform="gemini"` and a dedicated persistent Chrome profile (`browser_profiles/gemini`), authenticated manually via `pkm auth gemini`.
- **Top-5 Strategy:** Read only the **5 most recent conversations** from the Gemini sidebar (`MAX_RECENT_CHATS_PER_RUN=5`), open each, and extract user prompts and model responses.
- **Auth & DOM caveats:** Google accounts enforce stricter session/2FA checks than ChatGPT; if a Google re-auth or security prompt appears, fail safely as `auth_required` without attempting automated bypasses. Gemini's Angular/Web Component DOM is subject to selector churn, so keeping the scope to the top 5 sidebar items avoids pagination/scroll fragility.
- **Unified downstream flow:** Extracted chats normalize into the same `conversations` and `messages` tables (`account_id` links back to `platform="gemini"`), and flow through the exact same Groq extraction and Google Sheets sync pipeline.

---

# 9. Normalization, Redaction, and Raw Storage

Before any data is sent to an AI provider:

1. **Preserve raw data:** Store original normalized conversation and message records in SQLite first.
2. **Preserve formatting:** Normalize line endings and outer whitespace without damaging code blocks or markdown tables.
3. **UTC everywhere:** Store timestamps in UTC; convert to `APP_TIMEZONE` (`Asia/Kolkata`) only for display/reports.
4. **Deterministic hashing:** Compute SHA-256 hashes over normalized message sequences to detect changes reliably.
5. **Pre-AI Secret Redaction (`redactor.py`):** Deterministically mask high-risk patterns before sending text to GroqCloud:
   - API keys/tokens (e.g., `sk-...`, `gsk_...`, `ghp_...`, `AIza...`, `xoxb-...`, `Bearer ...`)
   - Private key blocks (`-----BEGIN ... PRIVATE KEY-----`)
   - Database connection strings with embedded passwords
   - Configurable exclusion keywords/patterns (e.g., sensitive personal/financial identifiers)

Raw local storage remains intact so prompt upgrades or failed runs can be reprocessed without re-scraping.

---

# 10. Relevance and Eligibility Filtering

Capture useful learning from all subjects (technical, career, finance, health, general concepts, decisions, troubleshooting).

Low-value heuristics (greetings, simple acknowledgements, one-off pure formatting/translation with no durable insight) should be filtered using:
1. Inexpensive deterministic rules first (minimum length, minimum meaningful turns, exclusion keywords) to avoid wasting AI calls.
2. AI relevance classification only for ambiguous cases (or combined into the extraction prompt).
3. Persist the eligibility decision and reason; never delete source conversations judged irrelevant.

---

# 11. AI Provider Architecture

## 11.1 Non-negotiable abstraction

Business logic must call an internal `AIService` / `AIProvider` interface, never Groq SDK objects directly.

```python
from abc import ABC, abstractmethod
from typing import Any

class AIProvider(ABC):
    @abstractmethod
    def generate_structured(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        response_schema: dict[str, Any],
        model: str,
        temperature: float | None = None,
        max_output_tokens: int | None = None,
    ) -> dict[str, Any]:
        """Return a parsed structured response or raise a typed provider error."""
        raise NotImplementedError

    @abstractmethod
    def generate_text(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        model: str,
        temperature: float | None = None,
        max_output_tokens: int | None = None,
    ) -> str:
        raise NotImplementedError
```

## 11.2 Initial provider, fallback & structured output handling

- Implement `GroqProvider` (`groq` / `openai/gpt-oss-120b`) as the primary provider and `OpenRouterProvider` (`openrouter` / `z-ai/glm-5.3:free`, strictly free-tier `:free` models only) as the automatic fallback behind a shared synchronous `OpenAICompatibleProvider` HTTP client (see `docs/DECISIONS.md`, `ADR-001`).
- On primary failure (quota/daily budget exhaustion, persistent `429`, timeout/5xx, auth failure, or invalid structured output), `AIService` smoothly fails over to the configured fallback provider and continues remaining chunks/requests without restarting work.
- Verify whether the active model supports strict `json_schema` mode vs. `json_object` mode, caching automatic fallback to `json_object` per model.
- Include a lightweight JSON cleanup/repair step (stripping markdown code fences or stray wrapper text) before Pydantic validation.
- Keep `OllamaProvider` planned for v1.1+ using the exact same `AIProvider` interface.

## 11.3 Proactive rate pacing & token budgets

Do not rely solely on reactive 429 retries:
- Implement a **proactive token-bucket / sliding-window pacer** (`rate_limiter.py`) that estimates input + expected output tokens and throttles requests to stay under `AI_TOKENS_PER_MINUTE_BUDGET`.
- Enforce `AI_DAILY_TOKEN_BUDGET`. If exhausted, mark remaining jobs as deferred, preserve all input data, and stop AI calls until the next budget window.
- Implement bounded exponential backoff with jitter for transient/rate-limit errors; fail fast on authentication errors.

## 11.4 Configuration

Example `.env`:

```dotenv
APP_ENV=development
APP_TIMEZONE=Asia/Kolkata
LOG_LEVEL=INFO

DATABASE_URL=sqlite:///./data/database/pkm.db

AI_PROVIDER=groq
AI_MODEL=openai/gpt-oss-120b
GROQ_API_KEY=
OPENROUTER_API_KEY=
AI_REQUEST_TIMEOUT_SECONDS=90
AI_MAX_RETRIES=3
AI_DAILY_TOKEN_BUDGET=150000
AI_TOKENS_PER_MINUTE_BUDGET=6500
AI_FALLBACK_ENABLED=true
AI_FALLBACK_PROVIDER=openrouter
AI_FALLBACK_MODEL=z-ai/glm-5.3:free
AI_FALLBACK_DAILY_TOKEN_BUDGET=300000
AI_FALLBACK_TOKENS_PER_MINUTE_BUDGET=20000
AI_FALLBACK_COOLDOWN_SECONDS=60

GOOGLE_SHEETS_ENABLED=true
GOOGLE_SHEETS_SPREADSHEET_ID=
GOOGLE_APPLICATION_CREDENTIALS=./secrets/google-service-account.json

CHATGPT_ACCOUNT_A_PROFILE=./browser_profiles/account_a
CHATGPT_ACCOUNT_B_PROFILE=./browser_profiles/account_b

MAX_RECENT_CHATS_PER_RUN=5
```

---

# 12. AI Extraction Design

## 12.1 Versioned schemas & reprocessing metadata

Validate AI outputs with strict Pydantic v2 models. Track `schema_version`, `prompt_version`, and `model_used` on extracted records so future prompt improvements can selectively reprocess older conversations.

Example structured output:

```json
{
  "schema_version": "1.0",
  "conversation_assessment": {
    "contains_durable_knowledge": true,
    "reason": "The conversation explains a reusable backend concept."
  },
  "knowledge_items": [
    {
      "title": "Authentication vs Authorization",
      "category": "Technical Knowledge",
      "subcategory": "Backend Development",
      "summary": "Authentication verifies identity; authorization determines permitted actions.",
      "detailed_explanation": "A self-contained explanation that can be understood without the original chat.",
      "key_takeaways": [
        "Authentication establishes who a user is.",
        "Authorization determines what the user can access."
      ],
      "practical_applications": [
        "JWT-based authentication",
        "Role-based access control"
      ],
      "knowledge_type": "concept",
      "learning_status": "explored",
      "confidence": 0.92,
      "related_topics": ["JWT", "RBAC"],
      "source_message_ids": [],
      "evidence": [
        "The conversation discusses the distinction and gives examples."
      ]
    }
  ]
}
```

## 12.2 Categories, types, and learning status

- **Knowledge types:** `concept`, `procedure`, `problem_solution`, `decision`, `comparison`, `reference`, `insight`, `learning_resource`, `project_note`.
- **Categories:** `Technical Knowledge`, `General Knowledge`, `Career & Professional`, `Finance & Investment`, `Health & Fitness`, `Personal Development`, `Projects & Problem Solving`, `Learning Resources`, `Other`.
- **Learning status:** `explored` (default when merely asking), `understood`, `practiced`, `mastered` (applied conservatively based on explicit evidence of user comprehension/application, never inferred from message count alone).

---

# 13. Long Conversation Chunking

When a conversation exceeds the chunk token target:
1. Preserve chronological message order and keep message boundaries/code blocks intact.
2. Include conversation title and a compact carry-forward summary for subsequent chunks.
3. Persist chunk status so interrupted multi-chunk conversations resume cleanly.
4. Merge chunk-level candidates after extraction.

---

# 14. Knowledge Deduplication and Merging

1. **Exact checks:** Unique source conversation/message IDs, `content_hash`, and normalized title/content fingerprints.
2. **Candidate matching:** Normalized title, category/subcategory, and keyword overlap (local embeddings deferred to v1.1+).
3. **Semantic merge decision:** For ambiguous matches, ask the AI provider whether to enrich an existing record, create a separate record, or skip as a duplicate.
4. **Safe enrichment:** Preserve stable `knowledge_id`, append new source links, incorporate genuinely new details without overwriting detailed explanations with shorter summaries, and enqueue a `sync_jobs` update.

---

# 15. Database Design (SQLite WAL + Alembic)

Use synchronous SQLAlchemy 2.x with Alembic migrations. Configure every SQLite connection with:

```sql
PRAGMA journal_mode=WAL;
PRAGMA busy_timeout=5000;
PRAGMA foreign_keys=ON;
```

## 15.1 Core v1 tables

- **`accounts`**: `id`, `account_key` (`account_a`, `account_b`, `gemini`, ...), `platform` (`chatgpt`, `gemini`), `display_name`, `enabled`, `created_at`, `updated_at`.
- **`conversations`**: `id`, `account_id` (FK), `source_conversation_id` (nullable), `title`, `source_url`, `source_created_at`, `source_updated_at`, `first_collected_at`, `last_collected_at`, `content_hash`, `collection_status`, `processing_status`, `raw_payload`. Unique constraint on `(account_id, source_conversation_id)` when present.
- **`messages`**: `id`, `conversation_id` (FK), `source_message_id` (nullable), `role`, `content`, `sequence_number`, `source_timestamp`, `content_hash`, `created_at`.
- **`processing_jobs`**: `id`, `job_type`, `account_id`, `conversation_id`, `status`, `attempt_count`, `last_error`, `scheduled_at`, `started_at`, `completed_at`, `created_at`, `updated_at`.
- **`knowledge_items`**: `id` (stable knowledge ID), `title`, `category`, `subcategory`, `knowledge_type`, `summary`, `detailed_explanation`, `key_takeaways` (JSON), `practical_applications` (JSON), `learning_status`, `confidence`, `content_hash`, `schema_version`, `prompt_version`, `model_used`, `first_captured_at`, `last_updated_at`, `is_archived`.
- **`knowledge_sources`**: `id`, `knowledge_item_id` (FK), `conversation_id` (FK), `message_id` (nullable FK), `source_role`, `evidence_excerpt`, `linked_at`. Unique constraint preventing duplicate links.
- **`checkpoints`**: `id`, `scope`, `scope_key`, `checkpoint_value`, `updated_at`.
- **`ai_usage`**: `id`, `provider`, `model`, `operation`, `input_tokens`, `output_tokens`, `estimated_cost`, `request_status`, `error_code`, `job_id`, `created_at`.
- **`sync_jobs`**: `id`, `target`, `entity_type`, `entity_id`, `operation`, `status`, `attempt_count`, `last_error`, `last_attempt_at`, `created_at`, `updated_at`.
- **`daily_runs`**: `id`, `started_at`, `finished_at`, `status`, `collected_count`, `eligible_count`, `processed_count`, `failed_count`, `synced_count`, `summary`, `last_error`.
- **`system_events`**: `id`, `level`, `event_type`, `message`, `metadata` (JSON), `created_at`.

*(Tables for `attachments`, `knowledge_relations`, `knowledge_revisions`, and `categories` hierarchy are deferred to v1.1+.)*

## 15.2 Safe backups

Always back up SQLite using `sqlite3.Connection.backup()` (or `sqlite3 pkm.db ".backup 'backup.db'"`), never raw file copies while WAL is active.

---

# 16. Google Sheets Integration (Lean v1)

## 16.1 Spreadsheet tabs

To avoid cross-tab synchronization drift and stay well within Google Sheets API write quotas (~60 writes/min/user):

- **Python writes to 2 core tabs:**
  1. `Knowledge Base` — Master table of all knowledge items (including `Category` and `Subcategory` columns).
  2. `System Status` — Last run summary, per-account collection status, pending/failed job counts, and token usage.
- **Category & Dashboard views:** Create any category-specific tabs (e.g., `Technical Knowledge`, `Finance & Investment`) or `Dashboard` inside Google Sheets using native `=FILTER(...)` formulas or Filter Views referencing `Knowledge Base`. Python never needs to delete and re-insert rows across tabs when an item is re-categorized.

## 16.2 Columns in `Knowledge Base`

`Knowledge ID` | `Date Captured` | `Last Updated` | `Topic` | `Category` | `Subcategory` | `Knowledge Type` | `Summary` | `Detailed Explanation` | `Key Takeaways` | `Practical Applications` | `Learning Status` | `Confidence` | `Source Account(s)` | `Source Conversation(s)` | `Related Topics` | `Schema Version`

## 16.3 Batched transactional outbox sync

1. Commit knowledge changes and a `sync_jobs` record in the same SQLite transaction.
2. Fetch pending `sync_jobs` in batches.
3. Read existing `Knowledge ID` → row index mappings in one range read, then apply inserts and updates in batches via `spreadsheets.values.batchUpdate` (and `append` for new rows).
4. Mark `sync_jobs` complete only after API confirmation; retry transient failures with bounded backoff.

---

# 17. Scheduling, Orchestration, and Recovery

## 17.1 Scheduler (`systemd` user timer)

Use a `systemd` user service + timer (`~/.config/systemd/user/pkm-daily.timer`) instead of `cron`:

- `OnCalendar=*-*-* 02:00:00` (configurable)
- `Persistent=true` — automatically catches up missed runs on next boot/wake if the computer was off at 2:00 AM.
- Guard execution with `flock` (or a lockfile) so manual and scheduled runs never overlap.

## 17.2 Daily pipeline

1. Acquire process lock and create `daily_runs` record.
2. For each enabled account in config: collect top-N recent chats via Playwright Sync → normalize → hash → persist raw data to SQLite (isolated per account).
3. Enqueue processing jobs for new/changed conversations (`content_hash` changed).
4. Run deterministic eligibility filter → chunking → regex secret redaction → proactive TPM pacer → Groq extraction → JSON repair & Pydantic validation.
5. Deduplicate/merge → commit knowledge items, source links, and `sync_jobs` outbox in one transaction.
6. Batch-sync pending `sync_jobs` to Google Sheets (`Knowledge Base` and `System Status`).
7. Finalize `daily_runs` summary and checkpoints.

---

# 18. Security, Privacy, and Data Handling

- Treat `browser_profiles/`, `.env`, `secrets/`, `data/database/`, and `logs/` as sensitive; exclude all from Git and restrict filesystem permissions (`chmod 700` / `600`).
- Never log API keys, cookies, session tokens, or raw sensitive conversation content.
- Apply deterministic regex secret redaction (`redactor.py`) before sending any text to GroqCloud.
- Review GroqCloud's current retention and privacy terms before production use.

---

# 19. CLI Commands

Target CLI capabilities (via Typer):

- `pkm db upgrade` — Apply Alembic migrations.
- `pkm auth <account_key>` — Open headed Chrome profile for manual login/verification.
- `pkm collect` — Collect top-N recent chats from enabled accounts.
- `pkm process` — Process pending/changed conversations.
- `pkm retry processing` — Retry failed processing jobs.
- `pkm sync sheets` — Batch-sync pending `sync_jobs` to Google Sheets.
- `pkm run daily` — Run the full daily pipeline (with process lock).
- `pkm status` — Show last run, per-account status, pending/failed jobs, and AI usage.
- `pkm backup` — Create a safe online SQLite backup via `sqlite3.Connection.backup()`.

---

# 20. Testing Strategy (Pytest)

- **Unit tests:** Normalization, regex secret redaction, hashing, eligibility rules, chunking, JSON repair + Pydantic validation, proactive token-bucket pacer, deduplication/merge logic, Sheets row mapping.
- **Integration tests:** SQLite WAL repositories, transaction boundaries, `sqlite3.Connection.backup()`, mocked `httpx`/Groq responses, mocked Google Sheets `batchUpdate` sync & failure recovery.
- **Acceptance test:** Small fixture dataset (technical, non-technical, casual/skipped, duplicate/enriched, long chunked conversation, two accounts) verifying end-to-end idempotency and Sheets outage recovery without consuming real API quota.

---

# 21. Implementation Roadmap

Implement in phases; each phase must have passing tests before moving on:

- **Phase 0 — Foundation:** Project skeleton, `pyproject.toml`, `pydantic-settings`, logging, `.env.example`, `.gitignore`, Pytest setup, minimal CLI entry point.
- **Phase 1 — Database Foundation:** Sync SQLAlchemy 2.x + SQLite WAL PRAGMAs, Alembic migrations, core v1 tables, repositories, `Connection.backup()`, DB tests.
- **Phase 2 — ChatGPT Collection:** Parameterized `ChatGPTCollector` using Playwright Sync (`channel="chrome"`), manual auth command, top-N sidebar reader, conversation parser, `auth_required`/`blocked` handling.
- **Phase 3 — Normalization, Redaction & Eligibility:** Message normalization, SHA-256 hashing, regex secret redaction, deterministic eligibility filter, chunking.
- **Phase 4 — AI Abstraction, Groq Primary & OpenRouter Fallback:** `AIProvider` interface, `GroqProvider`, free-tier `OpenRouterProvider` (`z-ai/glm-5.3:free`) automatic failover, proactive TPM/daily token pacer, JSON repair, typed errors & retries, `AIUsageRepository`, mock provider for tests.
- **Phase 5 — Knowledge Extraction:** Versioned prompts + Pydantic schemas, `prompt_version`/`model_used` tracking, categorization, source linking.
- **Phase 6 — Deduplication & Merging:** Exact + candidate matching, AI-assisted merge decisions, safe enrichment without overwriting detailed notes.
- **Phase 7 — Google Sheets Integration:** Service account/OAuth setup, `Knowledge Base` + `System Status` tabs, batched `batchUpdate` upsert, transactional outbox & retry.
- **Phase 8 — Daily Orchestration & `systemd`:** Full `pkm run daily` pipeline, `flock` lock, `systemd` user timer (`Persistent=true`), `pkm status` and `pkm retry`.
- **Phase 9 — Hardening:** Backup verification, recovery drills, redaction rule tuning, rate-limit tests, operational README.
- **v1.1 Extensions (Post-v1):** `GeminiCollector` (top-5 recent chats from `gemini.google.com`), official ChatGPT export importer (`conversations.json`), local `OllamaProvider`, `knowledge_relations`, `knowledge_revisions`, and weekly reports.

---

# 22. Instructions for the IDE Coding Agent

1. Treat this document as the single source of truth and implement strictly in phase order.
2. Keep code synchronous, modular, typed, and tested. Do not introduce `asyncio` or `aiosqlite` unless a concrete requirement demands it.
3. Persist raw source data before invoking AI; never couple domain logic to Groq SDK types.
4. Never bypass CAPTCHAs or anti-bot gates; fail gracefully to `auth_required` / `blocked`.
5. Never use real API quota in automated tests.
6. **First task:** Implement **Phase 0 only** (skeleton, `pyproject.toml`, `pydantic-settings`, logging, `.env.example`, `.gitignore`, Pytest setup, minimal Typer CLI, `README.md`), run tests, and show the resulting project tree before starting Phase 1.

