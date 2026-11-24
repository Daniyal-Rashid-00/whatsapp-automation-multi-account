import pytest
import sqlite3
import os
import tempfile
import database
from ai_engine import parse_ai_structured_response, sanitize_ai_reply


def test_truncated_json_refusal_fails_closed():
    """Screenshot 1 scenario: truncated refusal should_reply: false must never leak or reply."""
    raw = '{"should_reply": false, "confidence": 0.0'
    should_reply, conf, clean = parse_ai_structured_response(raw)
    assert should_reply is False
    assert clean == ""


def test_severely_truncated_json_fails_closed():
    """Severely truncated json fragments must fail closed and never be dispatched."""
    for raw in ['{"should', '{"', '{"should_reply":', '{"should_reply": true']:
        should_reply, conf, clean = parse_ai_structured_response(raw)
        assert should_reply is False
        assert clean == ""


def test_truncated_reply_without_closing_quote_fails_closed():
    """Screenshot 2 scenario: truncated reply cut off mid-string must fail closed rather than sending partial text."""
    raw = '{"should_reply": true, "confidence": 1.0, "reply": "Price 1650 and 200'
    should_reply, conf, clean = parse_ai_structured_response(raw)
    assert should_reply is False
    assert clean == ""


def test_valid_json_full_reply():
    """Valid complete JSON output should parse cleanly and return true."""
    raw = '{"should_reply": true, "confidence": 0.95, "reply": "Delivery charges flat 200 hain."}'
    should_reply, conf, clean = parse_ai_structured_response(raw)
    assert should_reply is True
    assert conf >= 0.80
    assert clean == "Delivery charges flat 200 hain."


def test_valid_json_silence():
    """Valid complete JSON refusal should return should_reply=False."""
    raw = '{"should_reply": false, "confidence": 0.0, "reply": ""}'
    should_reply, conf, clean = parse_ai_structured_response(raw)
    assert should_reply is False
    assert clean == ""


def test_valid_json_low_confidence():
    """Low confidence (< 0.80) should stay silent."""
    raw = '{"should_reply": true, "confidence": 0.65, "reply": "Shayad ho sakta hai."}'
    should_reply, conf, clean = parse_ai_structured_response(raw)
    assert should_reply is False
    assert clean == ""


def test_markdown_codeblock_wrapped_json():
    """Markdown codeblock ```json ... ``` should be extracted and parsed cleanly."""
    raw = '```json\n{"should_reply": true, "confidence": 0.98, "reply": "G bilkul customize ho jaye gi."}\n```'
    should_reply, conf, clean = parse_ai_structured_response(raw)
    assert should_reply is True
    assert clean == "G bilkul customize ho jaye gi."


def test_regex_recovery_with_missing_outer_brace():
    """If JSON has complete reply with closing quote but missing final brace, extract cleanly."""
    raw = '{"should_reply": true, "confidence": 0.95, "reply": "Total 1850 banega."'
    should_reply, conf, clean = parse_ai_structured_response(raw)
    assert should_reply is True
    assert clean == "Total 1850 banega."


def test_sanitize_ai_reply_blocks_json_leakage():
    """Zero-tolerance sanitizer must block any text containing JSON syntax or schema keys."""
    assert sanitize_ai_reply('{"should_reply": false, "confidence": 0.0') == ""
    assert sanitize_ai_reply('{"reply": "test"}') == ""
    assert sanitize_ai_reply('should_reply is true') == ""
    assert sanitize_ai_reply('confidence: 0.9') == ""
    assert sanitize_ai_reply('{ hello }') == ""


def test_sanitize_ai_reply_blocks_truncated_cannot_tokens():
    """Sanitizer must block standalone CAN, CANNOT, CANNOT_ANSWER."""
    assert sanitize_ai_reply('CAN') == ""
    assert sanitize_ai_reply('can') == ""
    assert sanitize_ai_reply('CANNOT') == ""
    assert sanitize_ai_reply('CANNOT_ANSWER') == ""


def test_plain_text_fallback_preserves_valid_customer_text():
    """Pure non-JSON text from legacy prompts should pass through cleanly."""
    raw = 'Delivery 3 sa 5 days me ho jaye gi.'
    should_reply, conf, clean = parse_ai_structured_response(raw)
    assert should_reply is True
    assert clean == "Delivery 3 sa 5 days me ho jaye gi."


def test_plain_text_fallback_rejects_residual_json():
    """Plain text fallback must reject any string with residual curly braces."""
    raw = 'Price is {1650} rupees'
    should_reply, conf, clean = parse_ai_structured_response(raw)
    assert should_reply is False
    assert clean == ""


def test_database_save_turn_guards_against_base64_and_json(tmp_path, monkeypatch):
    """Database save_conversation_turn must drop base64 image strings and raw JSON metadata."""
    test_db = str(tmp_path / "test_safety.db")
    monkeypatch.setenv("NEXUS_DB_PATH", test_db)
    database.init_db()

    chat = "test_customer@lid"
    session = "default"

    # Try saving base64 JPEG data
    database.save_conversation_turn(chat, session, "assistant", "/9j/4AAQSkZJRgABAQAAAQABAAD/4gHYSUNDX1BST0ZJTEUAAQEAAAHIAAAAAAQwAABtbnRyUkdCIFhZWiAH4AAB")
    # Try saving raw JSON metadata
    database.save_conversation_turn(chat, session, "assistant", '{"should_reply": false, "confidence": 0.0')
    # Try saving truncated CAN token
    database.save_conversation_turn(chat, session, "assistant", "CAN")
    # Save a genuine conversation turn
    database.save_conversation_turn(chat, session, "assistant", "G bilkul delivery charges 200 hain.")

    history = database.get_conversation_history(chat, session)
    assert len(history) == 1
    assert history[0]["content"] == "G bilkul delivery charges 200 hain."
