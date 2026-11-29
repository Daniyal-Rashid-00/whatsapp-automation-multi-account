import asyncio
import json
import pytest
from unittest.mock import patch, MagicMock, AsyncMock

import database
from database import (
    init_db,
    clear_db,
    register_inflight_bot_reply,
    clear_inflight_bot_reply,
    is_bot_echo_message,
    save_conversation_turn,
    record_reply_timestamp,
)
from queue_processor import _should_prefilter_message
from rule_engine import match_inbound_message
import ai_engine
from ai_engine import build_llm_request, generate_ai_response, key_pool


@pytest.fixture(autouse=True)
def setup_clean_db():
    init_db()
    clear_db()
    yield
    clear_db()


def test_prefilter_drops_unambiguous_color_selections_only():
    # Pure color selections without questions should drop cleanly in 0ms
    assert _should_prefilter_message("White", is_voice=False) is not None
    assert _should_prefilter_message("black", is_voice=False) is not None
    assert _should_prefilter_message("Black main", is_voice=False) is not None
    assert _should_prefilter_message("White color", is_voice=False) is not None
    assert _should_prefilter_message("Colour white", is_voice=False) is not None
    assert _should_prefilter_message("Off white", is_voice=False) is not None

    # Color questions and inquiries MUST NOT be dropped
    assert _should_prefilter_message("White ha?", is_voice=False) is None
    assert _should_prefilter_message("Shawal colors kon sa ha?", is_voice=False) is None
    assert _should_prefilter_message("Black milega kya?", is_voice=False) is None
    assert _should_prefilter_message("Aur color available hain", is_voice=False) is None
    assert _should_prefilter_message("Black colar ho or gold colar k name ho", is_voice=False) is None


def test_bot_echo_guard_handles_race_without_dropping_human_followups():
    chat_id = "923001234567@c.us"
    bot_msg = "Complete Address detail\n\nCity -\nArea-"
    human_followup = "shawal black ya white?"

    # Simulate pre-send registration right before WAHA send_text HTTP returns
    register_inflight_bot_reply(chat_id, bot_msg)
    assert is_bot_echo_message(chat_id, bot_msg) is True

    # Distinct manual human message sent 1 second later MUST NOT be treated as bot echo
    assert is_bot_echo_message(chat_id, human_followup) is False

    # Clearing marker if dispatch failed removes echo match when DB wasn't saved
    clear_inflight_bot_reply(chat_id, bot_msg)
    assert is_bot_echo_message(chat_id, bot_msg) is False

    # Once saved in DB history, 2-minute echo protection detects exact bot repeat
    save_conversation_turn(chat_id, "default", "assistant", bot_msg)
    assert is_bot_echo_message(chat_id, bot_msg) is True
    assert is_bot_echo_message(chat_id, human_followup) is False

    # Media attachments fallback still respects bot reply timestamp
    record_reply_timestamp(chat_id)
    assert is_bot_echo_message(chat_id, "__MEDIA__") is True


def test_rule_isolation_ignores_quoted_shawl_text():
    rules = [
        {
            "id": 195,
            "rule_name": "Men Shawl",
            "matching_operator": "Contains",
            "keyword_payload": "Personalized MEN Shawl, shwal ki price",
            "response_message": "2550 and 200 delivery",
            "account_target": "ALL",
            "is_enabled": 1,
        }
    ]
    # Matching ONLY customer's actual body ('White'), not the quoted product card/question
    assert match_inbound_message("White", rules, session_name="account_hg") is None


def test_build_llm_request_includes_quoted_and_leading_agent_context():
    req = build_llm_request(
        rules_context="- Topic: LED Frame | Price: 2150 + 200",
        context_box_text="Test prompt",
        sender_id="12345@lid",
        source_hint=None,
        inbound_body="Price",
        model_id="gemini-3.5-flash-lite",
        quoted_body="Led Lights photo Frame",
        quoted_from_me=True,
        prior_agent_context="Send name",
        leading_assistant_turns=["shawal black ya white?"],
    )
    user_text = req["messages"][0]["content"]
    assert "shawal black ya white?" in user_text
    assert "Send name" in user_text
    assert 'quoted message]: "Led Lights photo Frame"' in user_text
    assert 'Customer message: "Price"' in user_text
    assert "QUESTIONS VS CUSTOMER SELECTIONS" in req["system_instruction"]


def test_generate_ai_response_preserves_leading_assistant_turns_and_sends_response_schema():
    captured_payloads = []

    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {
        "candidates": [
            {
                "finishReason": "STOP",
                "content": {
                    "parts": [{"text": json.dumps({"should_reply": False, "confidence": 0.0, "reply": ""})}]
                },
            }
        ]
    }

    async def fake_post(url, json=None, headers=None, timeout=None):
        captured_payloads.append(json)
        return mock_resp

    mock_client = MagicMock()
    mock_client.post = AsyncMock(side_effect=fake_post)

    # History contains ONLY leading assistant turns (which previously got dropped!)
    history = [
        {"role": "assistant", "content": "Complete Address detail..."},
        {"role": "assistant", "content": "shawal black ya white?"},
    ]

    with patch.object(key_pool, "get_gemini_keys", return_value=["fake-key-1"]), \
         patch.object(key_pool, "get_next_gemini_key", return_value="fake-key-1"), \
         patch("ai_engine.get_shared_async_client", return_value=mock_client):

        reply = asyncio.run(
            generate_ai_response(
                sender_id="12345@lid",
                inbound_body="White",
                session_name="account_hg",
                conversation_history=history,
                quoted_body="shawal black ya white?",
                quoted_from_me=True,
            )
        )

    assert reply == ""
    assert len(captured_payloads) == 1
    sent = captured_payloads[0]

    # Verify schema enforcement is sent to Gemini
    gen_cfg = sent["generationConfig"]
    assert gen_cfg["response_mime_type"] == "application/json"
    assert gen_cfg["response_schema"]["type"] == "OBJECT"

    # Verify first turn is 'user' (schema compliant) AND still preserved the leading assistant context & quote!
    assert sent["contents"][0]["role"] == "user"
    prompt_text = sent["contents"][0]["parts"][0]["text"]
    assert "shawal black ya white?" in prompt_text
    assert 'quoted message]: "shawal black ya white?"' in prompt_text
    assert 'Customer message: "White"' in prompt_text


def test_queue_pipeline_prefilters_color_and_routes_quoted_price():
    from queue_processor import DurableQueueProcessor

    database.set_setting("ai_master_enabled", "1")
    database.set_setting("rules_master_enabled", "1")
    database.set_setting("ai_operating_mode", "hybrid")
    database.set_setting("ai_context_enabled", "1")

    qp = DurableQueueProcessor()
    qp.waha_client = MagicMock()
    qp.waha_client.send_text = AsyncMock(return_value=True)

    # 1. Pure color reply quoting agent question -> 0ms prefilter drop, 0 AI calls, 0 WAHA sends
    msg_white = {
        "message_id": "m_white_1",
        "chat_id": "cust1@lid",
        "body": "White",
        "session_name": "account_hg",
        "raw_payload": json.dumps({
            "event": "message",
            "session": "account_hg",
            "payload": {
                "id": "m_white_1",
                "from": "cust1@lid",
                "body": "White",
                "quotedBody": "shawal black ya white?",
                "quotedFromMe": True,
            },
        }),
    }
    database.enqueue_inbound_message("m_white_1", "cust1@lid", "White", msg_white["raw_payload"], session_name="account_hg")

    with patch("queue_processor.generate_ai_response", new_callable=AsyncMock) as mock_ai:
        asyncio.run(qp._execute_message_pipeline(msg_white))
        assert mock_ai.call_count == 0
        assert qp.waha_client.send_text.call_count == 0

    # 2. 'Price' quoting 'Led Lights photo Frame' -> bypasses prefilter, passes quotedBody to AI, records quoted context
    msg_price = {
        "message_id": "m_price_1",
        "chat_id": "cust1@lid",
        "body": "Price",
        "session_name": "account_hg",
        "raw_payload": json.dumps({
            "event": "message",
            "session": "account_hg",
            "payload": {
                "id": "m_price_1",
                "from": "cust1@lid",
                "body": "Price",
                "quotedBody": "Led Lights photo Frame",
                "quotedFromMe": True,
            },
        }),
    }
    database.enqueue_inbound_message("m_price_1", "cust1@lid", "Price", msg_price["raw_payload"], session_name="account_hg")

    with patch("queue_processor.generate_ai_response", new_callable=AsyncMock, return_value="2150 aur 200 delivery charges, total 2350.") as mock_ai:
        asyncio.run(qp._execute_message_pipeline(msg_price))
        assert mock_ai.call_count == 1
        assert mock_ai.call_args.kwargs["quoted_body"] == "Led Lights photo Frame"
        assert mock_ai.call_args.kwargs["quoted_from_me"] is True
        assert qp.waha_client.send_text.call_count == 1

    history = database.get_conversation_history("cust1@lid", "account_hg")
    assert len(history) == 2
    assert history[0]["content"] == '[Quoted: "Led Lights photo Frame"] Price'
    assert history[1]["content"] == "2150 aur 200 delivery charges, total 2350."

