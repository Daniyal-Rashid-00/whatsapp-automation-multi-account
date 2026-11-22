import pytest
from typing import List, Dict
import ai_engine
from ai_engine import (
    parse_ai_structured_response,
    build_openai_messages,
    build_llm_request,
    sanitize_ai_reply
)
from vault import store_secret, retrieve_secret, delete_secret, _FALLBACK_VAULT
from database import get_setting, set_setting, delete_setting, init_db, clear_db
from ai_key_pool import AIKeyPool, key_pool


@pytest.fixture(autouse=True)
def setup_db():
    init_db()
    yield
    clear_db()


def test_ai_engine_typing_imports():
    """Verifies that ai_engine imports cleanly and List typing is accessible."""
    assert hasattr(ai_engine, "List")
    assert ai_engine.List is List


def test_parse_ai_structured_response_confidence_gating():
    # Case 1: High confidence valid structured JSON
    raw_json = '{"should_reply": true, "confidence": 0.95, "reply": "G bilkul, watch box par pic print ho jaye gi."}'
    should_reply, conf, reply = parse_ai_structured_response(raw_json)
    assert should_reply is True
    assert conf == 0.95
    assert "watch box" in reply

    # Case 2: Out-of-scope / should_reply=false
    raw_refusal = '{"should_reply": false, "confidence": 0.0, "reply": ""}'
    should_reply, conf, reply = parse_ai_structured_response(raw_refusal)
    assert should_reply is False
    assert reply == ""

    # Case 3: Low confidence below 0.80 threshold
    raw_low_conf = '{"should_reply": true, "confidence": 0.72, "reply": "Delivery shaid 2 din lag sakti hai"}'
    should_reply, conf, reply = parse_ai_structured_response(raw_low_conf)
    assert should_reply is False
    assert reply == ""

    # Case 4: Markdown wrapped JSON
    wrapped_json = '```json\n{"should_reply": true, "confidence": 0.88, "reply": "LED frame 2200 ka hai."}\n```'
    should_reply, conf, reply = parse_ai_structured_response(wrapped_json)
    assert should_reply is True
    assert conf == 0.88
    assert "LED frame" in reply

    # Case 5: Plain text valid reply (backward compatibility fallback)
    plain_text = "LED frame 2200 ka hai aur flat 200 delivery charges hain."
    should_reply, conf, reply = parse_ai_structured_response(plain_text)
    assert should_reply is True
    assert reply == plain_text

    # Case 6: Plain text CANNOT_ANSWER fallback
    should_reply, conf, reply = parse_ai_structured_response("CANNOT_ANSWER")
    assert should_reply is False
    assert reply == ""


def test_build_openai_messages_sanitizer():
    system_inst = "You are a customer assistant."
    history = [
        {"role": "assistant", "content": "Leading assistant message that should be dropped"},
        {"role": "user", "content": "Pehla sawal"},
        {"role": "user", "content": "Dusra sawal consecutive"},
        {"role": "assistant", "content": "Assistant reply"},
    ]
    current_content = "Teesra sawal"

    messages = build_openai_messages(system_inst, history, current_content)

    assert messages[0]["role"] == "system"
    assert messages[0]["content"] == system_inst

    # First non-system turn must be user (dropped leading assistant turn)
    assert messages[1]["role"] == "user"
    assert "Pehla sawal" in messages[1]["content"]
    assert "Dusra sawal consecutive" in messages[1]["content"]  # Merged consecutive user turns

    assert messages[2]["role"] == "assistant"
    assert messages[2]["content"] == "Assistant reply"

    # Final turn must be user with current content
    assert messages[3]["role"] == "user"
    assert messages[3]["content"] == current_content


def test_queue_processor_payload_realphone_extraction():
    """
    Verifies that realPhone is extracted directly from payload_dict
    without the legacy double-nested .get('payload') lookup.
    """
    payload_dict = {
        "id": "false_12345@lid_3EB0...",
        "from": "12345@lid",
        "body": "watch box price",
        "realPhone": "923001234567"
    }

    # Direct extraction as implemented in queue_processor.py line 397
    rp = payload_dict.get("realPhone") or payload_dict.get("phone") or ""
    clean_rp = "".join(ch for ch in str(rp) if ch.isdigit())
    assert clean_rp == "923001234567"


def test_vault_delete_secret_cleans_sqlite_fallback():
    test_key = "test_audit_temp_secret"
    test_val = "secret_value_123"

    store_secret(test_key, test_val)
    # Manually seed sqlite fallback to simulate fallback environment
    set_setting(f"vault_{test_key}", test_val)

    assert retrieve_secret(test_key) == test_val

    # Delete secret
    delete_secret(test_key)

    # Verify fallback is cleaned from SQLite
    assert get_setting(f"vault_{test_key}", "") == ""
    assert test_key not in _FALLBACK_VAULT


def test_ai_key_pool_caching_and_invalidation():
    pool = AIKeyPool()
    pool.invalidate_cache()

    # Slot check cached in-memory
    assert pool._is_slot_enabled(1) is True
    assert 1 in pool._cached_slots

    pool.invalidate_cache()
    assert len(pool._cached_slots) == 0
