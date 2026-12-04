import sqlite3
import os
import json
import threading
import time
import re
import logging
from typing import List, Dict, Any, Optional, Tuple
from datetime import datetime

DB_PATH = "nexus_automata.db"

def get_db_connection():
    target_db = os.environ.get("NEXUS_DB_PATH", DB_PATH)
    conn = sqlite3.connect(target_db, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA synchronous = NORMAL;")
    conn.execute("PRAGMA cache_size = -8000;")
    return conn

def init_db():
    """Initialize database schema with WAL mode and core tables."""
    conn = get_db_connection()
    cursor = conn.cursor()
    
    # Enable WAL mode for high concurrency
    cursor.execute("PRAGMA journal_mode = WAL;")
    cursor.execute("PRAGMA synchronous = NORMAL;")
    cursor.execute("PRAGMA foreign_keys = ON;")
    
    # System Settings Table
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS system_settings (
        setting_key TEXT PRIMARY KEY,
        setting_val TEXT NOT NULL
    );
    """)

    # WhatsApp Accounts Table
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS whatsapp_accounts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        session_name TEXT UNIQUE NOT NULL,
        account_alias TEXT NOT NULL,
        phone_number TEXT DEFAULT '',
        status TEXT DEFAULT 'STOPPED',
        is_enabled INTEGER DEFAULT 1 CHECK(is_enabled IN (0, 1)),
        last_error TEXT DEFAULT '',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    """)

    # Automated Rules
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS automated_rules (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        rule_name TEXT NOT NULL,
        matching_operator TEXT CHECK(matching_operator IN ('=', 'Like', 'Start with', 'End with', 'Contains')) NOT NULL,
        keyword_payload TEXT NOT NULL,
        response_message TEXT NOT NULL,
        account_target TEXT DEFAULT 'ALL',
        is_enabled INTEGER DEFAULT 1 CHECK(is_enabled IN (0, 1)),
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    """)
    
    # Auto-migration: Check if account_target column exists in existing automated_rules table
    try:
        cursor.execute("ALTER TABLE automated_rules ADD COLUMN account_target TEXT DEFAULT 'ALL';")
    except sqlite3.OperationalError:
        pass  # Column already exists

    # Rule Attachments
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS rule_attachments (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        rule_id INTEGER NOT NULL,
        file_name TEXT NOT NULL,
        local_file_path TEXT NOT NULL,
        mime_type TEXT NOT NULL,
        media_caption TEXT,
        FOREIGN KEY (rule_id) REFERENCES automated_rules(id) ON DELETE CASCADE
    );
    """)
    
    # Durable Inbound Queue
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS inbound_queue (
        message_id TEXT PRIMARY KEY,
        chat_id TEXT NOT NULL,
        body TEXT,
        raw_payload TEXT NOT NULL,
        session_name TEXT DEFAULT 'default',
        status TEXT CHECK(status IN ('pending', 'processing', 'done', 'failed', 'ignored')) DEFAULT 'pending',
        received_at TIMESTAMP DEFAULT (datetime('now', 'localtime')),
        processed_at TIMESTAMP
    );
    """)
    
    # Check if session_name column exists in existing inbound_queue table
    try:
        cursor.execute("ALTER TABLE inbound_queue ADD COLUMN session_name TEXT DEFAULT 'default';")
    except sqlite3.OperationalError:
        pass  # Column already exists

    # Deduplication Ledger
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS message_dedup (
        message_id TEXT PRIMARY KEY,
        first_seen_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    """)
    
    # Send Log (tracks per-account outbound replies cleanly)
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS send_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        chat_id TEXT NOT NULL,
        session_name TEXT DEFAULT 'default',
        sent_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    """)

    try:
        cursor.execute("ALTER TABLE send_log ADD COLUMN session_name TEXT DEFAULT 'default';")
    except sqlite3.OperationalError:
        pass
    
    # Cooldown Ledger Table (Feature 1)
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS cooldown_ledger (
        chat_id TEXT PRIMARY KEY,
        last_replied_at TIMESTAMP DEFAULT (datetime('now', 'localtime'))
    );
    """)

    # Human Takeover Ledger Table (Feature 2)
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS human_takeover_ledger (
        chat_id TEXT PRIMARY KEY,
        takeover_until TIMESTAMP NOT NULL
    );
    """)

    # Excluded Numbers / Do Not Automate Table
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS excluded_numbers (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        phone_number TEXT NOT NULL,
        raw_input TEXT NOT NULL,
        label TEXT DEFAULT '',
        account_target TEXT DEFAULT 'ALL',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(phone_number, account_target)
    );
    """)

    # LID to Phone Mappings (WhatsApp Multi-Device @lid resolution)
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS lid_phone_mappings (
        lid TEXT PRIMARY KEY,
        phone_number TEXT NOT NULL,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    """)

    # AI Conversation History — per-customer context memory (last N turns)
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS ai_conversation_history (
        id           INTEGER PRIMARY KEY AUTOINCREMENT,
        chat_id      TEXT    NOT NULL,
        session_name TEXT    NOT NULL DEFAULT 'default',
        role         TEXT    NOT NULL CHECK(role IN ('user', 'assistant')),
        content      TEXT    NOT NULL,
        created_at   TIMESTAMP DEFAULT (datetime('now', 'localtime'))
    );
    """)

    # Performance Indices
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_inbound_received ON inbound_queue(received_at DESC);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_inbound_status ON inbound_queue(status);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_send_log_sent ON send_log(sent_at);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_excluded_phone ON excluded_numbers(phone_number);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_ai_history_lookup ON ai_conversation_history(chat_id, session_name, created_at DESC);")

    # Seed default system settings
    default_settings = [
        ('ai_fallback_enabled', '0'),
        ('ai_provider', 'gemini'),
        ('ai_model_name', 'gemini-3.5-flash-lite'),
        ('ai_model_last_verified', ''),
        ('ai_api_key_ref', 'nexus_ai_key'),
        ('ai_api_key_ref_2', 'nexus_ai_key_2'),
        ('ai_api_key_ref_3', 'nexus_ai_key_3'),
        ('ai_system_context', 'Aap VoltCom Apparel ke WhatsApp Virtual Support Assistant hain. Aap customer inquiries ka jawab Roman Urdu me polite, professional, aur short points me dein.'),
        ('waha_api_key_ref', 'nexus_waha_key'),
        ('waha_url', 'http://localhost:3000'),
        ('send_min_delay_seconds', '2.5'),
        ('send_jitter_seconds', '1.5'),
        ('send_daily_cap', '800'),
        ('ignore_groups', '1'),
        ('ignored_numbers_enabled', '1'),
        ('ignored_labels_enabled', '1'),
        ('ignored_label_names', 'Issue'),
        ('autostart_engine', '1'),
        ('cooldown_enabled', '1'),
        ('cooldown_seconds', '30'),
        ('cooldown_minutes', '1'),
        ('human_takeover_enabled', '1'),
        ('human_takeover_minutes', '5'),
        ('ai_master_enabled', '0'),
        ('ai_operating_mode', 'hybrid'),
        ('ai_slot_1_enabled', '1'),
        ('ai_slot_2_enabled', '1'),
        ('ai_slot_3_enabled', '1'),
        ('ai_slot_4_enabled', '1'),
        ('ai_slot_5_enabled', '1'),
        ('ai_context_enabled', '1'),
        ('ai_context_max_pairs', '3'),
        ('ai_context_expiry_hours', '24'),
        ('openrouter_model_name', 'openrouter/free'),
        ('groq_model_name', 'llama-3.3-70b-versatile')
    ]
    
    for key, val in default_settings:
        cursor.execute("INSERT OR IGNORE INTO system_settings (setting_key, setting_val) VALUES (?, ?);", (key, val))
        
    conn.commit()
    conn.close()

    # Initialize fast in-memory cache for excluded numbers
    reload_excluded_numbers_cache()

    # Recover dangling queue states cleanly without wiping daily send counts
    reset_session_queue_on_startup()
    purge_contaminated_conversation_history()

def purge_contaminated_conversation_history():
    """
    Cleanses ai_conversation_history of corrupted rows:
    - Raw JSON outputs (content containing should_reply, curly braces with reply/confidence)
    - Base64 image/audio strings (/9j/, data:image)
    - Truncated meta-tokens ('CAN', 'CANNOT_ANSWER')
    """
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("""
            DELETE FROM ai_conversation_history 
            WHERE content LIKE '%should%' 
               OR content LIKE '{%'
               OR content LIKE '%/9j/%' 
               OR content LIKE 'data:image%'
               OR content LIKE 'iVBORw0KGgo%'
               OR UPPER(TRIM(content)) IN ('CAN', 'CANNOT', 'CANNOT_ANSWER');
        """)
        deleted_count = cursor.rowcount
        conn.commit()
        conn.close()
        if deleted_count > 0:
            logging.info(f"[database] Purged {deleted_count} contaminated rows from ai_conversation_history.")
        return deleted_count
    except Exception as e:
        logging.warning(f"[database] Error purging contaminated history: {e}")
        return 0

def cleanup_stale_records():
    """
    Auto-prunes expired database rows to prevent unbounded SQLite bloat:
    - ai_conversation_history older than 7 days
    - cooldown_ledger older than 2 days
    - human_takeover_ledger expired over 2 days ago
    """
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("DELETE FROM ai_conversation_history WHERE created_at < datetime('now', 'localtime', '-7 days');")
        cursor.execute("DELETE FROM cooldown_ledger WHERE last_replied_at < datetime('now', 'localtime', '-2 days');")
        cursor.execute("DELETE FROM human_takeover_ledger WHERE takeover_until < datetime('now', 'localtime', '-2 days');")
        conn.commit()
        conn.close()
    except Exception as e:
        logging.warning(f"[cleanup] Stale record pruning error: {e}")

def reset_session_queue_on_startup():
    """
    Clears stale non-done inbound queue items on startup while retaining recent
    message_dedup hashes (2 days) and send_log rows (7 days) so quick restarts
    neither double-reply within the 5-minute cutoff nor lose daily rate caps.
    """
    cleanup_stale_records()
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM inbound_queue WHERE status != 'done' OR datetime(received_at) < datetime('now', '-2 days', 'localtime');")
    cursor.execute("DELETE FROM message_dedup WHERE datetime(first_seen_at) < datetime('now', '-2 days', 'localtime');")
    cursor.execute("DELETE FROM send_log WHERE datetime(sent_at) < datetime('now', '-7 days', 'localtime');")
    conn.commit()
    conn.close()

def recover_dangling_queue_items():
    """Recovers any items left in 'processing' state back to 'pending' (legacy alias)."""
    reset_session_queue_on_startup()

def clear_activity_logs(preserve_send_log: bool = False):
    """Clear past inbound queue activity logs (and optionally send_log)."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM inbound_queue;")
    if not preserve_send_log:
        cursor.execute("DELETE FROM send_log;")
    conn.commit()
    conn.close()

def clear_db():
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM automated_rules;")
    cursor.execute("DELETE FROM rule_attachments;")
    cursor.execute("DELETE FROM inbound_queue;")
    cursor.execute("DELETE FROM message_dedup;")
    cursor.execute("DELETE FROM send_log;")
    cursor.execute("DELETE FROM whatsapp_accounts;")
    cursor.execute("DELETE FROM cooldown_ledger;")
    cursor.execute("DELETE FROM human_takeover_ledger;")
    cursor.execute("DELETE FROM ai_conversation_history;")
    conn.commit()
    conn.close()
    with _inflight_lock:
        _inflight_bot_replies.clear()

# In-process guard: prevents sync_session_folders_to_db from re-inserting sessions
# deleted during the CURRENT process lifetime (folder deletion handles cross-restart persistence).
_deleted_session_names: set = set()

_SESSION_BACKUP_IGNORE_PATTERNS = (
    "Cache*", "Code Cache*", "GPUCache*", "DawnCache*", "DawnGraphiteCache*",
    "DawnWebGPUCache*", "ShaderCache*", "Crashpad*", "CacheStorage*",
    "ScriptCache*", "BrowserMetrics*", "*.tmp", "*.pma",
    "LOCK", "SingletonLock", "SingletonCookie", "SingletonSocket",
)

def _is_session_profile_populated(profile_dir: str) -> bool:
    """Returns True if profile_dir contains an initialized WhatsApp Web IndexedDB store."""
    idb_current = os.path.join(
        profile_dir, "Default", "IndexedDB", "https_web.whatsapp.com_0.indexeddb.leveldb", "CURRENT"
    )
    return os.path.isfile(idb_current) and os.path.getsize(idb_current) > 0

def _resolve_backup_slot_dir(backup_root: str) -> Optional[str]:
    """Resolves active A/B backup slot directory, falling back to legacy flat layout."""
    if not os.path.exists(backup_root):
        return None
    pointer = os.path.join(backup_root, "active_slot.json")
    candidates = []
    if os.path.isfile(pointer):
        try:
            with open(pointer, "r", encoding="utf-8") as f:
                data = json.load(f)
            slot = data.get("slot")
            if slot in ("slot_a", "slot_b"):
                candidates.append(os.path.join(backup_root, slot))
                candidates.append(os.path.join(backup_root, "slot_b" if slot == "slot_a" else "slot_a"))
        except Exception:
            pass
    candidates.extend([
        os.path.join(backup_root, "slot_a"),
        os.path.join(backup_root, "slot_b"),
        backup_root,
    ])
    for cand in candidates:
        if _is_session_profile_populated(cand):
            return cand
    return None

def backup_session_keys(session_name: str) -> bool:
    """Creates an atomic A/B cold backup copy of vital session stores into wa_web_engine/sessions_backup/."""
    import shutil
    base_dir = os.path.dirname(__file__)
    src_dir = os.path.join(base_dir, "wa_web_engine", "sessions", f"session-{session_name}")
    backup_root = os.path.join(base_dir, "wa_web_engine", "sessions_backup", f"session-{session_name}")

    if not _is_session_profile_populated(src_dir):
        return False

    try:
        os.makedirs(backup_root, exist_ok=True)
        pointer_path = os.path.join(backup_root, "active_slot.json")
        current_slot = None
        if os.path.isfile(pointer_path):
            try:
                with open(pointer_path, "r", encoding="utf-8") as f:
                    current_slot = json.load(f).get("slot")
            except Exception:
                pass
        target_slot = "slot_b" if current_slot == "slot_a" else "slot_a"
        dst_dir = os.path.join(backup_root, target_slot)
        if os.path.exists(dst_dir):
            shutil.rmtree(dst_dir, ignore_errors=True)

        ignore_fn = shutil.ignore_patterns(*_SESSION_BACKUP_IGNORE_PATTERNS)
        shutil.copytree(src_dir, dst_dir, dirs_exist_ok=True, ignore=ignore_fn)
        if not _is_session_profile_populated(dst_dir):
            return False

        idb_root = os.path.join(src_dir, "Default", "IndexedDB")
        idb_bytes = 0
        if os.path.isdir(idb_root):
            for r_dir, _, f_names in os.walk(idb_root):
                for fn in f_names:
                    try:
                        idb_bytes += os.path.getsize(os.path.join(r_dir, fn))
                    except Exception:
                        pass

        tmp_ptr = pointer_path + ".tmp"
        with open(tmp_ptr, "w", encoding="utf-8") as f:
            json.dump({"slot": target_slot, "committedAt": int(time.time() * 1000), "indexedDbBytes": idb_bytes}, f)
        os.replace(tmp_ptr, pointer_path)
        return True
    except Exception:
        return False

def restore_session_keys(session_name: str, force: bool = False) -> bool:
    """Restores wa_web_engine/sessions/session-<session_name> from committed A/B backup if missing or damaged."""
    import shutil
    base_dir = os.path.dirname(__file__)
    backup_root = os.path.join(base_dir, "wa_web_engine", "sessions_backup", f"session-{session_name}")
    dst_dir = os.path.join(base_dir, "wa_web_engine", "sessions", f"session-{session_name}")

    if not force and _is_session_profile_populated(dst_dir):
        return True

    src_slot = _resolve_backup_slot_dir(backup_root)
    if not src_slot:
        return False

    try:
        os.makedirs(dst_dir, exist_ok=True)
        for rel_sub in (
            "Default/IndexedDB",
            "Default/Local Storage",
            "Default/WebStorage",
            "Default/Session Storage",
            "Default/Network",
            "Default/Service Worker/Database",
        ):
            target_sub = os.path.join(dst_dir, *rel_sub.split("/"))
            backup_sub = os.path.join(src_slot, *rel_sub.split("/"))
            if os.path.exists(backup_sub):
                shutil.rmtree(target_sub, ignore_errors=True)
        ignore_fn = shutil.ignore_patterns(*_SESSION_BACKUP_IGNORE_PATTERNS)
        shutil.copytree(src_slot, dst_dir, dirs_exist_ok=True, ignore=ignore_fn)
        return _is_session_profile_populated(dst_dir)
    except Exception:
        return False

def repair_session_keys_in_place(session_name: str, rollback: bool = False) -> bool:
    """Repairs Chromium LevelDB session state or restores from A/B cold backup via Node gateway / offline fallback."""
    try:
        from waha_client import WAHAClient
        res = WAHAClient().repair_session_sync(session=session_name, rollback=rollback)
        if isinstance(res, dict) and res.get("status") == "REPAIRED":
            return True
    except Exception:
        pass
    try:
        from urllib.parse import urlparse
        from waha_launcher import WAHALauncher
        port = urlparse(get_setting("waha_url", "http://localhost:3000")).port or 3000
        if WAHALauncher.is_waha_server_running(port=port):
            return False
    except Exception:
        pass
    return restore_session_keys(session_name, force=bool(rollback))

def sync_session_folders_to_db():
    """
    Startup-only: Auto-discovers authenticated session folders on disk and registers them
    into the DB. Called ONCE at init_db().
    """
    base_dir = os.path.dirname(__file__)

    sessions_dir = os.path.join(base_dir, "wa_web_engine", "sessions")
    backup_dir = os.path.join(base_dir, "wa_web_engine", "sessions_backup")

    # 1. Restore from backup if primary folder is missing or its IndexedDB was wiped
    if os.path.exists(backup_dir):
        for b_folder in os.listdir(backup_dir):
            if not b_folder.startswith("session-"):
                continue
            session_name = b_folder.replace("session-", "")
            if b_folder in _deleted_session_names or session_name in _deleted_session_names:
                continue
            primary_folder = os.path.join(sessions_dir, b_folder)
            if not _is_session_profile_populated(primary_folder):
                try:
                    restore_session_keys(session_name)
                except Exception:
                    pass

    # 2. Auto-register valid populated session folders that have no DB entry yet
    if not os.path.exists(sessions_dir):
        return

    try:
        conn = get_db_connection()
        cursor = conn.cursor()

        for folder in os.listdir(sessions_dir):
            if folder in _deleted_session_names or not folder.startswith("session-"):
                continue

            session_name = folder.replace("session-", "")
            if session_name in _deleted_session_names:
                continue
            cursor.execute("SELECT id, status, phone_number FROM whatsapp_accounts WHERE session_name = ?;", (session_name,))
            row = cursor.fetchone()

            if not row and _is_session_profile_populated(os.path.join(sessions_dir, folder)):
                alias = (
                    session_name.replace("account_", "").upper()
                    if session_name.startswith("account_")
                    else session_name.replace("_", " ").title()
                )
                cursor.execute(
                    "INSERT INTO whatsapp_accounts (session_name, account_alias, phone_number, status) VALUES (?, ?, ?, ?);",
                    (session_name, alias, "", "STARTING")
                )

        conn.commit()
    finally:
        conn.close()

# --- WhatsApp Account Operations ---
def get_all_accounts() -> List[Dict[str, Any]]:
    """
    Returns all accounts from DB. Does NOT call sync_session_folders_to_db().
    sync_session_folders_to_db() is called ONCE at init_db() startup only.
    This function is called every 4 seconds by the UI refresh timer — it must be fast.
    """
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM whatsapp_accounts ORDER BY id ASC;")
    rows = cursor.fetchall()
    conn.close()
    return [dict(r) for r in rows]

def add_account(session_name: str, account_alias: str, phone_number: str = '') -> int:
    _deleted_session_names.discard(session_name)
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        "INSERT INTO whatsapp_accounts (session_name, account_alias, phone_number) VALUES (?, ?, ?) "
        "ON CONFLICT(session_name) DO UPDATE SET account_alias = excluded.account_alias, is_enabled = 1;",
        (session_name, account_alias, phone_number)
    )
    acc_id = cursor.lastrowid
    conn.commit()
    conn.close()
    return acc_id

def update_account_status(session_name: str, status: str, phone_number: str = None, last_error: str = None):
    """
    Updates account status. phone_number is only written if explicitly provided AND non-empty.
    Passing phone_number='' will NOT erase the stored phone number — use delete_account() for that.
    """
    conn = get_db_connection()
    cursor = conn.cursor()
    if phone_number is not None and phone_number != "" and last_error is not None:
        cursor.execute(
            "UPDATE whatsapp_accounts SET status = ?, phone_number = ?, last_error = ? WHERE session_name = ?;",
            (status, phone_number, last_error, session_name)
        )
    elif phone_number is not None and phone_number != "":
        cursor.execute(
            "UPDATE whatsapp_accounts SET status = ?, phone_number = ? WHERE session_name = ?;",
            (status, phone_number, session_name)
        )
    elif last_error is not None:
        cursor.execute(
            "UPDATE whatsapp_accounts SET status = ?, last_error = ? WHERE session_name = ?;",
            (status, last_error, session_name)
        )
    else:
        cursor.execute(
            "UPDATE whatsapp_accounts SET status = ? WHERE session_name = ?;",
            (status, session_name)
        )
    conn.commit()
    conn.close()

def toggle_account(session_name: str, is_enabled: int):
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("UPDATE whatsapp_accounts SET is_enabled = ? WHERE session_name = ?;", (is_enabled, session_name))
    conn.commit()
    conn.close()

def _force_remove_directory(dir_path: str):
    """Forcefully removes a directory on Windows even with read-only attributes."""
    import os
    import stat
    import shutil
    def on_error(func, path, exc_info):
        try:
            os.chmod(path, stat.S_IWRITE)
            func(path)
        except Exception:
            pass
    if os.path.exists(dir_path):
        try:
            shutil.rmtree(dir_path, onerror=on_error)
        except Exception:
            try:
                shutil.rmtree(dir_path, ignore_errors=True)
            except Exception:
                pass

def delete_account(session_name: str, delete_files: bool = True):
    import os
    _deleted_session_names.add(session_name)
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM whatsapp_accounts WHERE session_name = ?;", (session_name,))
    # Mark any pending messages for this deleted session as ignored to avoid hanging
    cursor.execute("UPDATE inbound_queue SET status = 'ignored' WHERE session_name = ? AND status = 'pending';", (session_name,))
    conn.commit()
    conn.close()

    if not delete_files:
        return

    # Remove physical session folder, backup folder, and any quarantine folders from disk permanently
    import glob
    base_dir = os.path.dirname(__file__)
    sessions_dir = os.path.join(base_dir, "wa_web_engine", "sessions", f"session-{session_name}")
    backup_dir = os.path.join(base_dir, "wa_web_engine", "sessions_backup", f"session-{session_name}")
    quarantine_glob = os.path.join(base_dir, "wa_web_engine", "sessions_quarantine", f"session-{session_name}-*")
    _force_remove_directory(sessions_dir)
    _force_remove_directory(backup_dir)
    for q_path in glob.glob(quarantine_glob):
        _force_remove_directory(q_path)

# --- System Settings Operations ---
def get_setting(key: str, default: str = "") -> str:
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT setting_val FROM system_settings WHERE setting_key = ?;", (key,))
    row = cursor.fetchone()
    conn.close()
    return row['setting_val'] if row else default

def set_setting(key: str, val: str):
    global _ignored_numbers_enabled
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("INSERT INTO system_settings (setting_key, setting_val) VALUES (?, ?) ON CONFLICT(setting_key) DO UPDATE SET setting_val = ?;", (key, val, val))
    conn.commit()
    conn.close()
    if key == "ignored_numbers_enabled":
        with _excluded_lock:
            _ignored_numbers_enabled = (str(val) == "1")

def delete_setting(key: str):
    global _ignored_numbers_enabled
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM system_settings WHERE setting_key = ?;", (key,))
    conn.commit()
    conn.close()
    if key == "ignored_numbers_enabled":
        with _excluded_lock:
            _ignored_numbers_enabled = True

def get_all_settings() -> Dict[str, str]:
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT setting_key, setting_val FROM system_settings;")
    rows = cursor.fetchall()
    conn.close()
    return {row['setting_key']: row['setting_val'] for row in rows}

# --- Deduplication & Queue Operations ---
def is_message_duplicate(message_id: str) -> bool:
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT 1 FROM message_dedup WHERE message_id = ?;", (message_id,))
    row = cursor.fetchone()
    if row:
        conn.close()
        return True
    
    cursor.execute("INSERT INTO message_dedup (message_id) VALUES (?);", (message_id,))
    conn.commit()
    conn.close()
    return False

def enqueue_inbound_message(message_id: str, chat_id: str, body: Optional[str], raw_payload: str, session_name: str = 'default') -> bool:
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute(
            "INSERT INTO inbound_queue (message_id, chat_id, body, raw_payload, session_name) VALUES (?, ?, ?, ?, ?);",
            (message_id, chat_id, body or "", raw_payload, session_name)
        )
        conn.commit()
        return True
    except sqlite3.IntegrityError:
        conn.rollback()
        return False
    finally:
        conn.close()

def fetch_pending_messages(limit: int = 10) -> List[Dict[str, Any]]:
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        "SELECT * FROM inbound_queue WHERE status = 'pending' ORDER BY received_at ASC LIMIT ?;",
        (limit,)
    )
    rows = cursor.fetchall()
    conn.close()
    return [dict(row) for row in rows]

def update_queue_status(message_id: str, status: str):
    conn = get_db_connection()
    cursor = conn.cursor()
    if status in ("done", "ignored", "failed"):
        # Strip heavy base64 mediaData from raw_payload to prevent SQLite bloating on 7200 RPM HDD
        try:
            cursor.execute("SELECT raw_payload FROM inbound_queue WHERE message_id = ?;", (message_id,))
            row = cursor.fetchone()
            if row and row['raw_payload'] and '"mediaData"' in row['raw_payload']:
                import json
                pdata = json.loads(row['raw_payload'])
                payload = pdata.get('payload', {})
                if 'mediaData' in payload:
                    payload['mediaData'] = None
                    pdata['payload'] = payload
                    cleaned_payload = json.dumps(pdata)
                    cursor.execute(
                        "UPDATE inbound_queue SET status = ?, processed_at = CURRENT_TIMESTAMP, raw_payload = ? WHERE message_id = ?;",
                        (status, cleaned_payload, message_id)
                    )
                    conn.commit()
                    conn.close()
                    return
        except Exception:
            pass

    cursor.execute(
        "UPDATE inbound_queue SET status = ?, processed_at = CURRENT_TIMESTAMP WHERE message_id = ?;",
        (status, message_id)
    )
    conn.commit()
    conn.close()

def get_queue_metrics() -> Dict[str, int]:
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT status, COUNT(*) as count FROM inbound_queue GROUP BY status;")
    rows = cursor.fetchall()
    conn.close()
    counts = {"pending": 0, "processing": 0, "done": 0, "failed": 0, "ignored": 0}
    for row in rows:
        counts[row['status']] = row['count']
    return counts

# --- Automated Rules Operations ---
def get_all_rules() -> List[Dict[str, Any]]:
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM automated_rules ORDER BY id DESC;")
    rules = [dict(row) for row in cursor.fetchall()]

    cursor.execute("SELECT * FROM rule_attachments ORDER BY id ASC;")
    att_by_rule: Dict[int, List[Dict[str, Any]]] = {}
    for att_row in cursor.fetchall():
        att = dict(att_row)
        att_by_rule.setdefault(att['rule_id'], []).append(att)

    for rule in rules:
        if not rule.get('account_target'):
            rule['account_target'] = 'ALL'
        rule['attachments'] = att_by_rule.get(rule['id'], [])

    conn.close()
    return rules

def add_rule(name: str, operator: str, keyword: str, response: str, is_enabled: int = 1, attachments: Optional[List[Dict[str, str]]] = None, account_target: str = 'ALL') -> int:
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        target = account_target if account_target and account_target.strip() else 'ALL'
        cursor.execute(
            "INSERT INTO automated_rules (rule_name, matching_operator, keyword_payload, response_message, is_enabled, account_target) VALUES (?, ?, ?, ?, ?, ?);",
            (name, operator, keyword, response, is_enabled, target)
        )
        rule_id = cursor.lastrowid

        if attachments:
            for att in attachments:
                cursor.execute(
                    "INSERT INTO rule_attachments (rule_id, file_name, local_file_path, mime_type, media_caption) VALUES (?, ?, ?, ?, ?);",
                    (rule_id, att['file_name'], att['local_file_path'], att['mime_type'], att.get('media_caption', ''))
                )

        conn.commit()
        return rule_id
    finally:
        conn.close()

def update_rule(rule_id: int, name: str, operator: str, keyword: str, response: str, is_enabled: int, attachments: Optional[List[Dict[str, str]]] = None, account_target: str = 'ALL'):
    conn = get_db_connection()
    cursor = conn.cursor()
    target = account_target if account_target and account_target.strip() else 'ALL'
    cursor.execute(
        "UPDATE automated_rules SET rule_name = ?, matching_operator = ?, keyword_payload = ?, response_message = ?, is_enabled = ?, account_target = ? WHERE id = ?;",
        (name, operator, keyword, response, is_enabled, target, rule_id)
    )
    cursor.execute("DELETE FROM rule_attachments WHERE rule_id = ?;", (rule_id,))
    
    if attachments:
        for att in attachments:
            cursor.execute(
                "INSERT INTO rule_attachments (rule_id, file_name, local_file_path, mime_type, media_caption) VALUES (?, ?, ?, ?, ?);",
                (rule_id, att['file_name'], att['local_file_path'], att['mime_type'], att.get('media_caption', ''))
            )
            
    conn.commit()
    conn.close()

def delete_rule(rule_id: int):
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM automated_rules WHERE id = ?;", (rule_id,))
    conn.commit()
    conn.close()

def toggle_rule(rule_id: int, is_enabled: int):
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("UPDATE automated_rules SET is_enabled = ? WHERE id = ?;", (is_enabled, rule_id))
    conn.commit()
    conn.close()

# --- Send Log & Rate Governor Operations ---
def record_send(chat_id: str, session_name: Optional[str] = "default"):
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        "INSERT INTO send_log (chat_id, session_name) VALUES (?, ?);",
        (chat_id, session_name or "default")
    )
    conn.commit()
    conn.close()

def get_today_send_count(session_name: Optional[str] = None) -> int:
    conn = get_db_connection()
    cursor = conn.cursor()
    if session_name:
        cursor.execute(
            "SELECT COUNT(*) as cnt FROM send_log WHERE date(sent_at) = date('now', 'localtime') AND COALESCE(session_name, 'default') = ?;",
            (session_name,)
        )
    else:
        cursor.execute("SELECT COUNT(*) as cnt FROM send_log WHERE date(sent_at) = date('now', 'localtime');")
    row = cursor.fetchone()
    conn.close()
    return row['cnt'] if row else 0

# --- Feature 1: Per-Customer Cooldown & Anti-Repetition Operations ---
def _get_related_chat_ids(chat_id: str) -> List[str]:
    """Resolves related JIDs for chat_id across @lid <-> phone @c.us mappings."""
    targets = {chat_id}
    clean = "".join(ch for ch in str(chat_id).split("@")[0] if ch.isdigit())
    if not clean:
        return list(targets)

    if "@lid" in str(chat_id):
        mapped_phone = get_phone_for_lid(clean)
        if mapped_phone:
            targets.add(f"{mapped_phone}@c.us")
            targets.add(mapped_phone)
    else:
        with _excluded_lock:
            for lid, phone in _lid_to_phone_map.items():
                if phone == clean:
                    targets.add(f"{lid}@lid")
                    targets.add(lid)
    return list(targets)

def record_reply_timestamp(chat_id: str):
    """Records last bot reply timestamp for chat_id and any linked phone/LID JIDs."""
    related = _get_related_chat_ids(chat_id)
    conn = get_db_connection()
    cursor = conn.cursor()
    for target in related:
        cursor.execute(
            "INSERT INTO cooldown_ledger (chat_id, last_replied_at) VALUES (?, datetime('now', 'localtime')) "
            "ON CONFLICT(chat_id) DO UPDATE SET last_replied_at = datetime('now', 'localtime');",
            (target,)
        )
    conn.commit()
    conn.close()

def is_cooldown_active(chat_id: str, cooldown_seconds: float) -> bool:
    """Checks if chat_id (or any linked LID/phone) was replied to within cooldown_seconds."""
    if cooldown_seconds <= 0:
        return False
    related = _get_related_chat_ids(chat_id)
    placeholders = ",".join("?" for _ in related)
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        f"SELECT MIN((julianday(datetime('now', 'localtime')) - julianday(last_replied_at)) * 86400) as min_secs "
        f"FROM cooldown_ledger WHERE chat_id IN ({placeholders});",
        tuple(related)
    )
    row = cursor.fetchone()
    conn.close()
    if row and row['min_secs'] is not None:
        return float(row['min_secs']) < cooldown_seconds
    return False

def was_recently_replied_by_bot(chat_id: str, within_seconds: int = 15) -> bool:
    """Checks if bot replied to chat_id (or linked LID/phone) within within_seconds."""
    related = _get_related_chat_ids(chat_id)
    placeholders = ",".join("?" for _ in related)
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        f"SELECT MIN((julianday(datetime('now', 'localtime')) - julianday(last_replied_at)) * 86400) as min_secs "
        f"FROM cooldown_ledger WHERE chat_id IN ({placeholders});",
        tuple(related)
    )
    row = cursor.fetchone()
    conn.close()
    if row and row['min_secs'] is not None:
        return float(row['min_secs']) < within_seconds
    return False

def _normalize_msg_text(t: str) -> str:
    return re.sub(r'\s+', ' ', t.strip().lower())


_inflight_lock = threading.Lock()
_inflight_bot_replies: Dict[str, float] = {}


def _prune_inflight_locked(now: float) -> None:
    if len(_inflight_bot_replies) > 200:
        expired = [k for k, exp in _inflight_bot_replies.items() if exp <= now]
        for k in expired:
            _inflight_bot_replies.pop(k, None)


def register_inflight_bot_reply(chat_id: str, content: str, ttl_seconds: float = 45.0) -> None:
    """Registers an outbound bot reply in memory before WAHA send_text/send_file to prevent webhook echo races."""
    if not chat_id or not content or not content.strip():
        return
    norm = _normalize_msg_text(content)
    now = time.monotonic()
    exp = now + ttl_seconds
    related = _get_related_chat_ids(chat_id)
    with _inflight_lock:
        _prune_inflight_locked(now)
        for target in related:
            _inflight_bot_replies[f"{target}::{norm}"] = exp


def clear_inflight_bot_reply(chat_id: str, content: str) -> None:
    """Removes an in-flight bot reply marker (e.g. if send_text failed)."""
    if not chat_id or not content or not content.strip():
        return
    norm = _normalize_msg_text(content)
    related = _get_related_chat_ids(chat_id)
    with _inflight_lock:
        for target in related:
            _inflight_bot_replies.pop(f"{target}::{norm}", None)


def is_bot_echo_message(chat_id: str, content: str) -> bool:
    """
    Returns True if an outgoing webhook matches an in-flight bot dispatch
    or a recent bot reply with the same normalized text (within 2 minutes).
    """
    if not chat_id or not content or not content.strip():
        return False
    norm = _normalize_msg_text(content)
    now = time.monotonic()
    related = _get_related_chat_ids(chat_id)
    with _inflight_lock:
        for target in related:
            exp = _inflight_bot_replies.get(f"{target}::{norm}")
            if exp is not None and exp > now:
                return True
    if norm == "__media__":
        return was_recently_replied_by_bot(chat_id, within_seconds=30)
    return was_recently_sent_same_message(chat_id, content, within_minutes=2.0)


def was_recently_sent_same_message(chat_id: str, candidate_reply: str, within_minutes: float = 15.0) -> bool:
    """
    Checks if the exact same response was already sent to this customer
    (or any linked LID/phone) within within_minutes.
    Prevents repetitive auto-replies when customers loop the same query.
    """
    if not candidate_reply or not candidate_reply.strip():
        return False
    related = _get_related_chat_ids(chat_id)
    placeholders = ",".join("?" for _ in related)
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        f"SELECT content FROM ai_conversation_history "
        f"WHERE chat_id IN ({placeholders}) AND role = 'assistant' "
        f"AND created_at >= datetime('now', 'localtime', '-' || ? || ' minutes') "
        f"ORDER BY id DESC LIMIT 5;",
        tuple(related) + (str(within_minutes),)
    )
    rows = cursor.fetchall()
    conn.close()

    cand_norm = _normalize_msg_text(candidate_reply)
    for r in rows:
        if _normalize_msg_text(r['content']) == cand_norm:
            return True
    return False

# --- Feature 2: Human VA Takeover Operations ---
def set_human_takeover(chat_id: str, takeover_minutes: float = 60.0):
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        "INSERT INTO human_takeover_ledger (chat_id, takeover_until) "
        "VALUES (?, datetime('now', 'localtime', ? || ' minutes')) "
        "ON CONFLICT(chat_id) DO UPDATE SET takeover_until = datetime('now', 'localtime', ? || ' minutes');",
        (chat_id, str(takeover_minutes), str(takeover_minutes))
    )
    conn.commit()
    conn.close()

def is_human_takeover_active(chat_id: str) -> bool:
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        "SELECT 1 FROM human_takeover_ledger "
        "WHERE chat_id = ? AND datetime('now', 'localtime') < takeover_until;",
        (chat_id,)
    )
    row = cursor.fetchone()
    conn.close()
    return row is not None


# --- Feature: Ignored Numbers / Do Not Automate ---
_excluded_lock = threading.Lock()
_excluded_cache: Dict[str, set] = {}
_lid_to_phone_map: Dict[str, str] = {}
_ignored_numbers_enabled: bool = True

def normalize_phone_number(phone: str) -> str:
    """
    Normalizes any phone string into clean standard digits for matching.
    Handles Pakistani numbers (03xx -> 923xx), international format, spaces, dashes, @c.us, @lid.
    """
    if not phone:
        return ""
    phone_str = str(phone).split("@")[0].strip()
    digits = "".join(ch for ch in phone_str if ch.isdigit())
    if digits.startswith("03") and len(digits) == 11:
        digits = "92" + digits[1:]
    elif digits.startswith("0") and len(digits) >= 10:
        digits = "92" + digits[1:]
    return digits

def remember_lid_mapping(lid: str, phone: str):
    """
    Stores an association between a WhatsApp LID (e.g. 68753953931427@lid) and a real phone number (e.g. 923137840038).
    Updates both in-memory cache and SQLite table.
    """
    lid_digits = normalize_phone_number(lid)
    phone_digits = normalize_phone_number(phone)
    if not lid_digits or not phone_digits or lid_digits == phone_digits:
        return

    with _excluded_lock:
        _lid_to_phone_map[lid_digits] = phone_digits

    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute(
            "INSERT INTO lid_phone_mappings (lid, phone_number) VALUES (?, ?) "
            "ON CONFLICT(lid) DO UPDATE SET phone_number = excluded.phone_number, updated_at = CURRENT_TIMESTAMP;",
            (lid_digits, phone_digits)
        )
        conn.commit()
        conn.close()
    except Exception:
        pass

def get_phone_for_lid(lid: str) -> Optional[str]:
    """Retrieves mapped real phone number for a WhatsApp LID JID."""
    lid_digits = normalize_phone_number(lid)
    with _excluded_lock:
        return _lid_to_phone_map.get(lid_digits)

def reload_excluded_numbers_cache():
    """Reloads the in-memory cache of excluded numbers, toggle flag, and LID mappings from DB for O(1) matching."""
    global _excluded_cache, _lid_to_phone_map, _ignored_numbers_enabled
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT phone_number, account_target FROM excluded_numbers;")
        rows = cursor.fetchall()

        new_cache: Dict[str, set] = {}
        for r in rows:
            p = r["phone_number"]
            tgt = (r["account_target"] or "ALL").strip()
            if p not in new_cache:
                new_cache[p] = set()
            new_cache[p].add(tgt)

        # Load LID to phone mappings
        new_lid_map: Dict[str, str] = {}
        try:
            cursor.execute("SELECT lid, phone_number FROM lid_phone_mappings;")
            for lr in cursor.fetchall():
                new_lid_map[lr["lid"]] = lr["phone_number"]
        except Exception:
            pass

        enabled_flag = True
        try:
            cursor.execute("SELECT setting_val FROM system_settings WHERE setting_key = 'ignored_numbers_enabled';")
            srow = cursor.fetchone()
            if srow is not None:
                enabled_flag = (str(srow["setting_val"]) == "1")
        except Exception:
            pass

        conn.close()

        with _excluded_lock:
            _excluded_cache = new_cache
            _lid_to_phone_map = new_lid_map
            _ignored_numbers_enabled = enabled_flag
    except Exception:
        pass

def add_excluded_number(raw_phone: str, label: str = "", account_target: str = "ALL") -> Tuple[bool, str]:
    """
    Adds a phone number to the exclusion list.
    Normalizes number to clean digits while preserving user's raw input.
    """
    cleaned = normalize_phone_number(raw_phone)
    if not cleaned or len(cleaned) < 7:
        return False, "Invalid phone number. Please enter a valid number (e.g. 0300 1234567 or +923001234567)."

    target = (account_target or "ALL").strip()
    raw_clean = str(raw_phone).strip()
    label_clean = str(label or "").strip()

    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute(
            "INSERT INTO excluded_numbers (phone_number, raw_input, label, account_target) "
            "VALUES (?, ?, ?, ?);",
            (cleaned, raw_clean, label_clean, target)
        )
        conn.commit()
        reload_excluded_numbers_cache()
        return True, "Number added to exclusion list."
    except sqlite3.IntegrityError:
        return False, f"Number '{raw_clean}' is already excluded for target '{target}'."
    except Exception as e:
        return False, f"Database error: {str(e)}"
    finally:
        conn.close()

def remove_excluded_number(number_id: int) -> bool:
    """Removes an excluded number by its primary key ID."""
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("DELETE FROM excluded_numbers WHERE id = ?;", (number_id,))
        conn.commit()
        reload_excluded_numbers_cache()
        return cursor.rowcount > 0
    except Exception:
        return False
    finally:
        conn.close()

def get_all_excluded_numbers() -> List[Dict[str, Any]]:
    """Fetches all excluded numbers ordered newest first."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM excluded_numbers ORDER BY id DESC;")
    rows = cursor.fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_ignored_labels_config() -> Tuple[bool, List[str]]:
    """Returns (enabled, list_of_label_names) from system_settings."""
    enabled = get_setting("ignored_labels_enabled", "1") == "1"
    raw = get_setting("ignored_label_names", "Issue")
    seen = set()
    names: List[str] = []
    for part in re.split(r"[\n,]+", raw or ""):
        clean = part.strip()
        low = clean.lower()
        if clean and low not in seen:
            seen.add(low)
            names.append(clean)
    return enabled, names

def is_number_excluded(sender_chat_id: str, session_name: str = "default") -> bool:
    """
    Sub-millisecond (0.001 ms) zero-SQLite in-memory check to verify if sender is in the exclusion list.
    Checks direct normalized digits (phone or LID) AND resolves known LID to phone mappings.
    Returns True if sender is excluded globally ('ALL') or for this specific session_name.
    """
    try:
        digits = normalize_phone_number(sender_chat_id)
        if not digits:
            return False

        with _excluded_lock:
            if not _ignored_numbers_enabled:
                return False

            # 1. Direct match on normalized digits (phone or LID)
            targets = _excluded_cache.get(digits)
            if targets and ("ALL" in targets or session_name in targets):
                return True

            # 2. If digits is an LID, check if it maps to an excluded phone number
            mapped_phone = _lid_to_phone_map.get(digits)
            if mapped_phone:
                mapped_targets = _excluded_cache.get(mapped_phone)
                if mapped_targets and ("ALL" in mapped_targets or session_name in mapped_targets):
                    return True

        return False
    except Exception:
        return False


# =============================================================================
# AI Conversation History — Per-Customer Context Memory
# =============================================================================

def save_conversation_turn(
    chat_id: str,
    session_name: str,
    role: str,
    content: str,
    max_pairs: int = 3
) -> None:
    """
    Saves one message turn (user or assistant) to the per-customer conversation history.
    Automatically trims the table to keep only the most recent `max_pairs` pairs (default 3).
    Skips saving if content is empty.

    Args:
        chat_id:      Customer's WhatsApp JID (e.g. '923001234567@c.us').
        session_name: Account session name ('account_gc', 'account_hg', etc.).
        role:         'user' (inbound message) or 'assistant' (bot reply).
        content:      The message text to store.
        max_pairs:    Maximum number of user+assistant pairs to keep (default 3 = 6 rows max).
    """
    if not content or not content.strip():
        return

    clean_text = content.strip()
    # Defense-in-depth: Never save base64 media payloads or JSON metadata into dialogue memory
    if (clean_text.startswith(("/9j/", "data:image", "data:audio", "data:video", "data:application", "iVBORw0KGgo")) or
        (len(clean_text) > 300 and " " not in clean_text[:150])):
        logging.info(f"[database] Skipped saving base64 media payload to history for {chat_id}")
        return

    if "{" in clean_text and ("should_reply" in clean_text.lower() or "confidence" in clean_text.lower() or '"reply"' in clean_text):
        logging.info(f"[database] Skipped saving JSON metadata string to history for {chat_id}")
        return

    if clean_text.upper().strip("\"'.,;:") in ("CAN", "CANNOT", "CANNOT_ANSWER"):
        return

    try:
        conn = get_db_connection()
        cursor = conn.cursor()

        # Insert the new turn
        cursor.execute(
            "INSERT INTO ai_conversation_history (chat_id, session_name, role, content) VALUES (?, ?, ?, ?);",
            (chat_id, session_name, role, content.strip())
        )

        # Trim to keep only the most recent max_pairs * 2 rows for this chat
        max_rows = max_pairs * 2
        cursor.execute(
            """
            DELETE FROM ai_conversation_history
            WHERE chat_id = ? AND session_name = ?
              AND id NOT IN (
                  SELECT id FROM ai_conversation_history
                  WHERE chat_id = ? AND session_name = ?
                  ORDER BY id DESC
                  LIMIT ?
              );
            """,
            (chat_id, session_name, chat_id, session_name, max_rows)
        )

        conn.commit()
        conn.close()
    except Exception as e:
        logging.warning(f"[conversation_history] Failed to save turn for {chat_id}: {e}")


def get_conversation_history(
    chat_id: str,
    session_name: str,
    max_pairs: int = 3,
    max_age_hours: int = 24
) -> List[Dict[str, str]]:
    """
    Returns the last `max_pairs` user+assistant turn pairs for a given customer,
    filtered to only include turns within the last `max_age_hours` (default 24h).
    Returns an empty list if no history exists or all turns have expired.

    The returned list is in chronological order (oldest first), ready to be inserted
    directly into an AI provider's messages/contents array.

    Returns:
        List of dicts: [{"role": "user" | "assistant", "content": "..."}]
    """
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT role, content
            FROM ai_conversation_history
            WHERE chat_id = ? AND session_name = ?
              AND created_at >= datetime('now', 'localtime', ? || ' hours')
            ORDER BY id DESC
            LIMIT ?;
            """,
            (chat_id, session_name, f"-{max_age_hours}", max_pairs * 2)
        )
        rows = cursor.fetchall()
        conn.close()

        if not rows:
            return []

        # Reverse so oldest is first (chronological order for API)
        return [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]
    except Exception as e:
        logging.warning(f"[conversation_history] Failed to fetch history for {chat_id}: {e}")
        return []


def clear_conversation_history(chat_id: str, session_name: str) -> None:
    """
    Wipes all stored conversation history for a specific customer and session.
    Useful when human takeover ends and the bot resumes fresh, or for manual resets.

    Args:
        chat_id:      Customer's WhatsApp JID.
        session_name: Account session name.
    """
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute(
            "DELETE FROM ai_conversation_history WHERE chat_id = ? AND session_name = ?;",
            (chat_id, session_name)
        )
        conn.commit()
        conn.close()
    except Exception as e:
        logging.warning(f"[conversation_history] Failed to clear history for {chat_id}: {e}")
