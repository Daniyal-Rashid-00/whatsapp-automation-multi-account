import json
import logging
import asyncio
import time
from typing import Dict, Any, Callable, Optional
from fastapi import FastAPI, Request, Response
import uvicorn

from database import (
    get_setting,
    is_message_duplicate,
    enqueue_inbound_message,
    set_human_takeover,
    is_bot_echo_message,
    is_number_excluded,
    remember_lid_mapping,
    save_conversation_turn
)

app = FastAPI(title="NexusAutomata Webhook Gateway")

# Ignore pre-launch historical sync older than 5 minutes before engine start;
# never drop live or delayed messages received after startup.
_WEBHOOK_LAUNCH_CUTOFF_TS = time.time() - 300.0

# Per-session status registry — supports multi-account (session_name -> status string)
_session_status_callback: Optional[Callable[[str, Dict[str, Any]], None]] = None
_message_enqueued_callback: Optional[Callable[[], None]] = None
_session_statuses: Dict[str, str] = {}  # session_name -> status

def set_session_status_callback(cb: Callable[[str, Dict[str, Any]], None]):
    global _session_status_callback
    _session_status_callback = cb

def set_message_enqueued_callback(cb: Callable[[], None]):
    global _message_enqueued_callback
    _message_enqueued_callback = cb

def get_current_session_status(session_name: str = None) -> str:
    """Returns the live status for a specific session, or 'STARTING' if unknown."""
    if session_name:
        return _session_statuses.get(session_name, "STARTING")
    # Legacy compatibility: return the first known session status or STARTING
    if _session_statuses:
        return next(iter(_session_statuses.values()))
    return "STARTING"

def get_all_session_statuses() -> Dict[str, str]:
    """Returns the full per-session status snapshot (session_name -> status)."""
    return dict(_session_statuses)

@app.get("/health")
async def health_check():
    return {"status": "ok", "sessions": _session_statuses}

@app.post("/webhook")
async def receive_webhook(request: Request):
    try:
        data = await request.json()
    except Exception as e:
        logging.error(f"Invalid JSON in webhook request: {e}")
        return Response(content="Invalid JSON", status_code=400)

    event_type = data.get("event")
    session = data.get("session", "default")
    payload = data.get("payload", {})

    # Handle session.status events
    if event_type == "session.status":
        status = payload.get("status") or data.get("status", "UNKNOWN")
        _session_statuses[session] = status  # Per-session update
        logging.info(f"Session status update: [{session}] → {status}")
        if _session_status_callback:
            _session_status_callback(status, payload)
        return {"status": "received"}

    # Handle message events (FR-08)
    if event_type == "message":
        message_id = payload.get("id")
        chat_id = payload.get("from")
        body = payload.get("body", "") or ""
        from_me = bool(payload.get("fromMe", False))
        msg_type = str(payload.get("type", "")).lower()
        has_media = bool(payload.get("hasMedia", False)) or msg_type in ("ptt", "audio", "voice", "image", "video", "document", "sticker")

        # Outbound message manually sent by Human VA triggers Human Takeover (including manual media/voice notes)
        if from_me:
            customer_chat_id = payload.get("to") or payload.get("chatId") or chat_id
            if customer_chat_id:
                def _handle_human_reply():
                    if body.strip():
                        if is_bot_echo_message(customer_chat_id, body):
                            return "ignored_bot_reply"
                    elif has_media:
                        if is_bot_echo_message(customer_chat_id, "__MEDIA__"):
                            return "ignored_bot_reply"

                    msg_timestamp = payload.get("t") or payload.get("timestamp")
                    is_historical = False
                    if msg_timestamp:
                        try:
                            if float(msg_timestamp) < _WEBHOOK_LAUNCH_CUTOFF_TS:
                                is_historical = True
                        except Exception:
                            pass

                    if not is_historical:
                        takeover_on = get_setting("human_takeover_enabled", "1") == "1"
                        if takeover_on:
                            try:
                                takeover_mins = float(get_setting("human_takeover_minutes", "60"))
                            except ValueError:
                                takeover_mins = 60.0
                            set_human_takeover(customer_chat_id, takeover_mins)
                            logging.info(f"🤝 Human agent manual reply to {customer_chat_id} via [{session}]. Bot auto-reply paused for {takeover_mins} mins.")

                        if body.strip() and msg_type not in ("ptt", "audio", "voice"):
                            trimmed_body = body.strip()
                            is_base64_media = (
                                trimmed_body.startswith(("/9j/", "data:image", "data:audio", "data:video", "data:application", "iVBORw0KGgo")) or
                                (len(trimmed_body) > 300 and " " not in trimmed_body[:150])
                            )
                            is_json_metadata = (
                                "{" in trimmed_body and ("should_reply" in trimmed_body or "confidence" in trimmed_body)
                            )
                            if is_base64_media:
                                logging.info(f"Skipping base64 media payload from history recording for {customer_chat_id}")
                            elif is_json_metadata:
                                logging.info(f"Skipping JSON metadata string from history recording for {customer_chat_id}")
                            else:
                                try:
                                    context_max_pairs = int(get_setting("ai_context_max_pairs", "3"))
                                    save_conversation_turn(
                                        chat_id=customer_chat_id,
                                        session_name=session or "default",
                                        role="assistant",
                                        content=trimmed_body,
                                        max_pairs=context_max_pairs
                                    )
                                    logging.info(f"📝 Saved human agent reply to AI history for {customer_chat_id} ('{trimmed_body[:35]}')")
                                except Exception as hist_err:
                                    logging.warning(f"Failed to record human turn in history: {hist_err}")
                    return "ignored_self"

                res = await asyncio.to_thread(_handle_human_reply)
                return {"status": res}
            return {"status": "ignored_self"}

        quoted_body = (payload.get("quotedBody") or "").strip()
        quote_tag = f", quoted: '{quoted_body[:40]}'" if quoted_body else ""
        logging.info(f"📩 Webhook received message {message_id} from {chat_id} (body: '{body[:60]}'{quote_tag}) via [{session}]")

        if not message_id or not chat_id:
            logging.warning("Received message payload without id or from")
            return {"status": "ignored_invalid"}

        if "@broadcast" in chat_id or chat_id == "status@broadcast":
            return {"status": "ignored_broadcast"}

        # Ignore inbound non-text messages (voice notes, silent media, empty placeholders)
        if not body.strip():
            status_tag = "ignored_media_no_body" if has_media else "ignored_empty"
            return {"status": status_tag}

        # Ignore historical phone-sync messages older than 5 minutes before launch;
        # never drop delayed messages received after startup.
        msg_timestamp = payload.get("timestamp") or payload.get("t")
        if msg_timestamp:
            try:
                if float(msg_timestamp) < _WEBHOOK_LAUNCH_CUTOFF_TS:
                    logging.info(f"⌛ Dropping pre-launch historical synced message {message_id}")
                    return {"status": "ignored_historical"}
            except Exception:
                pass

        sender_phone = payload.get("phone") or payload.get("realPhone") or ""
        real_phone = payload.get("realPhone") or ""
        raw_json = json.dumps(data)

        def _process_inbound_sync() -> str:
            ignore_groups = get_setting("ignore_groups", "1") == "1"
            if ignore_groups and (chat_id.endswith("@g.us") or "@g.us" in chat_id):
                logging.info(f"Ignore group filter active: dropped message from group {chat_id}")
                return "ignored_group"

            if "@lid" in chat_id and (real_phone or (sender_phone and not sender_phone.startswith(chat_id.split("@")[0]))):
                remember_lid_mapping(chat_id, real_phone or sender_phone)

            if (
                is_number_excluded(chat_id, session_name=session) or
                (sender_phone and is_number_excluded(sender_phone, session_name=session)) or
                (real_phone and is_number_excluded(real_phone, session_name=session))
            ):
                logging.info(f"🛡️ Ignored Numbers filter: Dropped message {message_id} from {chat_id} (phone: {sender_phone}) via [{session}] (Exemption active)")
                return "ignored_excluded_number"

            if is_message_duplicate(message_id):
                logging.info(f"Deduplication filter dropped repeat message: {message_id}")
                return "duplicate_dropped"

            success = enqueue_inbound_message(message_id, chat_id, body, raw_json, session_name=session)
            return "enqueued" if success else "enqueue_failed"

        result_status = await asyncio.to_thread(_process_inbound_sync)
        if result_status == "enqueued":
            logging.info(f"Message enqueued: {message_id} from {chat_id} via session [{session}]")
            if _message_enqueued_callback:
                try:
                    _message_enqueued_callback()
                except Exception as e:
                    logging.warning(f"Error calling message enqueued callback: {e}")
        return {"status": result_status}

    return {"status": "ignored_event"}

def run_webhook_server(host: str = "127.0.0.1", port: int = 8000):
    config = uvicorn.Config(app=app, host=host, port=port, log_level="warning")
    server = uvicorn.Server(config)
    server.run()
