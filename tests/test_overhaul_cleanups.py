import asyncio
import inspect
import pytest
from fastapi.testclient import TestClient

import database
import rate_governor
import webhook_server
from ai_engine import sanitize_ai_reply, parse_ai_structured_response
from queue_processor import _should_prefilter_message


@pytest.fixture(autouse=True)
def isolated_db(tmp_path, monkeypatch):
    db_file = tmp_path / "test_overhaul.db"
    monkeypatch.setenv("NEXUS_DB_PATH", str(db_file))
    database.init_db()
    database.clear_db()
    yield
    database.clear_db()


def test_sanitize_ai_reply_allows_confidence_word_and_blocks_json_leak():
    assert sanitize_ai_reply("Wear it with confidence!") == "Wear it with confidence!"
    assert sanitize_ai_reply("Our confidence in product quality is 100%.") == "Our confidence in product quality is 100%."

    # Raw structured JSON or metadata fragments must still be blocked
    assert sanitize_ai_reply('{"should_reply": true, "confidence": 0.92, "reply": "Price 2500"}') == ""
    assert sanitize_ai_reply('"confidence": 0.92') == ""

    # parse_ai_structured_response extracts valid reply while leaving plain confidence intact
    should_reply, conf, clean = parse_ai_structured_response(
        '{"should_reply": true, "confidence": 0.95, "reply": "Wear our jacket with confidence, price is Rs 3500."}'
    )
    assert should_reply is True
    assert conf == 0.95
    assert "confidence" in clean


def test_prefilter_inquiry_words_and_removed_is_voice_param():
    sig = inspect.signature(_should_prefilter_message)
    assert "is_voice" not in sig.parameters

    # Roman-Urdu inquiry verbs must NEVER be filtered out
    assert _should_prefilter_message("rate bhej do") is None
    assert _should_prefilter_message("pictures bhejwa dein") is None
    assert _should_prefilter_message("chahiye black wall clock") is None

    # Acknowledgements and full postal addresses still filtered
    assert _should_prefilter_message("ok") == "pure acknowledgement"
    assert _should_prefilter_message("house 14 street 2 near bilal masjid lahore 03001234567") is not None


def test_per_account_rate_governor_unlimited_and_send_log_survival():
    database.set_setting("send_daily_cap", "2")
    database.set_setting("send_min_delay_seconds", "0")
    database.set_setting("send_jitter_seconds", "0")

    database.record_send("923001111111@c.us", session_name="account_gc")
    database.record_send("923002222222@c.us", session_name="account_gc")

    assert database.get_today_send_count("account_gc") == 2
    assert database.get_today_send_count("account_hg") == 0

    # Cap exhausted only on account_gc, NOT on account_hg
    allowed_gc, reason_gc = asyncio.run(rate_governor.check_and_apply_rate_limit("923003333333@c.us", session_name="account_gc"))
    allowed_hg, reason_hg = asyncio.run(rate_governor.check_and_apply_rate_limit("923003333333@c.us", session_name="account_hg"))
    assert allowed_gc is False
    assert "account_gc" in reason_gc
    assert allowed_hg is True
    assert reason_hg == "OK"

    # Setting cap to 0 enables Unlimited mode
    database.set_setting("send_daily_cap", "0")
    allowed_unlimited, _ = asyncio.run(rate_governor.check_and_apply_rate_limit("923003333333@c.us", session_name="account_gc"))
    assert allowed_unlimited is True

    # Startup queue reset preserves today's send_log rows while clearing stale inbound queue
    database.enqueue_inbound_message("stale-1", "923001111111@c.us", "hello", "{}", session_name="account_gc")
    database.reset_session_queue_on_startup()
    assert database.get_today_send_count("account_gc") == 2
    assert database.get_queue_metrics()["pending"] == 0


def test_get_all_rules_bulk_loads_attachments():
    r1 = database.add_rule(
        name="Rule One",
        operator="Contains",
        keyword="price",
        response="Rs 1500",
        attachments=[
            {"file_name": "a.jpg", "local_file_path": "/tmp/a.jpg", "mime_type": "image/jpeg", "media_caption": "Front"},
            {"file_name": "b.jpg", "local_file_path": "/tmp/b.jpg", "mime_type": "image/jpeg", "media_caption": "Back"},
        ],
        account_target="",
    )
    r2 = database.add_rule(
        name="Rule Two",
        operator="=",
        keyword="hi",
        response="Hello",
        attachments=[],
        account_target="account_gc",
    )

    rules = database.get_all_rules()
    by_id = {r["id"]: r for r in rules}
    assert by_id[r1]["account_target"] == "ALL"
    assert [a["file_name"] for a in by_id[r1]["attachments"]] == ["a.jpg", "b.jpg"]
    assert by_id[r2]["account_target"] == "account_gc"
    assert by_id[r2]["attachments"] == []


def test_webhook_ignores_voice_and_5min_cutoff_but_keeps_human_takeover():
    client = TestClient(webhook_server.app)

    # 1. Inbound voice note -> ignored without enqueueing
    resp_voice = client.post("/webhook", json={
        "event": "message",
        "session": "account_gc",
        "payload": {
            "id": "voice-msg-1",
            "from": "923001112233@c.us",
            "body": "",
            "type": "ptt",
            "hasMedia": True,
            "fromMe": False,
            "timestamp": webhook_server._WEBHOOK_LAUNCH_CUTOFF_TS + 60,
        },
    })
    assert resp_voice.status_code == 200
    assert resp_voice.json()["status"] == "ignored_media_no_body"

    # 2. Historical message older than launch - 5 mins -> ignored
    resp_old = client.post("/webhook", json={
        "event": "message",
        "session": "account_gc",
        "payload": {
            "id": "old-msg-1",
            "from": "923001112233@c.us",
            "body": "price?",
            "fromMe": False,
            "timestamp": webhook_server._WEBHOOK_LAUNCH_CUTOFF_TS - 30,
        },
    })
    assert resp_old.status_code == 200
    assert resp_old.json()["status"] == "ignored_historical"

    # 3. Live / post-launch message -> enqueued
    resp_live = client.post("/webhook", json={
        "event": "message",
        "session": "account_gc",
        "payload": {
            "id": "live-msg-1",
            "from": "923001112233@c.us",
            "body": "price?",
            "fromMe": False,
            "timestamp": webhook_server._WEBHOOK_LAUNCH_CUTOFF_TS + 120,
        },
    })
    assert resp_live.status_code == 200
    assert resp_live.json()["status"] == "enqueued"

    # 4. Human VA manual voice/media outbound reply still triggers Human Takeover
    database.set_setting("human_takeover_enabled", "1")
    database.set_setting("human_takeover_minutes", "10")
    resp_va = client.post("/webhook", json={
        "event": "message",
        "session": "account_gc",
        "payload": {
            "id": "va-voice-1",
            "to": "923009998877@c.us",
            "from": "923009998877@c.us",
            "body": "",
            "type": "ptt",
            "hasMedia": True,
            "fromMe": True,
            "timestamp": webhook_server._WEBHOOK_LAUNCH_CUTOFF_TS + 150,
        },
    })
    assert resp_va.status_code == 200
    assert database.is_human_takeover_active("923009998877@c.us") is True


def test_ui_accounts_reload_imports_and_ai_model_not_overwritten():
    from PyQt6.QtWidgets import QApplication
    import ui.pages.accounts_page as accounts_page_mod
    from ui.pages.ai_page import AIPage

    app = QApplication.instance() or QApplication([])
    assert hasattr(accounts_page_mod, "WAHAClient")
    assert hasattr(accounts_page_mod, "logging")

    database.set_setting("ai_model_name", "gemini-2.5-flash")
    ai_page = AIPage()
    try:
        assert ai_page.txt_model_id.text() == "gemini-2.5-flash"
        assert not hasattr(ai_page, "tog_voice")
    finally:
        ai_page.close()
        ai_page.deleteLater()

    acc_page = accounts_page_mod.AccountsPage()
    try:
        assert hasattr(acc_page, "_reload_session_action")
        assert not hasattr(acc_page, "qr_requested")
    finally:
        acc_page.refresh_timer.stop()
        acc_page.close()
        acc_page.deleteLater()
    app.processEvents()


def test_startup_preserves_recent_dedup_and_ignored_numbers_ram_cache():
    assert database.is_message_duplicate("dedup-keep-1") is False
    assert database.is_message_duplicate("dedup-keep-1") is True
    database.reset_session_queue_on_startup()
    # Recent dedup entries must survive restart to avoid duplicate replies in the 5-min cutoff window
    assert database.is_message_duplicate("dedup-keep-1") is True

    ok, _ = database.add_excluded_number("03001112233", "Test Blocked")
    assert ok is True
    assert database.is_number_excluded("923001112233@c.us") is True

    database.set_setting("ignored_numbers_enabled", "0")
    assert database.is_number_excluded("923001112233@c.us") is False

    database.set_setting("ignored_numbers_enabled", "1")
    assert database.is_number_excluded("923001112233@c.us") is True


def test_vault_dpapi_fallback_and_exit_preserves_send_log(monkeypatch):
    import os
    from pathlib import Path
    import vault

    monkeypatch.setattr(vault, "KEYRING_AVAILABLE", False)
    vault._FALLBACK_VAULT.clear()

    ref = "test_dpapi_secret"
    secret = "my-super-secret-token-123"
    assert vault.store_secret(ref, secret) is True

    raw_db = database.get_setting(f"vault_{ref}", "")
    if os.name == "nt":
        assert raw_db.startswith("dpapi:")
        assert secret not in raw_db

    vault._FALLBACK_VAULT.clear()
    assert vault.retrieve_secret(ref) == secret
    assert vault.delete_secret(ref) is True
    assert database.get_setting(f"vault_{ref}", "") == ""

    main_win_src = (Path(__file__).resolve().parents[1] / "main_window.py").read_text(encoding="utf-8")
    close_section = main_win_src.split("def closeEvent(self, event):", 1)[1]
    assert "clear_activity_logs" not in close_section
    assert "refresh_timer.stop()" in close_section


def test_exit_studio_button_and_settings_tab_wiring(monkeypatch):
    from unittest.mock import MagicMock
    from PyQt6.QtWidgets import QApplication
    import main_window
    from queue_processor import DurableQueueProcessor

    app = QApplication.instance() or QApplication([])
    mock_stop = MagicMock(return_value=True)
    monkeypatch.setattr(main_window.WAHALauncher, "stop_waha_engine", mock_stop)

    qp = DurableQueueProcessor(max_concurrent_workers=1)
    qp.is_running = True
    win = main_window.MainWindow(queue_processor=qp)
    try:
        database.add_account("account_new_1", "New Line #1")
        win._on_page_changed(6)
        acc_items = [win.page_settings.cmb_ign_target.itemData(i) for i in range(win.page_settings.cmb_ign_target.count())]
        assert "account_new_1" in acc_items

        # Simulate clicking Sidebar 'Exit Studio' button
        win.sidebar.btn_exit.click()
        app.processEvents()
        assert qp.is_running is False
        assert not win.timer.isActive()
        assert not win.page_accounts.refresh_timer.isActive()
        mock_stop.assert_called_once()
    finally:
        win.deleteLater()
        app.processEvents()
