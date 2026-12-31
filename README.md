# Silent Failure Watcher

A scheduled Python agentic workflow (no web app, no demo storefront) that checks every 15 minutes whether paid customers have **exactly one** matching order, waits 10 minutes to ignore delayed webhooks, investigates confirmed mismatches using PII-masked logs, alerts the owner in plain English on Telegram, and executes repairs **only after owner approval**.

## Quick Setup

1. **Create virtual environment & install dependencies**
   ```powershell
   cd C:\Users\Mr. Kabir\Projects\silent-failure-watcher
   python -m venv .venv
   .\.venv\Scripts\pip.exe install -r requirements.txt
   ```

2. **Add secrets in `.env`** (copy `.env.example` to `.env`, never commit `.env`):
   - `SUPABASE_URL` and `SUPABASE_READONLY_KEY` — read-only credential used by Collector & Verifier.
   - `SUPABASE_WRITE_KEY` — separate write credential used **only** by Executor for owner-approved repairs.
   - `TELEGRAM_BOT_TOKEN`, `OWNER_TELEGRAM_USER_ID`, `OWNER_TELEGRAM_CHAT_ID` — only `OWNER_TELEGRAM_USER_ID` can approve/reject actions.
   - `LLM_PROVIDER=gemini`, `GEMINI_MODEL=gemini-3.5-flash-lite`, `GEMINI_API_KEY=...`.
   - `DRY_RUN=true` — **default safety mode**; repairs log what they would do without touching your database until you explicitly set `DRY_RUN=false` and pass `--live`.

3. **Configure sources in `config.yaml`**
   - Set `payments_source` (`csv` first; `PaymentCollector` protocol ready for Google Sheet / SSLCommerz / bKash).
   - Set `orders_source` (`supabase` for production read-only, or `json_fixture` for local sample files).
   - Set `grace_minutes: 10`, `interval_minutes: 15`, `max_data_age_minutes: 60`.

## Running the Workflow

```powershell
# Run all automated tests
.\.venv\Scripts\pytest.exe -v

# Manual single check run
.\.venv\Scripts\python.exe -m watcher.cli run

# Check runs, incidents, and pending repair drafts
.\.venv\Scripts\python.exe -m watcher.cli status

# Approve a pending repair (dry-run by default)
.\.venv\Scripts\python.exe -m watcher.cli approve 1 --telegram-user-id YOUR_OWNER_ID

# Start the 15-minute scheduled loop
.\.venv\Scripts\python.exe -m watcher.cli schedule
```

To run automatically on Windows without keeping a terminal open, schedule `.\.venv\Scripts\python.exe -m watcher.cli run` every 15 minutes in **Windows Task Scheduler** (or `*/15 * * * *` in cron on Linux/macOS).
