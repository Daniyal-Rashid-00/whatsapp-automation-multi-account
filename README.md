# CyberSolu Auto — Multi-Account WhatsApp Automation & AI CRM Suite

<p align="center">
  <b>Enterprise-Grade Multi-Account WhatsApp Business CRM, AI Voice Note Transcriber, Rule Studio, Catch-Up Studio, and Automated Contact Saver.</b>
</p>

<p align="center">
  <a href="https://www.python.org/"><img src="https://img.shields.io/badge/Python-3.10%2B-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python 3.10+"/></a>
  <a href="https://nodejs.org/"><img src="https://img.shields.io/badge/Node.js-18%2B-339933?style=flat-square&logo=node.js&logoColor=white" alt="Node.js 18+"/></a>
  <a href="https://pypi.org/project/PyQt6/"><img src="https://img.shields.io/badge/UI-PyQt6%20Desktop-41CD52?style=flat-square&logo=qt&logoColor=white" alt="PyQt6"/></a>
  <a href="https://deepmind.google/technologies/gemini/"><img src="https://img.shields.io/badge/AI%20Engine-Gemini%203.5%20%7C%20OpenRouter%20%7C%20Groq-8E75B2?style=flat-square&logo=google&logoColor=white" alt="Gemini AI"/></a>
  <a href="https://www.sqlite.org/"><img src="https://img.shields.io/badge/Database-SQLite%20WAL-003B57?style=flat-square&logo=sqlite&logoColor=white" alt="SQLite"/></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-green.svg?style=flat-square" alt="License"/></a>
</p>

---

## 📌 Executive Summary & System Overview

**CyberSolu Auto** is a production-grade, local-first **WhatsApp Automation and Customer Support CRM** engineered for e-commerce stores, digital agencies, and customer support desks operating in Pakistan and South Asia.

It bridges **PyQt6 (Python)** on the desktop front end with an embedded **Node.js Puppeteer / WhatsApp Web Gateway (`whatsapp-web.js`)** on the back end, orchestrating multiple WhatsApp accounts simultaneously with:
* Real-time message ingestion via local FastAPI webhook (`http://127.0.0.1:8000/webhook`).
* SQLite Write-Ahead Logging (`WAL`) durable message queue with zero-polling event-driven dispatch.
* Multi-account keyword rule matching engine with account-specific isolation.
* 3-Tier Multi-Provider AI Cascade Engine (Google Gemini $\rightarrow$ OpenRouter $\rightarrow$ Groq Cloud) supporting Roman Urdu, standard Urdu, and English customer inquiries.
* Sub-second WhatsApp voice note transcription via Groq Whisper Large V3 with Gemini multimodal fallback.
* Catch-Up Studio to clear unread backlogs with multi-message thread context preservation.
* Automated contact saving and sequential order numbering directly inside WhatsApp Web.

---

## 🏗️ Technical Architecture & Message Flow

```mermaid
flowchart TD
    Customer["Customer Inbound (Text or Voice)"] --> WWeb["WhatsApp Web Engine (Puppeteer / Node.js :3001)"]
    WWeb -->|"HTTP POST /webhook (JSON + Audio Base64)"| FastAPI["FastAPI Ingestion Server (:8000)"]
    FastAPI -->|"Deduplicate & Persist (WAL Mode)"| DB[("SQLite DB (nexus_automata.db)")]
    DB --> Worker["Durable Queue Processor (Parallel Workers)"]
    
    Worker --> Prefilter{"Pre-Filter Check<br/>(Trivial Acks, Excluded Nos)"}
    Prefilter -->|"Drop / Ignore"| Ignored["Update Queue: Ignored"]
    Prefilter -->|"Proceed"| Takeover{"Human Takeover or<br/>Cooldown Active?"}
    
    Takeover -->|"Active"| Ignored
    Takeover -->|"Clear"| RuleMatch{"Static Rule Match?"}
    
    RuleMatch -->|"Match Found"| RateGov["Send-Rate Governor & Anti-Repetition"]
    RuleMatch -->|"No Match"| AICheck{"AI Master Switch ON?"}
    
    AICheck -->|"OFF"| Ignored
    AICheck -->|"ON"| Cascade["3-Tier AI Engine Cascade"]
    
    subgraph CascadeEngine["3-Tier AI Cascade & Voice Pipeline"]
        Cascade --> Whisper["Groq Whisper Large V3 (Voice Transcription)"]
        Whisper --> Tier1["Tier 1: Google Gemini (3 Slots, Alternating Turns)"]
        Tier1 -->|"Failover"| Tier2["Tier 2: OpenRouter (Llama 3.3 70B / DeepSeek)"]
        Tier2 -->|"Failover"| Tier3["Tier 3: Groq Cloud (Llama 3.3 70B Versatile)"]
    end
    
    CascadeEngine --> AntiRepeat{"Recently Sent<br/>Same Reply?"}
    AntiRepeat -->|"Duplicate"| Ignored
    AntiRepeat -->|"Unique"| RateGov
    
    RateGov -->|"POST /api/sendText"| WWeb
    WWeb --> Sent["Customer Receives WhatsApp Reply"]
    Sent --> Mem["Record Reply Timestamp & Save Context Turn"]
```

---

## ⚡ Core Capabilities & Subsystems

### 1. Multi-Account WhatsApp Orchestration
* Run independent sessions simultaneously (e.g. `account_gc` and `account_hg`) in isolated Chromium profiles.
* Staggered startup (6-second delay) eliminates disk I/O and CPU contention during IndexedDB initialization.
* Automated multi-device session restoration with zero token loss across app restarts.

### 2. 3-Tier Multi-Provider AI Cascade Engine
* **Tier 1 — Google Gemini**: 3 API key slots with round-robin rotation, using `gemini-3.5-flash-lite` for ultra-fast text replies and `gemini-3.5-flash` for audio fallback.
* **Tier 2 — OpenRouter**: Failover slot utilizing open-source LLMs (`llama-3.3-70b-instruct` / `deepseek-chat`).
* **Tier 3 — Groq Cloud**: Sub-second failover slot running `llama-3.3-70b-versatile` / `openai/gpt-oss-20b`.
* **Voice Notes Pipeline**: Incoming `.ogg`/`.opus` voice notes are transcribed in ~0.3s via Groq Whisper Large V3 before reaching the prompt engine.
* **Strict Role Turn Sanitizer**: Implements `build_gemini_contents()` to guarantee Gemini-compliant alternating turns (`user` $\rightarrow$ `model` $\rightarrow$ `user`), merging consecutive user turns and stripping leading model turns to avoid `HTTP 400 Bad Request`.
* **Decoupled Key Cooldowns**: Payload format errors (`HTTP 400`) are logged as warnings and do **not** ban API keys; only actual authentication failures (`401`/`403`) trigger cooldown bans.

### 3. Rule Studio (Keyword Matching Engine)
* Operators supported: `Exact`, `Contains`, `StartsWith`, `EndsWith`, `Regex`, and SQL-like wildcards (`%` and `_`).
* Account isolation: Rules can target `ALL` accounts or be constrained to a single specific session.
* Priority scoring: Exact match (100) > StartsWith (80) > EndsWith (60) > Contains (40).
* In-memory rules cache: Rules are cached in RAM with a 3-second TTL to eliminate repeated disk reads during conversation bursts.

### 4. Catch-Up Studio (Unread Queue Recovery)
* Recovers unread messages that accumulated while offline or overnight.
* **Multi-Message Thread Aggregation**: Gathers all unread customer messages in a thread and joins them chronologically (`"LED frame price? | aur delivery charges?"`), ensuring full context is preserved for both rules and AI generation.
* Complete exclusion of archived chats to protect historical order records.

### 5. Contact Saver & Sequential Order ID Numbering
* Ingests customer chats under specific WhatsApp labels.
* Numbers contacts sequentially starting from custom order baselines (e.g. `#2250`, `#2251`).
* Updates the WhatsApp address book directly inside the WhatsApp Web DOM.

### 6. Anti-Ban Safety Governor, Anti-Repetition & Human Takeover
* **Send-Rate Governor**: Enforces minimum delay (0.5s default), randomized human-like jitter, and daily caps.
* **Dual LID/@c.us Anti-Repetition**: Tracks recent replies across both `@lid` and phone `@c.us` identities. Drops identical responses if sent to the same customer within 15 minutes.
* **Human VA Takeover**: When a human representative replies to a chat from their phone or web, bot automation for that customer is automatically paused for a configurable duration (default: 5 minutes).

---

## 🛠️ Key Modules & Directory Structure

```
whatsapp_auto/
├── main.py                     # App entry point, background threads, Qt app lifecycle & clean exit hooks
├── main_window.py              # PyQt6 Main Window with navigation sidebar & unified control tabs
├── database.py                 # SQLite schema, WAL mode initialization, connection PRAGMAs, CRUD queries
├── queue_processor.py          # DurableQueueProcessor: parallel workers, rate limit checks, rules matching
├── webhook_server.py           # FastAPI server receiving webhooks from Node.js engine (:8000)
├── ai_engine.py                # 3-Tier AI Cascade (Gemini, OpenRouter, Groq), Groq Whisper, turn sanitizer
├── ai_key_pool.py              # In-memory API key rotation pool with rate-limit cooldown tracking
├── rule_engine.py              # Rule matching logic (Exact, Contains, StartsWith, EndsWith, Wildcards)
├── rate_governor.py            # Token-bucket rate limiter, jitter injector, and daily send caps
├── vault.py                    # OS Keychain / local credential encryption vault
├── waha_client.py              # Python HTTP client communicating with wa_web_engine (:3001)
├── waha_launcher.py            # Node.js process supervisor, Windows priority class & WMI process cleanup
│
├── wa_web_engine/              # Embedded Node.js WhatsApp Web Gateway (Port 3001)
│   ├── server.js               # Express API, LocalAuth, Puppeteer Chromium controller, CDP optimizations
│   ├── package.json            # Node dependencies (whatsapp-web.js, express, puppeteer, qrcode)
│   └── sessions/               # Persistent browser profiles (IndexedDB & Local Storage credentials)
│
├── ui/                         # PyQt6 Desktop UI components
│   ├── pages/
│   │   ├── dashboard_page.py       # Live queue stats, throughput graph, system health
│   │   ├── accounts_page.py        # WhatsApp multi-session manager & QR code modal
│   │   ├── rule_studio_page.py     # Rule editor, attachment binder, account target selector
│   │   ├── ai_page.py              # AI Master toggle, model configuration, live prompt sandbox
│   │   ├── unread_catchup_page.py  # Catch-Up Studio unread queue scanner & bulk reply
│   │   ├── contact_saver_page.py   # Label reader & sequential contact order numbering
│   │   └── settings_page.py        # Cooldown, human takeover, rate governor, PostEx tracking
│   ├── widgets/                    # Reusable custom Qt widgets (toggles, status pills, tables)
│   ├── ai_settings_panel.py        # AI fallback settings & credential vault inputs
│   └── theme.py                    # Cyberpunk dark theme stylesheets & palette definitions
│
├── tests/                      # Automated pytest test suite (31 tests)
│   ├── conftest.py
│   ├── test_ai_settings_sync.py           # Verifies AI master/fallback switch synchronization
│   ├── test_audit_optimizations.py        # Pre-filter checks, session targeting, temp/guideline tests
│   ├── test_cannot_and_cooldown_fixes.py  # Anti-repetition, CANNOT filtering, LID/@c.us dual tracking
│   ├── test_chat_hotpath_optimizations.py # SQLite memory PRAGMAs, rules in-memory caching
│   ├── test_durable_queue.py              # Deduplication, persistence, and worker state machines
│   ├── test_gemini_turn_sanitizer.py      # Gemini alternating turns & HTTP 400 key cooldown behavior
│   ├── test_integration.py                # End-to-end webhook ingestion to rule response
│   └── test_rule_engine.py                # Rule matching operators & account isolation
│
├── requirements.txt            # Python dependencies (PyQt6, FastAPI, uvicorn, httpx, pytest, etc.)
└── README.md                   # System documentation and audit context guide
```

---

## 🔒 Session Persistence & Security Notice

> [!IMPORTANT]
> **Zero Risk of Session Invalidation or Auto-Logout:**
> - WhatsApp authentication credentials, paired tokens, and multi-device states reside in:
>   `wa_web_engine/sessions/session-*/Default/Local Storage` and `Default/IndexedDB`.
> - **These directories are never deleted, overwritten, or modified by any cleanup routine.**
> - The startup cleanup routine only prunes disposable crash locks (`SingletonLock`, `SingletonCookie`, `Default/Sessions` tab restore, and `Crashpad/reports`) so Chromium launches cleanly after sudden power losses or system reboots.

---

## 🚀 Performance & Hardening Implementations

The codebase has undergone deep profiling and optimization to eliminate PC lag, startup delays, and chat CPU spikes:

1. **Meta Anti-Bot CPU Loop Bypass**:
   Chromium launches with `--disable-blink-features=AutomationControlled` to suppress `navigator.webdriver`. This prevents Meta's internal anti-bot scripts from entering an infinite diagnostic spin-loop (which previously pegged CPU at 90–100%).
2. **Foreground Priority & Bounded Concurrency**:
   Node.js and headful Chromium instances run under standard detachment flags at normal priority to guarantee foreground typing/chatting responsiveness on 4-thread CPUs. Background durable queue processing is bounded to 2 concurrent workers to prevent CPU starvation.
3. **Radeon R7 GPU Compositing Acceleration**:
   Removed software rasterization flags (`--disable-gpu`, `--disable-accelerated-2d-canvas`, `--no-zygote`) so visible Chromium GUI windows offload window compositing, text rendering, and scrolling to the Radeon R7 GPU, eliminating CPU spikes during active chatting. Supports driver-safe fallback `WA_DISABLE_GPU_RASTER=1`.
4. **12-Second Mechanical HDD Session Stagger**:
   Auto-restoration of multiple WhatsApp sessions on 7200 RPM HDDs is sequentially staggered by 12 seconds in both `wa_web_engine/server.js` and `main.py`, eliminating disk head thrashing and frozen system startups.
5. **Single Message Listener on Engine**:
   Removed duplicate `client.on('message')` listener in `wa_web_engine/server.js`, keeping only `client.on('message_create')` (which captures 100% of inbound and outbound messages). This eliminated double-handling and halved the event loop load.
6. **In-Memory Archived Chats & Zero-CDP Contact Caching**:
   Replaced hot-path `await msg.getChat()` calls with an in-memory `archivedChats` Set. Contact push names are read directly from `msg.notifyName` or `msg._data`, completely eliminating blocking Chrome DevTools Protocol (`CDP`) evaluates on the hot message path.
7. **Negative LID Caching & FIFO Eviction**:
   LIDs that cannot be resolved to phone numbers are cached as `UNRESOLVED` in `lidToPhoneCache` (capped at 5,000 entries with FIFO eviction), preventing repeated Puppeteer evaluates on every turn of a conversation.
8. **Mid-Shift Tab Reloading (Free RAM)**:
   Added `POST /api/sessions/reload` and a desktop UI **"Reload Tab"** button to allow clearing WhatsApp Web's internal in-page JavaScript heap during 6–8 hour shifts without logging out or closing the browser.
9. **Confidence-Gated Structured JSON AI Output**:
   AI prompt engine requests structured JSON with a Pakistani e-commerce few-shot grounding block in Roman Urdu. Enforces a strict code-level gate requiring `confidence >= 0.80` and `should_reply: true`, guaranteeing silence on parcel tracking, bargaining, or out-of-scope inquiries.
10. **Groq Cloud Tier 2 Failover & Turn Sanitizer**:
    Groq Cloud (`llama-3.3-70b-versatile`) is elevated to Tier 2 failover (sub-second latency) with `build_openai_messages` turn sanitization (dropping leading assistant turns and merging consecutive user turns) and connection-pooled `httpx.AsyncClient`.
11. **Base64 Audio Pruning from SQLite**:
    Queue status transitions to `done`, `ignored`, or `failed` automatically strip heavy `mediaData` base64 audio strings from SQLite `inbound_queue`, preventing multi-megabyte database bloating on mechanical HDDs.
12. **SQLite In-Memory PRAGMAs & Rules Caching**:
    All database connections execute `PRAGMA synchronous = NORMAL;` and `PRAGMA cache_size = -8000;` (8MB memory cache). The queue processor caches rules in RAM with a 3-second TTL.
13. **Clean Exit & Orphaned Process Elimination**:
    `main.py` connects `app.aboutToQuit` to `WAHALauncher.stop_waha_engine(port=port)`. An improved WMI process filter terminates any orphaned Node/Chrome processes targeting `*wa_web_engine*` or `*sessions*session-*` on exit.

---

## 🗄️ Database Schema & Key Settings

All system data is stored in `nexus_automata.db` (SQLite WAL mode):

| Table Name | Description | Key Columns |
| :--- | :--- | :--- |
| `system_settings` | Key-value application configuration | `setting_key`, `setting_val` |
| `whatsapp_accounts` | Connected sessions and phone states | `session_name`, `account_alias`, `phone_number`, `status`, `is_enabled` |
| `auto_reply_rules` | Keyword rules and automated replies | `rule_name`, `keyword`, `operator`, `response_message`, `account_target`, `is_enabled` |
| `message_queue` | Inbound durable processing queue | `message_id`, `chat_id`, `sender_phone`, `body`, `status`, `session_name` |
| `ai_conversation_history` | Multi-turn conversation context | `chat_id`, `session_name`, `role`, `content`, `created_at` |
| `excluded_numbers` | Ignored / Do Not Automate blacklist | `phone_number`, `session_name`, `reason` |
| `postex_order_cache` | PostEx parcel tracking cache | `tracking_number`, `status`, `last_checked` |

### Critical Configuration Keys (`system_settings`)

* `ai_master_enabled` / `ai_fallback_enabled`: Unified AI master toggle (`1` = ON, `0` = OFF).
* `ai_operating_mode`: `hybrid` (Rules first, AI fallback) or `ai_only` (Rules bypassed).
* `ai_context_enabled`: Injects multi-turn dialogue memory into AI prompts (`1` = ON).
* `ai_context_max_pairs`: Number of conversation turn pairs retained (default: `3`).
* `cooldown_seconds`: Cooldown duration to prevent duplicate replies to a customer (default: `60`).
* `human_takeover_enabled`: Pauses automation when a human agent replies (default: `0` or `1`).
* `waha_url`: WhatsApp Web Gateway URL (default: `http://localhost:3001`).

---

## 🧪 Testing & Quality Assurance

The test suite contains **37 comprehensive unit and integration tests** covering all pipelines:

```powershell
# Run the entire automated test suite
pytest -v
```

### Test Breakdown
* `test_ai_settings_sync.py`: Verifies logical `or` unification of master and fallback AI switches, and Windows foreground process flags.
* `test_audit_overhaul_phase1_to_5.py`: Verifies `List` typing import, confidence-gated JSON parsing, OpenAI turn sanitizer, LID fallback extraction, SQLite secret cleanup, and in-memory key pool caching.
* `test_audit_optimizations.py`: Verifies account-specific rule targeting, session normalization, pre-filter accuracy, and stale record pruning.
* `test_cannot_and_cooldown_fixes.py`: Verifies `CANNOT` rejection token sanitization, anti-repetition cooldown, and dual LID/@c.us tracking.
* `test_chat_hotpath_optimizations.py`: Verifies per-connection SQLite memory PRAGMAs and in-memory rule caching under rapid calls.
* `test_durable_queue.py`: Verifies queue deduplication, status transitions (`pending` $\rightarrow$ `processing` $\rightarrow$ `done`), and failure handling.
* `test_gemini_turn_sanitizer.py`: Verifies role alternation (`user` $\rightarrow$ `model` $\rightarrow$ `user`), consecutive turn merging, leading model turn stripping, and confirms `HTTP 400` does not ban API keys while `401` does.
* `test_integration.py`: Verifies end-to-end webhook ingestion, queue storage, and rule engine dispatch.
* `test_rule_engine.py`: Verifies all operators (`Exact`, `Contains`, `StartsWith`, `EndsWith`, wildcards) and account isolation.

---

## 💻 Quick Start & Deployment Guide

### Prerequisites
1. **Python**: 3.10, 3.11, or 3.12 (Python 3.14 compatible).
2. **Node.js**: 18.x or 20.x LTS.
3. **OS**: Windows 10 / Windows 11 (tested), Linux, or macOS.

### Installation & Launch

```powershell
# 1. Clone repository
git clone https://github.com/Daniyal-Rashid-00/whatsapp-automation-multi-account.git
cd whatsapp-automation-multi-account

# 2. Set up Python virtual environment
python -m venv venv
.\venv\Scripts\Activate.ps1
pip install -r requirements.txt

# 3. Launch application
python main.py
```

Upon launching:
* The embedded Node.js WhatsApp engine (`wa_web_engine`) launches on port 3001.
* The local FastAPI webhook server launches on port 8000.
* The durable queue processor background thread starts with 4 parallel workers.
* The PyQt6 desktop GUI opens.
* Navigate to **WhatsApp Accounts** to pair your WhatsApp numbers via QR code.

---

## 🤖 Instructions for AI Agents Auditing This Codebase

When auditing, analyzing, or making modifications to this codebase:
1. **Preserve Session Data**: Never delete, overwrite, or touch `wa_web_engine/sessions/*/Default/Local Storage` or `IndexedDB`.
2. **Respect AI Turn Schema**: Always maintain strict `user` $\rightarrow$ `model` $\rightarrow$ `user` alternating turns when modifying `ai_engine.py`. Never construct arrays where two consecutive turns share the same role.
3. **Keep Hot Paths Free of CDP Calls**: In `wa_web_engine/server.js`, never call `msg.getChat()` or `msg.getContact()` on the hot message path. Use in-memory Sets and cached properties.
4. **Synchronize Dual AI Switches**: Always ensure `ai_master_enabled` and `ai_fallback_enabled` are read and written together when modifying AI toggle controls.
5. **Verify All Tests**: Always run `pytest -v` to ensure all 31 unit tests pass before committing changes.
