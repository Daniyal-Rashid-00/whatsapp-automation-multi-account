import asyncio
import json
import logging
import re
import threading
import time
from typing import Optional, Dict, Any, List, Set

from database import (
    get_db_connection,
    fetch_pending_messages,
    update_queue_status,
    get_all_rules,
    is_human_takeover_active,
    is_cooldown_active,
    was_recently_sent_same_message,
    record_reply_timestamp,
    record_send,
    is_number_excluded,
    get_phone_for_lid,
    get_conversation_history,
    save_conversation_turn,
    register_inflight_bot_reply,
    clear_inflight_bot_reply,
)
from rule_engine import match_inbound_message
from ai_engine import generate_ai_response
from rate_governor import check_and_apply_rate_limit
from waha_client import WAHAClient

# =============================================================================
# Code-Level Pre-Filter Constants & Guard Logic
# =============================================================================

_ACK_PHRASES = {
    "ok", "okay", "k", "g", "ji", "hm", "hmm", "ha", "han", "haan", "hai", "h",
    "theek", "theek ha", "theek hai", "thik ha", "thik hai", "thk", "thk ha", "thk hai",
    "accha", "acha", "achha", "acha ji", "accha ji", "achha ji",
    "thanks", "thank you", "thx", "shukriya", "shukria", "jazakallah", "jazak allah",
    "noted", "got it", "seen", "read", "received",
    "inshallah", "inshaallah", "insha allah", "mashallah", "mashaallah",
    "welcome", "wc", "np", "no problem", "done",
    "👍", "✅", "🙏", "👌", "😊", "❤️",
}

_ADDRESS_KEYWORDS = {
    "gali", "mohalla", "street", "road", "block", "sector", "phase",
    "house", "flat", "floor", "near", "opposite", "opp",
    "colony", "town", "city", "district", "tehsil", "lahore", "karachi",
    "islamabad", "rawalpindi", "faisalabad", "multan", "gujranwala",
    "peshawar", "quetta", "sialkot", "gujrat", "postal", "zip",
    "village", "chak", "teh", "distt", "dakkhana", "post office",
}

_INQUIRY_WORDS = {
    "kya", "kia", "kea", "kitna", "kitne", "kitny", "kaha", "kidhar",
    "charges", "hogi", "hoga", "delivery", "deliver", "available", "possible",
    "chahiye", "chahye", "chahiyay", "chahie",
    "bhej", "bhejte", "bhejo", "bhejen", "bhejain", "bhejwa",
    "karain", "karte", "karwa", "krwa", "mil", "mile", "milega", "milegi",
    "rate", "cost", "price",
}

_COLOR_WORDS = {
    "white", "black", "safed", "kala", "kali", "blue", "red", "green",
    "pink", "golden", "gold", "silver", "brown", "offwhite", "grey", "gray",
}

_COLOR_FILLERS = {
    "color", "colour", "colar", "clr", "ma", "me", "mein", "main",
    "walay", "wala", "wali", "one", "plz", "please", "g", "ji", "off",
}


def _should_prefilter_message(body: str) -> Optional[str]:
    """
    Checks if an inbound text message should be filtered out at code-level before reaching AI.
    Returns a reason string if dropped, else None.
    Never drops genuine delivery/price questions.
    """
    if not body:
        return None

    body_clean = body.strip().lower()
    clean_punc = re.sub(r"[^\w\s]", "", body_clean).strip()
    if body_clean in _ACK_PHRASES or clean_punc in _ACK_PHRASES:
        return "pure acknowledgement"

    words = clean_punc.split()
    if 1 <= len(words) <= 3 and all(w in _ACK_PHRASES for w in words):
        return f"acknowledgement phrase ('{clean_punc}')"

    if "?" in body_clean or any(re.search(rf"\b{re.escape(w)}\b", body_clean) for w in _INQUIRY_WORDS):
        return None

    if 1 <= len(words) <= 3:
        has_color = any(w in _COLOR_WORDS for w in words)
        if has_color and all(w in (_COLOR_WORDS | _COLOR_FILLERS) for w in words):
            return f"pure color selection ('{clean_punc}')"

    has_phone_or_postal = bool(re.search(r"\b\d{7,13}\b", body))
    body_words_set = set(re.findall(r"[a-zA-Z]+", body_clean))
    matching_addr_words = body_words_set & _ADDRESS_KEYWORDS

    if has_phone_or_postal and len(matching_addr_words) >= 1:
        return f"address with phone number ({', '.join(matching_addr_words)})"

    if len(matching_addr_words) >= 2:
        return f"address details ({', '.join(matching_addr_words)})"

    return None


class SettingsCache:
    """Thread-safe in-memory cache for SQLite system settings with 3-second TTL."""
    def __init__(self, ttl_seconds: float = 3.0):
        self.ttl = ttl_seconds
        self._lock = threading.Lock()
        self._cache: Dict[str, str] = {}
        self._last_fetch = 0.0

    def is_stale(self) -> bool:
        with self._lock:
            return (time.time() - self._last_fetch) > self.ttl

    def get(self, key: str, default: str = "") -> str:
        if self.is_stale():
            self._refresh()
        with self._lock:
            return self._cache.get(key, default)

    async def aget(self, key: str, default: str = "") -> str:
        if self.is_stale():
            await asyncio.to_thread(self._refresh)
        with self._lock:
            return self._cache.get(key, default)

    def invalidate(self):
        with self._lock:
            self._last_fetch = 0.0
            self._cache.clear()

    def _refresh(self):
        try:
            conn = get_db_connection()
            cursor = conn.cursor()
            cursor.execute("SELECT setting_key, setting_val FROM system_settings;")
            fresh = {row[0]: row[1] for row in cursor.fetchall()}
            conn.close()
            with self._lock:
                self._cache = fresh
                self._last_fetch = time.time()
        except Exception:
            pass


class DurableQueueProcessor:
    def __init__(self, max_concurrent_workers: int = 4):
        self.waha_client = WAHAClient()
        self.is_running = False
        self._global_automation_enabled = True
        self._max_workers = max_concurrent_workers
        self._semaphore: Optional[asyncio.Semaphore] = None
        self._chat_locks: Dict[str, asyncio.Lock] = {}
        self._inflight_msg_ids: Set[str] = set()
        self._active_tasks: Set[asyncio.Task] = set()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._wake_event: Optional[asyncio.Event] = None
        self._settings_cache = SettingsCache(ttl_seconds=3.0)
        self._rules_cache: Optional[List[Dict[str, Any]]] = None
        self._rules_last_fetch: float = 0.0

    def get_cached_rules(self) -> List[Dict[str, Any]]:
        """In-memory cache for rules (3s TTL)."""
        now = time.time()
        if self._rules_cache is None or (now - self._rules_last_fetch > 3.0):
            self._rules_cache = get_all_rules()
            self._rules_last_fetch = now
        return self._rules_cache

    async def aget_cached_rules(self) -> List[Dict[str, Any]]:
        """Non-blocking async cached rules fetch."""
        now = time.time()
        if self._rules_cache is None or (now - self._rules_last_fetch > 3.0):
            rules = await asyncio.to_thread(get_all_rules)
            self._rules_cache = rules
            self._rules_last_fetch = time.time()
        return self._rules_cache

    def set_global_automation(self, enabled: bool):
        self._global_automation_enabled = enabled
        self.notify_new_message()

    def get_global_automation(self) -> bool:
        return self._global_automation_enabled

    def notify_new_message(self):
        """Thread-safe notification to wake up the queue processor immediately."""
        if self._loop and self._wake_event:
            try:
                self._loop.call_soon_threadsafe(self._wake_event.set)
            except Exception:
                pass

    async def start_worker_loop(self):
        self.is_running = True
        self._loop = asyncio.get_running_loop()
        self._wake_event = asyncio.Event()
        self._semaphore = asyncio.Semaphore(self._max_workers)
        logging.info(f"Durable Queue Processor started (Continuous Workers: {self._max_workers}, Non-Blocking Async).")

        while self.is_running:
            try:
                # Reap completed tasks immediately
                done_tasks = {t for t in self._active_tasks if t.done()}
                self._active_tasks -= done_tasks

                if not self._global_automation_enabled:
                    await asyncio.sleep(0.5)
                    continue

                free_slots = self._max_workers - len(self._active_tasks)
                if free_slots > 0:
                    pending_msgs = await asyncio.to_thread(fetch_pending_messages, self._max_workers * 3)
                    dispatched_any = False
                    for m in pending_msgs:
                        if len(self._active_tasks) >= self._max_workers:
                            break
                        mid = m.get("message_id")
                        if not mid or mid in self._inflight_msg_ids:
                            continue
                        self._inflight_msg_ids.add(mid)
                        task = asyncio.create_task(self._process_single_message(m))
                        self._active_tasks.add(task)
                        dispatched_any = True

                    if dispatched_any:
                        # Yield immediately so tasks start without stalling on batch head-of-line
                        await asyncio.sleep(0)
                        continue

                if self._active_tasks:
                    wait_set = set(self._active_tasks)
                    wake_task = asyncio.create_task(self._wake_event.wait())
                    wait_set.add(wake_task)
                    done, _ = await asyncio.wait(wait_set, timeout=15.0, return_when=asyncio.FIRST_COMPLETED)
                    if wake_task in done:
                        self._wake_event.clear()
                    else:
                        wake_task.cancel()
                else:
                    try:
                        await asyncio.wait_for(self._wake_event.wait(), timeout=15.0)
                    except asyncio.TimeoutError:
                        pass
                    finally:
                        self._wake_event.clear()

            except Exception as e:
                logging.error(f"Error in queue processor loop: {e}")
                await asyncio.sleep(1.0)

    async def _process_single_message(self, msg: dict):
        """Wrapper ensuring bounded concurrency + per-chat sequential lock without leaks."""
        msg_id = msg.get("message_id", "")
        chat_id = msg.get("chat_id", "")
        try:
            if not chat_id:
                return

            if chat_id not in self._chat_locks:
                if len(self._chat_locks) > 250:
                    unlocked_keys = [k for k, lk in self._chat_locks.items() if not lk.locked() and k != chat_id]
                    for k in unlocked_keys:
                        self._chat_locks.pop(k, None)
                self._chat_locks[chat_id] = asyncio.Lock()
            chat_lock = self._chat_locks[chat_id]

            async with self._semaphore:
                async with chat_lock:
                    await self._execute_message_pipeline(msg)
        finally:
            if msg_id:
                self._inflight_msg_ids.discard(msg_id)

    async def _execute_message_pipeline(self, msg: dict):
        msg_id = msg["message_id"]
        chat_id = msg["chat_id"]
        body = msg["body"] or ""

        try:
            session_name = msg.get("session_name") or "default"
            raw_data = {}
            try:
                raw_data = json.loads(msg.get("raw_payload", "{}"))
                if not session_name or session_name == "default":
                    session_name = (
                        raw_data.get("session")
                        or raw_data.get("payload", {}).get("session")
                        or "default"
                    )
            except Exception:
                session_name = session_name or "default"

            payload_dict = raw_data.get("payload", {})

            await asyncio.to_thread(update_queue_status, msg_id, "processing")

            # Guard: Skip non-text / empty messages completely (voice processing removed)
            if not body.strip():
                logging.info(f"📷 Non-text/empty message {msg_id} from {chat_id} ignored cleanly.")
                await asyncio.to_thread(update_queue_status, msg_id, "ignored")
                return

            prefilter_reason = _should_prefilter_message(body)
            if prefilter_reason:
                logging.info(f"🔕 Pre-filter: Dropped {prefilter_reason} message {msg_id} from {chat_id} ('{body[:35]}')")
                await asyncio.to_thread(update_queue_status, msg_id, "ignored")
                return

            sender_phone = payload_dict.get("phone") or payload_dict.get("realPhone") or ""
            real_phone = payload_dict.get("realPhone") or ""

            def _check_filters_sync() -> Optional[str]:
                if (
                    is_number_excluded(chat_id, session_name=session_name)
                    or (sender_phone and is_number_excluded(sender_phone, session_name=session_name))
                    or (real_phone and is_number_excluded(real_phone, session_name=session_name))
                ):
                    return "excluded_number"
                takeover_enabled = self._settings_cache.get("human_takeover_enabled", "1") == "1"
                if takeover_enabled and is_human_takeover_active(chat_id):
                    return "human_takeover"
                cooldown_enabled = self._settings_cache.get("cooldown_enabled", "1") == "1"
                if cooldown_enabled:
                    try:
                        cd_val = self._settings_cache.get("cooldown_seconds", "")
                        cd_secs = float(cd_val) if cd_val else float(self._settings_cache.get("cooldown_minutes", "1")) * 60.0
                    except (ValueError, TypeError):
                        cd_secs = 30.0
                    if is_cooldown_active(chat_id, cd_secs):
                        return f"cooldown:{cd_secs:.0f}"
                return None

            filter_hit = await asyncio.to_thread(_check_filters_sync)
            if filter_hit == "excluded_number":
                logging.info(f"🛡️ Ignored Numbers filter: Dropping {msg_id} from {chat_id} via [{session_name}]")
                await asyncio.to_thread(update_queue_status, msg_id, "ignored")
                return
            if filter_hit == "human_takeover":
                logging.info(f"🤝 Human VA Takeover active for {chat_id}. Skipping automated reply.")
                await asyncio.to_thread(update_queue_status, msg_id, "ignored")
                return
            if filter_hit and filter_hit.startswith("cooldown:"):
                secs = filter_hit.split(":", 1)[1]
                logging.info(f"🔁 Cooldown active for {chat_id} ({secs}s). Skipping repeat auto-reply.")
                await asyncio.to_thread(update_queue_status, msg_id, "ignored")
                return

            ai_master_on = (
                (await self._settings_cache.aget("ai_master_enabled", "0")) == "1"
                or (await self._settings_cache.aget("ai_fallback_enabled", "0")) == "1"
            )
            ai_mode = await self._settings_cache.aget("ai_operating_mode", "hybrid")
            context_enabled = (await self._settings_cache.aget("ai_context_enabled", "1")) == "1"
            try:
                context_max_pairs = int(await self._settings_cache.aget("ai_context_max_pairs", "3"))
                context_expiry_hours = int(await self._settings_cache.aget("ai_context_expiry_hours", "24"))
            except (ValueError, TypeError):
                context_max_pairs = 3
                context_expiry_hours = 24

            quoted_body = (payload_dict.get("quotedBody") or "").strip()
            quoted_from_me = bool(payload_dict.get("quotedFromMe", False))
            prior_agent_context = (payload_dict.get("priorAgentContext") or "").strip()

            def _build_saved_user_turn() -> str:
                raw_b = body.strip()
                if not raw_b:
                    return ""
                if quoted_body:
                    return f'[Quoted: "{quoted_body[:80]}"] {raw_b}'
                return raw_b

            if ai_master_on and ai_mode == "ai_only":
                logging.info(f"Exclusive AI Mode active for {msg_id} via session [{session_name}]")
                await self._dispatch_ai_reply(
                    msg_id=msg_id,
                    chat_id=chat_id,
                    body=body,
                    session_name=session_name,
                    context_enabled=context_enabled,
                    context_max_pairs=context_max_pairs,
                    context_expiry_hours=context_expiry_hours,
                    quoted_body=quoted_body,
                    quoted_from_me=quoted_from_me,
                    prior_agent_context=prior_agent_context,
                    saved_user_turn=_build_saved_user_turn(),
                )
            else:
                rules_master_on = (await self._settings_cache.aget("rules_master_enabled", "1")) == "1"
                matched_rule = None
                if rules_master_on:
                    rules = await self.aget_cached_rules()
                    matched_rule = match_inbound_message(body, rules, session_name=session_name)
                else:
                    logging.info(f"Rules Master Switch is OFF. Skipping static rule matching for message {msg_id}.")

                if matched_rule:
                    logging.info(
                        f"Rule matched for message {msg_id}: Rule '{matched_rule['rule_name']}' "
                        f"(Target: {matched_rule.get('account_target', 'ALL')}) via session [{session_name}]"
                    )
                    allowed, reason = await check_and_apply_rate_limit(chat_id, session_name=session_name)
                    if not allowed:
                        logging.warning(f"Rate governor blocked dispatch for {msg_id}: {reason}")
                        await asyncio.to_thread(update_queue_status, msg_id, "failed")
                        return

                    resp_text = matched_rule.get("response_message", "")
                    if resp_text and await asyncio.to_thread(was_recently_sent_same_message, chat_id, resp_text, 15.0):
                        logging.info(f"🔁 Anti-repetition: Dropped duplicate rule response to {chat_id} ('{resp_text[:40]}...')")
                        await asyncio.to_thread(update_queue_status, msg_id, "ignored")
                        return

                    send_success = True
                    any_dispatched = False
                    if resp_text:
                        register_inflight_bot_reply(chat_id, resp_text)
                        send_success = await self.waha_client.send_text(chat_id, resp_text, session=session_name)
                        if send_success:
                            any_dispatched = True
                        else:
                            clear_inflight_bot_reply(chat_id, resp_text)

                    attachments = matched_rule.get("attachments", [])
                    resolved_phone = ""
                    if chat_id.endswith("@lid"):
                        resolved_phone = get_phone_for_lid(chat_id) or ""
                        if not resolved_phone and payload_dict:
                            rp = payload_dict.get("realPhone") or payload_dict.get("phone") or ""
                            clean_rp = "".join(ch for ch in str(rp) if ch.isdigit())
                            lid_digits = "".join(ch for ch in str(chat_id).split("@")[0] if ch.isdigit())
                            if clean_rp and clean_rp != lid_digits:
                                resolved_phone = clean_rp

                    for att in attachments:
                        register_inflight_bot_reply(chat_id, "__MEDIA__")
                        file_ok = await self.waha_client.send_file(
                            chat_id=chat_id,
                            local_path=att["local_file_path"],
                            mime_type=att["mime_type"],
                            filename=att["file_name"],
                            caption=att.get("media_caption", ""),
                            session=session_name,
                            phone=resolved_phone,
                        )
                        if file_ok:
                            any_dispatched = True
                        else:
                            clear_inflight_bot_reply(chat_id, "__MEDIA__")
                            send_success = False

                    if send_success:
                        def _commit_rule_success_sync():
                            if any_dispatched:
                                record_send(chat_id, session_name=session_name)
                                record_reply_timestamp(chat_id)
                            update_queue_status(msg_id, "done")
                            user_turn = _build_saved_user_turn()
                            if context_enabled and user_turn and resp_text:
                                try:
                                    save_conversation_turn(chat_id, session_name, "user", user_turn, max_pairs=context_max_pairs)
                                    save_conversation_turn(chat_id, session_name, "assistant", resp_text, max_pairs=context_max_pairs)
                                except Exception as save_err:
                                    logging.warning(f"[context] Failed to save rule turns for {chat_id}: {save_err}")

                        await asyncio.to_thread(_commit_rule_success_sync)
                    else:
                        if any_dispatched:
                            await asyncio.to_thread(record_send, chat_id, session_name)
                            await asyncio.to_thread(record_reply_timestamp, chat_id)
                        logging.error(f"Failed to dispatch rule response/attachment for message {msg_id} via session [{session_name}]")
                        await asyncio.to_thread(update_queue_status, msg_id, "failed")

                elif ai_master_on:
                    logging.info(f"Hybrid Mode: Triggering AI response for message {msg_id} via session [{session_name}]")
                    await self._dispatch_ai_reply(
                        msg_id=msg_id,
                        chat_id=chat_id,
                        body=body,
                        session_name=session_name,
                        context_enabled=context_enabled,
                        context_max_pairs=context_max_pairs,
                        context_expiry_hours=context_expiry_hours,
                        quoted_body=quoted_body,
                        quoted_from_me=quoted_from_me,
                        prior_agent_context=prior_agent_context,
                        saved_user_turn=_build_saved_user_turn(),
                    )
                else:
                    logging.info(f"⚠️ NO RULE MATCHED for message {msg_id} ('{body[:60]}'). AI Master Switch is OFF.")
                    await asyncio.to_thread(update_queue_status, msg_id, "ignored")

        except Exception as msg_err:
            logging.error(f"Error processing message {msg_id}: {msg_err}")
            await asyncio.to_thread(update_queue_status, msg_id, "failed")

    async def _dispatch_ai_reply(
        self,
        msg_id: str,
        chat_id: str,
        body: str,
        session_name: str,
        context_enabled: bool,
        context_max_pairs: int,
        context_expiry_hours: int,
        quoted_body: str,
        quoted_from_me: bool,
        prior_agent_context: str,
        saved_user_turn: str,
    ) -> None:
        """Generates, guards, sends, and records a text AI reply."""
        history = []
        if context_enabled:
            try:
                history = await asyncio.to_thread(
                    get_conversation_history,
                    chat_id,
                    session_name,
                    context_max_pairs,
                    context_expiry_hours,
                )
            except Exception as hist_err:
                logging.warning(f"[context] Failed to load history for {chat_id}: {hist_err}")

        ai_reply = await generate_ai_response(
            sender_id=chat_id,
            inbound_body=body,
            session_name=session_name,
            conversation_history=history or None,
            quoted_body=quoted_body or None,
            quoted_from_me=quoted_from_me,
            prior_agent_context=prior_agent_context or None,
        )

        if not ai_reply or not ai_reply.strip():
            logging.info(f"AI response empty/failsafe for message {msg_id}. Message ignored cleanly.")
            await asyncio.to_thread(update_queue_status, msg_id, "ignored")
            return

        if await asyncio.to_thread(was_recently_sent_same_message, chat_id, ai_reply, 15.0):
            logging.info(f"🔁 Anti-repetition: Dropped duplicate AI response to {chat_id} ('{ai_reply[:40]}...')")
            await asyncio.to_thread(update_queue_status, msg_id, "ignored")
            return

        allowed, reason = await check_and_apply_rate_limit(chat_id, session_name=session_name)
        if not allowed:
            logging.warning(f"Rate governor blocked AI dispatch for {msg_id}: {reason}")
            await asyncio.to_thread(update_queue_status, msg_id, "failed")
            return

        register_inflight_bot_reply(chat_id, ai_reply)
        sent_ok = await self.waha_client.send_text(chat_id, ai_reply, session=session_name)
        if sent_ok:
            def _commit_ai_success_sync():
                record_send(chat_id, session_name=session_name)
                record_reply_timestamp(chat_id)
                update_queue_status(msg_id, "done")
                if context_enabled and saved_user_turn:
                    try:
                        save_conversation_turn(chat_id, session_name, "user", saved_user_turn, max_pairs=context_max_pairs)
                        save_conversation_turn(chat_id, session_name, "assistant", ai_reply, max_pairs=context_max_pairs)
                    except Exception as save_err:
                        logging.warning(f"[context] Failed to save turns for {chat_id}: {save_err}")

            await asyncio.to_thread(_commit_ai_success_sync)
        else:
            clear_inflight_bot_reply(chat_id, ai_reply)
            logging.error(f"Failed to dispatch AI reply for message {msg_id} via session [{session_name}]")
            await asyncio.to_thread(update_queue_status, msg_id, "failed")

    def stop(self):
        self.is_running = False
        self.notify_new_message()
