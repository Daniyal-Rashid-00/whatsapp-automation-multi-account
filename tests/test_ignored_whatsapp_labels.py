import json
import subprocess
from unittest.mock import MagicMock, patch

import database
from database import init_db, clear_db, get_setting, set_setting, get_ignored_labels_config
from waha_client import WAHAClient


def test_ignored_labels_defaults_and_parsing(tmp_path, monkeypatch):
    test_db = str(tmp_path / "test_labels.db")
    monkeypatch.setenv("NEXUS_DB_PATH", test_db)
    init_db()

    # Default seeds 'Issue' enabled
    enabled, names = get_ignored_labels_config()
    assert enabled is True
    assert names == ["Issue"]

    # Handles mixed-case duplicates, commas, newlines, whitespace
    set_setting("ignored_label_names", " Issue, issue , ISSUE , Complaint\nVIP ")
    enabled, names = get_ignored_labels_config()
    assert enabled is True
    assert names == ["Issue", "Complaint", "VIP"]

    # Toggle OFF preserves list while returning enabled=False
    set_setting("ignored_labels_enabled", "0")
    enabled, names = get_ignored_labels_config()
    assert enabled is False
    assert names == ["Issue", "Complaint", "VIP"]


def test_waha_client_sync_ignored_labels_sync_posts_payload(tmp_path, monkeypatch):
    test_db = str(tmp_path / "test_waha_labels.db")
    monkeypatch.setenv("NEXUS_DB_PATH", test_db)
    init_db()
    set_setting("waha_url", "http://localhost:3001")
    set_setting("ignored_labels_enabled", "1")
    set_setting("ignored_label_names", "Issue, Complaint")

    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {"success": True, "totalIgnoredChats": 4}

    mock_client = MagicMock()
    mock_client.post.return_value = mock_resp
    mock_client.__enter__.return_value = mock_client
    mock_client.__exit__.return_value = None

    with patch("waha_client.httpx.Client", return_value=mock_client):
        res = WAHAClient().sync_ignored_labels_sync()

    assert res["success"] is True
    assert res["totalIgnoredChats"] == 4
    call_kwargs = mock_client.post.call_args.kwargs
    assert mock_client.post.call_args.args[0] == "http://localhost:3001/api/ignored-labels"
    assert call_kwargs["json"] == {"enabled": True, "labels": ["Issue", "Complaint"]}


def test_node_label_filter_logic_case_insensitive_and_lid_phone():
    script = """
    const assert = require('assert');
    const {
      normalizeLabelNames,
      applyIgnoredLabelSyncResult,
      isChatIgnoredByLabel,
    } = require('./wa_web_engine/label_filter');

    // Case-insensitive normalization ('ISSUE', 'Issue', 'issue')
    const names = normalizeLabelNames(['ISSUE', ' Issue ', 'issue', 'Complaint']);
    assert.strictEqual(names.size, 2);
    assert.strictEqual(names.has('issue'), true);
    assert.strictEqual(names.has('complaint'), true);

    const sessionObj = {};
    const count = applyIgnoredLabelSyncResult(sessionObj, {
      matchedLabelIds: ['642'],
      entries: [
        { jid: '123456789@lid', phone: '923001234567' },
        { jid: '923119876543@c.us', phone: '' },
      ],
    });
    assert.strictEqual(count, 2);

    const cfg = { enabled: true, names };
    // Matches by @lid JID directly
    assert.strictEqual(isChatIgnoredByLabel(sessionObj, cfg, '123456789@lid', null), true);
    // Matches by resolved phone even if message arrived with @c.us or @lid
    assert.strictEqual(isChatIgnoredByLabel(sessionObj, cfg, '999999@lid', '923001234567'), true);
    // Matches by @c.us JID directly
    assert.strictEqual(isChatIgnoredByLabel(sessionObj, cfg, '923119876543@c.us', null), true);
    // Non-labeled customer is NOT ignored
    assert.strictEqual(isChatIgnoredByLabel(sessionObj, cfg, '923009999999@c.us', '923009999999'), false);

    // Disabled toggle immediately stops ignoring
    assert.strictEqual(isChatIgnoredByLabel(sessionObj, { enabled: false, names }, '123456789@lid', '923001234567'), false);
    console.log('NODE_LABEL_FILTER_OK');
    """
    proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
    assert "NODE_LABEL_FILTER_OK" in proc.stdout
