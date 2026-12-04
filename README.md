# CyberSolu Auto — Multi-Account WhatsApp Automation & AI CRM Suite

<p align="center">
  <b>Local-First Multi-Account WhatsApp Business CRM, Keyword Rule Studio, 3-Tier AI Support Engine, Ignored Label Filter, Catch-Up Studio, and Sequential Contact Saver.</b>
</p>

<p align="center">
  <a href="https://www.python.org/"><img src="https://img.shields.io/badge/Python-3.10%2B-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python 3.10+"/></a>
  <a href="https://nodejs.org/"><img src="https://img.shields.io/badge/Node.js-18%2B-339933?style=flat-square&logo=node.js&logoColor=white" alt="Node.js 18+"/></a>
  <a href="https://pypi.org/project/PyQt6/"><img src="https://img.shields.io/badge/UI-PyQt6%20Desktop-41CD52?style=flat-square&logo=qt&logoColor=white" alt="PyQt6"/></a>
  <a href="https://deepmind.google/technologies/gemini/"><img src="https://img.shields.io/badge/AI%20Engine-Gemini%20%7C%20Groq%20%7C%20OpenRouter-8E75B2?style=flat-square&logo=google&logoColor=white" alt="AI Cascade"/></a>
  <a href="https://www.sqlite.org/"><img src="https://img.shields.io/badge/Database-SQLite%20WAL-003B57?style=flat-square&logo=sqlite&logoColor=white" alt="SQLite WAL"/></a>
  <a href="tests/"><img src="https://img.shields.io/badge/Tests-76%20Passing-2ea44f?style=flat-square" alt="76 Passing Tests"/></a>
</p>

---

## Executive Summary & System Overview

**CyberSolu Auto** is a local-first **Multi-Account WhatsApp Automation and Customer Support CRM** built for e-commerce teams and customer support desks.

It connects a **PyQt6 (Python)** desktop GUI and **FastAPI (`127.0.0.1:8000`)** ingestion/worker pipeline to an embedded **Node.js + Puppeteer / `whatsapp-web.js` Gateway (`127.0.0.1:3000`, `wa_web_engine/`)**, supporting:

* Real-time inbound and outbound event ingestion via local FastAPI webhook (`POST /webhook`).
* Durable SQLite `WAL` message queue (`nexus_automata.db`) dispatched via `asyncio.Event` wakeups (`4` concurrent workers) with `asyncio.to_thread(...)` non-blocking database access.
* Multi-account keyword rule engine (`=`, `Like`, `Start with`, `End with`, `Contains`) with account-target isolation and rule media attachments.
* 3-Tier Text AI Cascade (**Tier 1: Google Gemini** $\rightarrow$ **Tier 2: Groq Cloud** $\rightarrow$ **Tier 3: OpenRouter**) with confidence-gated structured JSON output, quoted-reply / prior-agent context awareness, and fail-closed leak sanitization. *(Inbound voice/audio transcription was removed in the December 2026 overhaul; Human VA outbound `fromMe` media/voice replies still trigger Human Takeover.)*
* O(1) in-memory **Ignored WhatsApp Business Labels** gate (`wa_web_engine/label_filter.js`) that prevents automation in labeled chats (e.g., `Issue`).
* **Catch-Up Studio** for scanning unread customer chats and aggregating multi-message customer bursts cleanly.
* **Contact Saver** for labeling/renaming chats sequentially (`#2250`, `#2251`, ...) directly via WhatsApp Web with real abort cancellation (`POST /api/labels/save-contacts/abort`).
* **HDD-Safe Chromium Persistence & Cold A/B Backups** (`wa_web_engine/session_resilience.js`) engineered for mechanical 7200 RPM HDDs and multi-account non-blocking launch.

---

## Architecture & Message Processing Pipeline

```mermaid
flowchart TD
    Customer["Customer Message (Text)"] --> WWeb["wa_web_engine (Node.js / whatsapp-web.js :3000)"]
    WWeb --> LabelGate{"Ignored Label / Group /<br/>5-Min Pre-Launch Cutoff?"}
    LabelGate -->|"Skip"| DropEngine["Skipped at Gateway"]
    LabelGate -->|"Forward"| FastAPI["FastAPI Webhook Server (127.0.0.1:8000/webhook)"]
    FastAPI -->|"Echo Check + Deduplicate + Enqueue (WAL)"| DB[("SQLite DB (nexus_automata.db)")]
    DB --> Worker["DurableQueueProcessor (4 asyncio workers)"]

    Worker --> Prefilter{"Code Pre-Filter<br/>(Acks, Color Selection, Excluded No.)"}
    Prefilter -->|"Drop"| Ignored["Queue Status: ignored"]
    Prefilter -->|"Proceed"| Takeover{"Human Takeover or<br/>Cooldown Active?"}

    Takeover -->|"Active"| Ignored
    Takeover -->|"Clear"| RuleMatch{"Static Rule Match?"}

    RuleMatch -->|"Match Found"| RateGov["Per-Account Rate Governor & Send"]
    RuleMatch -->|"No Match"| AICheck{"AI Master / Fallback ON?"}

    AICheck -->|"OFF"| Ignored
    AICheck -->|"ON"| Cascade["3-Tier AI Text Cascade"]

    subgraph CascadeEngine["3-Tier AI Engine (Text + Structured JSON Gate)"]
        Tier1["Tier 1: Google Gemini (Slots 1-3, response_schema JSON)"] -->|"Failover"| Tier2["Tier 2: Groq Cloud (Slot 5)"]
        Tier2 -->|"Failover"| Tier3["Tier 3: OpenRouter (Slot 4)"]
    end

    Cascade --> CascadeEngine
    CascadeEngine --> AntiRepeat{"Recently Sent Identical<br/>Reply (@lid / @c.us)?"}
    AntiRepeat -->|"Duplicate"| Ignored
    AntiRepeat -->|"Unique"| RateGov

    RateGov -->|"POST /api/sendText / sendFile"| WWeb
    WWeb --> Sent["Customer Receives Reply"]
    Sent --> Mem["Post-Send record_send() + Cooldown + Conversation Turn"]
```

---

## Core Subsystems & Recent Architectural Changes

### 1. Natural Browser Persistence & HDD-Friendly Multi-Account Startup (`wa_web_engine/`)
* **Non-Blocking Multi-Account Boot**: `POST /api/sessions/start` initializes session state immediately and runs Chromium launch asynchronously inside `sessionObj.launchPromise`, protected by a sequential `acquireLaunchSlot(90000)` mutex so Account 2+ queues cleanly without triggering `waha_client.py`'s HTTP timeout or leaving the desktop UI stuck in `STARTING`.
* **Single-Tab Stability & Promo Suppression**: `IGNORED_PUPPETEER_DEFAULT_ARGS` strips `--enable-automation`, `--disable-hang-monitor`, `--disable-ipc-flooding-protection`, and `--disable-dev-shm-usage` while keeping `--no-restore-session-state`, `--disable-session-crashed-bubble`, `--hide-crash-restore-bubble`, `--disable-features=MemorySaverMode`, and Puppeteer's sync/background-networking suppression. `cleanStaleProfileLocks()` removes only crash lock files (`SingletonLock`, `SingletonCookie`, `SingletonSocket`) and stale tab restore files (`Default/Sessions`) so Chromium never restores duplicate tabs (`2+` tabs caused Puppeteer frame-detachment stalls).
* **HDD Cache Bounds & Extended Protocol Timeout**: Bounded disk and media caches (`--disk-cache-size=157286400` / 150 MB and `--media-cache-size=104857600` / 100 MB) keep V8 JS heap uncapped while preventing unbounded mechanical-disk cache churn. `CLIENT_PROTOCOL_TIMEOUT_MS` is set to `420000` ms (`7` minutes) to survive slow HDD IndexedDB flushes.
* **Cold A/B Session Backups & Recovery (`session_resilience.js`)**:
  * Asynchronous `fs.promises` backups with `setImmediate` yields mirror critical Chrome identity state (`Default/Local Storage`, `Default/IndexedDB`, `Default/Service Worker/Database`, `Local State`, etc.) while skipping disposable multi-file `Service Worker/CacheStorage` blobs.
  * `shouldRunPreLaunchColdBackup(backupBaseDir, sessionName, maxAgeMs = 2h)` skips redundant 100+ MB pre-launch cold backups when a verified healthy backup already exists within the last 2 hours.
  * `ResilientLocalAuth` guards against transient WhatsApp/IndexedDB logout races, checks native IndexedDB health via `validateAndRepairSessionProfile` before ever considering a cold-backup rollback on `LOGOUT`, allows `1` startup timeout retry (`4000ms`) and `2` transient frame-detach retries (`2500ms`) after tearing down orphaned browsers, sets `defaultViewport: null`, and injects default WhatsApp Web Dark Mode (`theme="dark"`, `system-theme-mode="false"`) on newly created profiles only.
* **Loopback-Only Gateway & DPAPI Secret Storage**:
  * `wa_web_engine/server.js` binds dual loopback (`127.0.0.1` + `::1`, closing `0.0.0.0`/`::` LAN exposure without Windows `localhost` IPv6 stalls), restricts CORS to localhost origins, auto-provisions a strong `WAHA_API_KEY` via [waha_launcher.py](waha_launcher.py) when unset, disables arbitrary raw `filePath` local reads on `/api/sendFile` (uploads arrive as base64 from `waha_client.py`), and hides stack traces in `500` responses.
  * [vault.py](vault.py) encrypts SQLite fallback secrets (`vault_*`) using Windows DPAPI (`CryptProtectData`, `dpapi:` prefix) whenever OS `keyring` is unavailable, while `MainWindow.closeEvent` preserves today's `send_log` entries and `reset_session_queue_on_startup()` keeps `message_dedup` hashes for 48 hours and `send_log` for 7 days.

### 2. 3-Tier Text AI Cascade (`ai_engine.py`, `ai_key_pool.py`)
* **Tier 1 — Google Gemini**: Up to 3 key slots (`nexus_ai_key`, `_2`, `_3`, default `gemini-3.5-flash-lite`) with round-robin selection (trying each key at most once per request), enforcing `response_mime_type: "application/json"` and `response_schema`, `max_output_tokens: 1024`, and `build_gemini_contents()` strict alternating `user` $\rightarrow$ `model` turns.
* **Tier 2 — Groq Cloud**: Failover (`llama-3.3-70b-versatile`) with `build_openai_messages()` turn sanitization and JSON response mode.
* **Tier 3 — OpenRouter**: Final failover (`openrouter/free`) with `build_openai_messages()`.
* **Confidence Gate & Fail-Closed Sanitizer**: `parse_ai_structured_response()` enforces `should_reply == true` and `confidence >= 0.80`; `sanitize_ai_reply()` strips reasoning tags (`<think>`, `<reasoning>`) and blocks JSON metadata/truncated refusal leaks (`CANNOT_ANSWER`) without false-blocking normal English words like `"confidence"`.
* **No Audio/Voice Pipeline**: All inbound voice download and Whisper/multimodal transcription logic was removed on `2026-12-02` to simplify execution and reduce I/O/API overhead.

### 3. Keyword Rule Engine & Catch-Up Studio (`rule_engine.py`, `ui/pages/`)
* **Operators**: `=` (Exact), `Start with`, `End with`, `Like` (`%` and `_` SQL-style wildcards), and `Contains`, with deterministic priority scoring and per-account `account_target` isolation (`ALL` or specific session).
* **Attachment Bulk Loading**: `get_all_rules()` bulk-loads `rule_attachments` in a single query (`3s` RAM TTL cache in `DurableQueueProcessor`).
* **Catch-Up Studio**: Scans unread chats via `GET /api/unread-messages`, aggregates multi-message bursts cleanly, includes quoted context, and runs the same Rule/AI pipeline.

### 4. Ignored WhatsApp Business Labels (`wa_web_engine/label_filter.js`)
* Maintains O(1) in-memory sets (`ignoredLabelIds`, `ignoredLabelJids`) per active session.
* Synced via `POST /api/ignored-labels` (`ignored_labels_enabled` / `ignored_label_names`, default `Issue`, case-insensitive) and kept current on live label-change events (`chat_labels`).

### 5. Rate Governor, Anti-Repetition, Human Takeover & 5-Min Filter
* **Per-Account Daily Cap (`rate_governor.py`)**: Tracks `send_log` per `session_name`, records sends only **after** actual delivery, supports `send_daily_cap = 0` (`Unlimited`), and applies randomized human-like send delay + jitter.
* **Dual Identity Anti-Repetition**: Matches recent outbound replies across both `@lid` and resolved `@c.us` phone numbers (`lid_phone_mappings`).
* **Human VA Takeover (`webhook_server.py`)**: Outbound `fromMe` replies not matching the bot's own echo ledger (including manual VA voice notes/media) pause automation for that chat (`human_takeover_minutes`, default `5`).
* **5-Minute Pre-Launch Cutoff**: `ENGINE_LAUNCH_CUTOFF_SEC` (`server.js`) and `_WEBHOOK_LAUNCH_CUTOFF_TS` (`webhook_server.py`) ignore historical backlog older than `boot - 300s` so delayed live messages after boot are not dropped.

---

## Repository Structure

```
whatsapp_auto/
├── main.py                         # App entrypoint, WAL DB init, FastAPI (:8000), worker loop (4), startup thread
├── main_window.py                  # PyQt6 MainWindow & coordinated shutdown sequence
├── database.py                     # SQLite WAL schema, connection PRAGMAs, CRUD, A/B DB backup/restore helpers
├── queue_processor.py              # DurableQueueProcessor: asyncio workers, pre-filter, rules, AI dispatch
├── webhook_server.py               # FastAPI server (:8000) for /health and /webhook ingestion + human takeover
├── ai_engine.py                    # 3-Tier Text AI Cascade (Gemini -> Groq -> OpenRouter), schema & sanitizer
├── ai_key_pool.py                  # Key rotation & rate-limit cooldown cache backed by vault + SQLite fallback
├── rule_engine.py                  # Keyword matching (=, Like, Start with, End with, Contains) & session match
├── rate_governor.py                # Per-account daily send cap check & delay/jitter pacing
├── vault.py                        # Windows Credential Manager / encrypted secret vault
├── waha_client.py                  # Pooled async/sync HTTP client talking to wa_web_engine (:3000)
├── waha_launcher.py                # Node.js subprocess supervisor, _lifecycle_lock, safe WMI orphan cleanup
│
├── wa_web_engine/                  # Embedded Node.js WhatsApp Web Gateway (:3000)
│   ├── server.js                   # Express API, whatsapp-web.js clients, non-blocking launch & listeners
│   ├── session_resilience.js       # LevelDB CRC repair, cold A/B backups, ResilientLocalAuth, Chrome args
│   ├── label_filter.js             # Case-insensitive O(1) ignored WhatsApp label & @lid/JID matcher
│   ├── package.json                # Dependencies (whatsapp-web.js ^1.34.7, express, cors, qrcode)
│   └── package-lock.json
│
├── ui/                             # PyQt6 Desktop UI
│   ├── sidebar.py                  # Navigation & graceful shutdown trigger (win.close())
│   ├── theme.py                    # Dark UI palette & stylesheets
│   ├── rule_editor.py              # Rule authoring & media attachment picker
│   ├── rule_table.py               # Rule list display & enable toggles
│   ├── pages/
│   │   ├── dashboard_page.py       # Queue metrics, throughput, engine status
│   │   ├── accounts_page.py        # Multi-account matrix, QR pairing, Open Web, Reload Tab
│   │   ├── rule_studio_page.py     # Rule management & account targeting
│   │   ├── ai_page.py              # AI Master/provider settings, slot checks, live sandbox
│   │   ├── unread_catchup_page.py  # Catch-Up Studio unread scanner & dispatcher
│   │   ├── contact_saver_page.py   # Label-based sequential contact saver & abort control
│   │   └── settings_page.py        # Cooldown, human takeover, daily cap, ignored labels/numbers
│   └── widgets/                    # Custom Qt widgets (toggle switches, prompt editor)
│   # Note: ui/top_bar.py, ai_settings_panel.py, governor_panel.py, qr_modal.py are unreferenced legacy files.
│
├── docs/
│   └── PRE_OVERHAUL_AUDIT_CONTEXT.md   # Pre-overhaul baseline & rollback instructions (tag backup/pre-overhaul-2026-12-02)
│
├── tests/                          # 76 automated tests across 14 test modules
│   ├── conftest.py
│   ├── test_ai_json_leak_prevention.py
│   ├── test_ai_settings_sync.py
│   ├── test_audit_optimizations.py
│   ├── test_audit_overhaul_phase1_to_5.py
│   ├── test_cannot_and_cooldown_fixes.py
│   ├── test_chat_hotpath_optimizations.py
│   ├── test_context_and_color_fixes.py
│   ├── test_durable_queue.py
│   ├── test_gemini_turn_sanitizer.py
│   ├── test_ignored_whatsapp_labels.py
│   ├── test_integration.py
│   ├── test_overhaul_cleanups.py
│   ├── test_rule_engine.py
│   └── test_session_resilience.py
│
├── requirements.txt
└── README.md
```

---

## SQLite Database Schema (`nexus_automata.db`, WAL Mode)

Every connection opens with `PRAGMA synchronous = NORMAL;` and `PRAGMA cache_size = -8000;`.

| Table Name | Purpose | Key Columns |
| :--- | :--- | :--- |
| `system_settings` | Application settings key-value store | `setting_key`, `setting_val` |
| `whatsapp_accounts` | Paired sessions & status state | `session_name`, `account_alias`, `phone_number`, `status`, `is_enabled` |
| `automated_rules` | Keyword rules & replies | `rule_name`, `matching_operator`, `keyword_payload`, `response_message`, `account_target`, `is_enabled` |
| `rule_attachments` | Media files bound to rules | `rule_id`, `file_name`, `local_file_path`, `mime_type`, `media_caption` |
| `inbound_queue` | Durable message ingestion queue | `message_id`, `chat_id`, `body`, `raw_payload`, `session_name`, `status` |
| `message_dedup` | Inbound message ID deduplication | `message_id`, `first_seen_at` |
| `send_log` | Per-account outbound send audit & daily cap | `chat_id`, `session_name`, `sent_at` |
| `cooldown_ledger` | Per-chat reply cooldown timestamps | `chat_id`, `last_replied_at` |
| `human_takeover_ledger` | Active Human VA pause expiry per chat | `chat_id`, `takeover_until` |
| `excluded_numbers` | Account-scoped automation blacklist | `phone_number`, `raw_input`, `label`, `account_target` |
| `lid_phone_mappings` | WhatsApp Multi-Device `@lid` $\leftrightarrow$ phone cache | `lid`, `phone_number`, `updated_at` |
| `ai_conversation_history` | Per-chat / per-session multi-turn context | `chat_id`, `session_name`, `role`, `content`, `created_at` |

### Key Gateway HTTP Endpoints (`wa_web_engine/server.js`, Port `3000`)
* **Health & Lifecycle**: `GET /health`, `POST /api/shutdown`
* **Sessions & Auth**: `GET /api/sessions`, `POST /api/sessions/enabled`, `POST /api/sessions/start`, `POST /api/sessions/repair`, `POST /api/sessions/reload`, `POST /api/sessions/logout`, `DELETE /api/sessions/:session`, `GET /api/qr`
* **Messaging & Sync**: `POST /api/sendText`, `POST /api/sendFile`, `GET /api/unread-messages`
* **Labels & Contacts**: `GET /api/ignored-labels`, `POST /api/ignored-labels`, `GET /api/labels`, `POST /api/labels/save-contacts`, `POST /api/labels/save-contacts/abort`

---

## Testing & Verification

```powershell
# Syntax checks (Node.js gateway)
node --check wa_web_engine/session_resilience.js
node --check wa_web_engine/server.js
node --check wa_web_engine/label_filter.js

# Full Python unit & integration suite (76 tests)
python -m pytest -v -p no:cacheprovider
```

---

## Quick Start

```powershell
# 1. Clone repository
git clone https://github.com/Daniyal-Rashid-00/whatsapp-automation-multi-account.git
cd whatsapp-automation-multi-account

# 2. Python environment
python -m venv venv
.\venv\Scripts\Activate.ps1
pip install -r requirements.txt

# 3. Node.js gateway dependencies
cd wa_web_engine
npm install
cd ..

# 4. Launch desktop application
python main.py
```

On startup:
1. SQLite WAL database initializes (`nexus_automata.db`).
2. FastAPI webhook gateway starts on `http://127.0.0.1:8000`.
3. `DurableQueueProcessor` starts with `4` concurrent async workers.
4. `wa_web_engine` (`server.js`) launches on `http://localhost:3000` and sequentially starts linked enabled sessions.

---

## Guide & Invariants for AI Auditors Reviewing This Repo

When auditing this codebase from GitHub, check against these design invariants:

1. **Preserve Browser Auth State**: Never modify or delete `wa_web_engine/sessions/session-*/Default/Local Storage` or `Default/IndexedDB` during normal startup cleanup. Only crash locks (`Singleton*`) and `Default/Sessions` tab-restore files may be cleaned pre-launch (`session_resilience.js`).
2. **Non-Blocking Launch & I/O**:
   * `wa_web_engine/server.js` must keep `/api/sessions/start` asynchronous (`sessionObj.launchPromise`) gated by `acquireLaunchSlot(90000)` so multi-account startup never stalls HTTP clients.
   * Cold backup logic in `wa_web_engine/session_resilience.js` must remain async (`fs.promises`) and respect `shouldRunPreLaunchColdBackup` throttling so mechanical HDDs are not saturated on restart bursts.
   * Python async loops (`webhook_server.py`, `queue_processor.py`, `rate_governor.py`, `ai_engine.py`) and Qt UI polls (`dashboard_page.py`, `accounts_page.py`, `sidebar.py`) must offload SQLite work off event/GUI loops.
3. **Single Hot-Path Listener & Zero-CDP Rule**: `wa_web_engine/server.js` uses a single `message_create` listener (not duplicate `message` + `message_create`) and avoids unnecessary blocking `msg.getChat()` / `msg.getContact()` CDP calls on normal message ingestion; ignored labels use the in-memory `label_filter.js` Sets.
4. **AI Turn Alternation & Safety Gate**: Keep `build_gemini_contents()` and `build_openai_messages()` strictly alternating (`user` $\rightarrow$ `model`/`assistant` $\rightarrow$ `user`), enforce structured JSON confidence gating (`>= 0.80`), and keep `ai_master_enabled` / `ai_fallback_enabled` synchronized.
5. **Pre-Overhaul Baseline**: See [docs/PRE_OVERHAUL_AUDIT_CONTEXT.md](docs/PRE_OVERHAUL_AUDIT_CONTEXT.md) for the `2026-12-02` baseline snapshot (`backup/pre-overhaul-2026-12-02`).
