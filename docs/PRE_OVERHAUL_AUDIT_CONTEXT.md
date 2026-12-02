# Pre-Overhaul Audit & Rollback Context (2026-12-02)

## Purpose
This document and the accompanying Git tag `backup/pre-overhaul-2026-12-02` capture the exact verified working baseline **before** executing the full architecture overhaul (`full_overhaul_and_browser_fix_plan.md`).

## Baseline Inventory
- **Previous GitHub HEAD:** `66798e7` (`feat(labels): auto-ignore customers in Issue and configured WhatsApp Business labels`)
- **Checkpoint Contents Committed Here:**
  - Pre-overhaul `session_resilience.js` / `server.js` / `database.py` / `waha_launcher.py` / `waha_client.py` / `main.py` / `main_window.py` / `accounts_page.py` + `tests/test_session_resilience.py`
  - Test suite verification prior to overhaul: `66 passed` (`pytest -q`)
- **Excluded Local Data (backed up locally in `.pre_overhaul_local_backup/` only, NEVER pushed to GitHub):**
  - `nexus_automata.db`
  - `wa_web_engine/sessions/` (`session-account_gc`, `session-account_hg`)
  - `wa_web_engine/sessions_backup/`

## Why the Overhaul Is Being Executed
1. **Browser Naturalness & Session Persistence:** Strip unnatural Puppeteer/Chromium throttling & automation flags (`--enable-automation`, `--disable-background-networking`, `--no-sandbox`, `--no-restore-session-state`, V8/disk limits, `Default/Sessions` startup deletion, `LocalWebCache` request interception), fix missing `Local State` + `Default/Service Worker` in backups, eliminate blocking synchronous `fs.*Sync` disk freezes on Node's event loop, extend graceful shutdown timeout above `10s`, remove permanent 5-retry reconnect cutoff, and enable native WhatsApp Web Dark Mode by default for new profiles.
2. **Voice Removal:** Remove customer voice/audio downloading, Groq Whisper transcription, Gemini multimodal audio fallback, and UI/queue/webhook voice handling while keeping Human VA `fromMe` media takeover detection.
3. **Hardcoded Drops & Performance Fixes:** Replace per-day global 800/day quota across all accounts with per-account tracking + post-send recording; replace rigid `60s` drop with `engineStart - 300s` backlog cutoff; fix `sanitize_ai_reply` false positives and Gemini single-key retry waste; offload blocking SQLite calls off FastAPI, asyncio, and Qt GUI threads; add shared HTTP pooling; repair `AccountsPage` `Reload Tab` `NameError`, `AIPage` model overwrite, and `ContactSaverPage` stop control; remove dead legacy panels & 0-byte DB clutter.

## How to Restore Pre-Overhaul Code & Data (If Needed)
```powershell
# Restore exact source code checkpoint:
git checkout backup/pre-overhaul-2026-12-02

# Restore local SQLite DB + Chrome session folders (ensure CyberSolu Auto & Node/Chrome are stopped first):
# Copy contents of .pre_overhaul_local_backup\<timestamp>\ back into repo root & wa_web_engine\
```
