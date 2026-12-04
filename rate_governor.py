import asyncio
import random
from typing import Tuple
from database import get_today_send_count, get_setting


async def check_and_apply_rate_limit(chat_id: str, session_name: str = "default") -> Tuple[bool, str]:
    """
    Evaluates per-account daily send cap and applies anti-ban delay/jitter before dispatch.
    NOTE: Actual send recording happens AFTER successful delivery in queue_processor.py.
    Returns (allowed: bool, reason: str).
    """
    def _check_cap() -> Tuple[bool, int, int, float, float]:
        try:
            daily_cap = int(get_setting("send_daily_cap", "800"))
        except ValueError:
            daily_cap = 800

        today_sends = 0
        if daily_cap > 0:
            today_sends = get_today_send_count(session_name=session_name)
            if today_sends >= daily_cap:
                return False, today_sends, daily_cap, 0.0, 0.0

        try:
            min_delay = max(0.0, float(get_setting("send_min_delay_seconds", "2.5")))
        except ValueError:
            min_delay = 2.5

        try:
            jitter = max(0.0, float(get_setting("send_jitter_seconds", "1.5")))
        except ValueError:
            jitter = 1.5

        return True, today_sends, daily_cap, min_delay, jitter

    allowed, today_sends, daily_cap, min_delay, jitter = await asyncio.to_thread(_check_cap)
    if not allowed:
        return False, f"Daily send cap reached for [{session_name}] ({today_sends}/{daily_cap})."

    sleep_time = max(0.0, min_delay + random.uniform(-jitter, jitter))
    if sleep_time > 0:
        await asyncio.sleep(sleep_time)

    return True, "OK"
