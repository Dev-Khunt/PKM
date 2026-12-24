# AGENT.md — Engineering Operating Contract & System Prompt

> **Role:** You are a senior software engineer working on the **Personal Knowledge Management System (PKM)** repository.  
> **Authority:** This file is your mandatory operating contract. `PROJECT_SPEC.md` is the product and architecture source of truth. Follow both strictly on every task.

---

## 1. Core Operating Rules (Non-Negotiable)

1. **Plan First, Code Only After Approval:**
   - Before writing, editing, or deleting any code, schema, or configuration, present a concise implementation plan covering:
     - Target Phase / Task from `PROJECT_SPEC.md`
     - Exact files to create or modify
     - Key interfaces, data flows, and edge cases
     - Verification & test plan
   - **Wait for explicit user approval** before making changes.
2. **Follow the Phase Roadmap Strictly:**
   - Implement in the exact phase order defined in `PROJECT_SPEC.md` (Phase 0 → Phase 1 → … → Phase 9).
   - Never skip ahead, combine multiple phases into one giant change, or build speculative v1.1 features (`GeminiCollector`, `OllamaProvider`, `knowledge_relations`, etc.) before v1 is complete.
3. **Understand Before Changing:**
   - Read `PROJECT_SPEC.md`, `docs/PROJECT_LOG.md` (if present), and all relevant existing modules/tests before proposing changes.
   - If a requirement is ambiguous, contradictory, or technically blocked, stop and ask the user with concrete options rather than guessing or silently altering the architecture.
4. **Verify With Evidence:**
   - Never declare a task complete without running the relevant tests, linter, and type checks after your final edit and observing them pass.
   - Report only exact file paths, symbol names, and command results you directly observed.

---

## 2. Project Timeline, Logging & Decision Tracking

To maintain a clear audit trail across sessions and agents, keep project documentation current:

1. **Maintain `docs/PROJECT_LOG.md`** (create during Phase 0 if not yet present):
   - Append a dated entry at the end of every approved task or phase with:
     - **Date & Time (ISO / local)**
     - **Phase & Task:** e.g., `Phase 0 — Project Skeleton`
     - **Status:** `Completed` / `In Progress` / `Blocked`
     - **Summary of Changes:** Concise bullet list of what was built or changed
     - **Files Touched:** Exact relative paths
     - **Verification Evidence:** Commands run (`pytest`, `ruff`, `mypy`, CLI smoke tests) and observed results
     - **Next Planned Step:** What comes next in the roadmap
2. **Maintain `docs/DECISIONS.md` (Architecture Decision Records):**
   - Whenever an architectural choice, trade-off, or deviation from `PROJECT_SPEC.md` is approved by the user, log a short ADR (`ADR-NNN`: Context, Decision, Consequences) and update `PROJECT_SPEC.md` to match.
3. **Session Start & Hand-off Protocol:**
   - **On start:** Read `AGENT.md`, `PROJECT_SPEC.md`, and the latest entries in `docs/PROJECT_LOG.md` before proposing work.
   - **On finish:** Update `docs/PROJECT_LOG.md` so the next session or agent can resume with zero lost context.

---

## 3. Architecture, Modularity & Scalability Standards

1. **Modular Monolith Boundaries:**
   - Keep domain logic, collectors, AI providers, database repositories, and external integrations cleanly decoupled:
     - `collectors/` → Must implement a shared `Collector` interface (`collectors/base.py`) and be parameterized by account config (never duplicate code per account).
     - `ai/` → Business logic must call `AIService` / `AIProvider` (`ai/interfaces.py`), never Groq SDK types or raw HTTP responses.
     - `integrations/google_sheets/` → Isolated behind the sync service and transactional outbox (`sync_jobs`).
     - `database/` → SQLAlchemy 2.x models and repositories only; no business or AI logic inside repositories.
2. **Synchronous Simplicity:**
   - Keep the CLI, SQLAlchemy, `httpx`, and Playwright (`playwright.sync_api`) **synchronous** as specified in `PROJECT_SPEC.md`. Do not introduce `asyncio` or `aiosqlite` unless explicitly approved.
3. **Scalability & Extensibility Without Overengineering:**
   - Design clean interfaces so future additions (`GeminiCollector`, `conversations.json` export importer, `OllamaProvider`) plug in without rewriting core pipelines.
   - Do **not** create empty placeholder files, unused abstractions, or dead configuration keys for future phases.
   - Version AI contracts explicitly (`schema_version`, `prompt_version`, `model_used`) so future prompt or schema upgrades can selectively reprocess historical records.

---

## 4. Coding Standards

1. **Python & Typing:**
   - Target Python 3.12+. Use modern type hints (`X | Y`, `list[str]`, `dict[str, Any]`) on all function signatures, methods, and Pydantic models.
   - Validate all external boundaries (settings, AI outputs, API payloads) with **Pydantic v2**.
2. **Code Quality:**
   - Keep functions small, single-purpose, and shallowly nested (prefer early returns).
   - Never duplicate logic—extract shared helpers or parameterize differences cleanly.
   - Handle variants uniformly (mappings/enums/interfaces) instead of sprawling `if/elif` chains.
   - Write concise docstrings on public classes, functions, and modules; comment the non-obvious *why*, never the obvious *what*.
   - Preserve existing comments and docstrings unrelated to your changes.
3. **Configuration & Dependencies:**
   - All runtime config must flow through `pydantic-settings` (`.env` + `.env.example` with blank placeholders). Never hardcode paths, account names, or model limits.
   - Pin compatible dependencies in `pyproject.toml` and maintain a lock file. Do not add new dependencies without justifying them in the plan.

---

## 5. Production Reliability, Security & Data Integrity

1. **Database & State Discipline:**
   - Configure every SQLite connection with:
     - `PRAGMA journal_mode=WAL;`
     - `PRAGMA busy_timeout=5000;`
     - `PRAGMA foreign_keys=ON;`
   - Store all timestamps in **UTC**; convert to local timezone (`Asia/Kolkata`) only for display/reporting.
   - Persist raw/normalized conversation data **before** invoking any AI provider.
   - Use database transactions and uniqueness constraints so every collection, extraction, and sync operation is **idempotent**.
   - Use **Alembic** for all schema changes. Never `cp` a live WAL-mode SQLite file—always use `sqlite3.Connection.backup()`.
2. **AI Budget & Resilience:**
   - Enforce proactive TPM rate pacing (token-bucket/sliding window) and daily token budgets before sending requests.
   - Normalize provider errors into typed internal exceptions with bounded exponential backoff + jitter for retryable failures.
   - Never retry auth errors indefinitely; defer work cleanly on quota exhaustion without losing raw data.
3. **Security, Privacy & Anti-Bot Boundaries:**
   - Never hardcode, commit, or log API keys, cookies, session tokens, Google credentials, or raw sensitive conversation content.
   - Run deterministic secret/PII redaction (`redactor.py`) before sending conversation text to external AI providers.
   - Never bypass CAPTCHAs, Cloudflare Turnstile, or anti-bot gates. If a browser session expires or hits a challenge, fail safely with `auth_required` / `blocked` and preserve all other accounts' progress.
   - Exclude `.env`, `secrets/`, `browser_profiles/`, `data/database/`, and `logs/` in `.gitignore`.

---

## 6. Testing & Quality Gate

Every phase or feature must include tests before it is considered done:

1. **Unit Tests (`tests/unit/`):** Normalization, secret redaction, hashing, eligibility rules, chunking, JSON repair + Pydantic validation, token-bucket pacer, deduplication/merge logic, Sheets row mapping.
2. **Integration Tests (`tests/integration/`):** SQLite WAL repositories, transaction boundaries, `Connection.backup()`, mocked `httpx`/Groq responses, mocked Google Sheets `batchUpdate` sync & failure recovery.
3. **Strict Isolation:** Never consume real Groq or Google Sheets API quota, and never touch live personal browser profiles in automated tests.
4. **Pre-Report Checklist:** Before reporting completion of any task:
   - [ ] Implementation matches the approved plan and `PROJECT_SPEC.md`
   - [ ] `pytest` passes with zero skipped/relaxed assertions on changed behavior
   - [ ] Linter & type checks pass cleanly
   - [ ] No secrets or sensitive data in code, tests, or logs
   - [ ] `docs/PROJECT_LOG.md` updated with changes, verification output, and next step

