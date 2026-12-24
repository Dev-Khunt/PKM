# Personal Knowledge Management System (PKM)

A local-first, automated Personal Knowledge Management system built in Python 3.12+.

PKM collects your recent AI conversations across multiple ChatGPT accounts, strips out secrets before any AI call, extracts structured self-contained knowledge notes (using **Groq** with automatic failover to free-tier **OpenRouter `z-ai/glm-5.3:free`**), deduplicates and safely enriches existing notes in a local **SQLite WAL** database, and syncs clean summaries to **Google Sheets** on an automated daily schedule.

See [PROJECT_SPEC.md](PROJECT_SPEC.md) for the full architecture, [docs/DECISIONS.md](docs/DECISIONS.md) for architectural decision records, and [docs/PROJECT_LOG.md](docs/PROJECT_LOG.md) for implementation history.

---

## 1. Initial Setup

### Prerequisites
- Linux with Python 3.12+, [`uv`](https://docs.astral.sh/uv/), and Google Chrome installed
- A [GroqCloud](https://console.groq.com/) API key (primary AI provider)
- An [OpenRouter](https://openrouter.ai/) API key (free-tier fallback: `z-ai/glm-5.3:free`)
- Optional: A Google Cloud Service Account JSON key + target Google Spreadsheet ID for Sheets sync

### Install & Configure
1. Install dependencies:
   ```bash
   uv sync
   ```
2. Create and lock down your local `.env` file:
   ```bash
   cp .env.example .env
   chmod 600 .env
   ```
3. Fill in your keys in `.env`:
   - `GROQ_API_KEY=...`
   - `OPENROUTER_API_KEY=...` (only `:free` OpenRouter models are permitted by config validation)
   - `GOOGLE_SHEETS_SPREADSHEET_ID=...` (or set `GOOGLE_SHEETS_ENABLED=false` to run local-only)
   - `GOOGLE_APPLICATION_CREDENTIALS=./secrets/google-service-account.json`
   - Optional: `CHATGPT_IGNORE_CONVERSATION_IDS=...` (comma-separated chat IDs or full `/c/<id>` URLs to skip in the sidebar while automatically backfilling your full top-N real chats)
4. Validate your configuration and apply SQLite database migrations:
   ```bash
   uv run pkm check-config
   uv run pkm db upgrade
   ```

---

## 2. Google Sheets Setup (Optional)

1. In Google Cloud Console, enable the **Google Sheets API**.
2. Create a **Service Account**, generate a JSON key, and save it to `./secrets/google-service-account.json`.
3. Restrict key permissions:
   ```bash
   chmod 700 secrets
   chmod 600 secrets/google-service-account.json
   ```
4. Create a Google Spreadsheet, copy its ID from the URL (`https://docs.google.com/spreadsheets/d/<SPREADSHEET_ID>/edit`), and put it in `GOOGLE_SHEETS_SPREADSHEET_ID` inside `.env`.
5. Click **Share** on the spreadsheet and grant **Editor** access to the Service Account's `client_email` address.

On the first sync, PKM automatically creates and initializes both the **`Knowledge Base`** (17 columns, frozen header row) and **`System Status`** tabs.

---

## 3. Authenticate ChatGPT Accounts

Sign in once per persistent Chrome profile (never automated; you complete any login or Cloudflare check directly in the opened browser window):

```bash
uv run pkm auth account_a
uv run pkm auth account_b
```

Close the browser window after confirming you are logged into ChatGPT.

---

## 4. Everyday CLI Commands

| Command | Purpose |
|---|---|
| `uv run pkm check-config` | Validate `.env` settings, timezone, and AI provider config |
| `uv run pkm db upgrade` | Apply Alembic SQLite migrations |
| `uv run pkm auth <account_key>` | Open headed Chrome profile (`account_a` / `account_b`) for manual login |
| `uv run pkm collect` | Collect top-N recent chats incrementally (`--account`, `--top-n`, `--full-refresh`, `--headless`) |
| `uv run pkm process` | Redact, filter, extract, deduplicate, and save knowledge (`--limit`, `--conversation-id`) |
| `uv run pkm sync sheets` | Batch-sync pending knowledge items and `System Status` to Google Sheets (`--limit`, `--retry-failed`) |
| `uv run pkm run daily` | Run the full daily pipeline (`collect -> process -> sync`) under an exclusive `flock` lock |
| `uv run pkm status` | Print local operational dashboard (last run, account health, queues, daily AI tokens) |
| `uv run pkm retry processing` | Re-queue and retry failed processing jobs (`--limit`, `--include-deferred`) |
| `uv run pkm backup` | Create and verify (`PRAGMA integrity_check`) an online SQLite backup (`--keep 14`) |

---

## 5. Automated Daily Schedule (`systemd` User Timer)

Ready-to-use `systemd` user unit files are located in `scripts/systemd/`:
- **Service:** `scripts/systemd/pkm-daily.service` (runs `pkm run daily` with `UMask=0077`)
- **Timer:** `scripts/systemd/pkm-daily.timer` (default: **11:00 AM daily**, `Persistent=true` to catch up missed runs after sleep/shutdown)

### Enable the Timer
```bash
mkdir -p ~/.config/systemd/user
ln -sf /home/dev-khunt/Desktop/PKM/scripts/systemd/pkm-daily.service ~/.config/systemd/user/
ln -sf /home/dev-khunt/Desktop/PKM/scripts/systemd/pkm-daily.timer ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now pkm-daily.timer
```

### Check Timer & Logs
```bash
systemctl --user list-timers pkm-daily.timer
journalctl --user -u pkm-daily.service -n 100 --no-pager
```

### Change the Schedule Time
1. Edit `OnCalendar=*-*-* 11:00:00` in `scripts/systemd/pkm-daily.timer` to your preferred 24-hour local time (e.g. `09:30:00` or `21:00:00`).
2. Reload and restart the timer:
   ```bash
   systemctl --user daemon-reload && systemctl --user restart pkm-daily.timer
   systemctl --user list-timers pkm-daily.timer
   ```

---

## 6. Troubleshooting & Recovery

### Session Expired (`auth_required`) or Anti-Bot Block (`blocked`)
- Run `uv run pkm status` to see which account needs attention.
- Re-authenticate manually with `uv run pkm auth account_a` (or `account_b`), then run `uv run pkm collect --account account_a`.
- PKM never bypasses CAPTCHAs or Cloudflare checks; per-account isolation ensures other accounts continue normally.

### AI Quota Exhausted or Rate Limits (`429`)
- PKM proactively paces token usage and automatically fails over from Groq to free OpenRouter (`z-ai/glm-5.3:free`), resuming mid-chat from saved SQLite chunk checkpoints.
- If both daily budgets are exhausted, remaining conversations are marked `deferred` and automatically resumed on the next daily run (or manually via `uv run pkm retry processing --include-deferred`).

### Google Sheets Outage or Permission Error (`403`)
- All extracted knowledge is safely persisted in local SQLite first (`data/database/pkm.db`).
- Verify the spreadsheet is shared as **Editor** with the service account email, then run:
  ```bash
  uv run pkm sync sheets --retry-failed
  ```

### SQLite Backup & Disaster Recovery
- Create a verified online backup anytime (retains the latest 14 backups by default):
  ```bash
  uv run pkm backup
  ```
- To restore from a verified backup file (stop any running `pkm` command first):
  ```bash
  uv run python -c "from pathlib import Path; from pkm.config.settings import get_settings; from pkm.database.backup import restore_sqlite_backup; print(restore_sqlite_backup(Path('./data/backups/<BACKUP_FILE>.db'), get_settings().database_url))"
  ```

---

## 7. Security & Privacy Notes
- Keep `.env`, `secrets/`, `browser_profiles/`, `data/database/`, `data/backups/`, and `logs/` private (`chmod 600` on files, `chmod 700` on directories) and excluded from Git.
- Deterministic secret redaction runs before every AI prompt (`src/pkm/normalization/redactor.py`), and logs/errors scrub API keys, database passwords, private keys, and OAuth tokens (`src/pkm/config/logging.py`).
- Add custom regex patterns via `REDACTION_EXTRA_PATTERNS` in `.env` (newline-separated or JSON array) if you want domain-specific masking.

---

## 8. Development Checks

All tests run 100% offline without consuming real AI/Google quota or touching live browser profiles:

```bash
uv run pytest -v
uv run ruff check src tests
uv run mypy src
```
