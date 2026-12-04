import json
import os
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import database
from waha_client import WAHAClient
from waha_launcher import WAHALauncher


REPO_ROOT = Path(__file__).resolve().parent.parent
RESILIENCE_JS = REPO_ROOT / "wa_web_engine" / "session_resilience.js"
SERVER_JS = REPO_ROOT / "wa_web_engine" / "server.js"


def _run_node(script: str) -> dict:
    proc = subprocess.run(
        ["node", "-e", script],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    assert proc.returncode == 0, f"Node failed:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}"
    last_line = [ln for ln in proc.stdout.strip().splitlines() if ln.strip()][-1]
    return json.loads(last_line)


def test_node_leveldb_crc_validation_and_torn_tail_repair(tmp_path):
    res = _run_node(
        f"""
        const fs = require('fs');
        const path = require('path');
        const mod = require({json.dumps(str(RESILIENCE_JS))});

        function makeLogRecord(type, payloadBuf) {{
          const headerAndType = Buffer.concat([Buffer.from([type]), payloadBuf]);
          const masked = mod.maskCrc(mod.crc32c(headerAndType));
          const hdr = Buffer.alloc(7);
          hdr.writeUInt32LE(masked >>> 0, 0);
          hdr.writeUInt16LE(payloadBuf.length, 4);
          hdr[6] = type;
          return Buffer.concat([hdr, payloadBuf]);
        }}

        (async () => {{
          const root = {json.dumps(str(tmp_path))};
          const profileDir = path.join(root, 'sessions', 'session-t1');
          const backupDir = path.join(root, 'sessions_backup');
          const qDir = path.join(root, 'sessions_quarantine');
          const idbDir = path.join(profileDir, 'Default', 'IndexedDB', 'https_web.whatsapp.com_0.indexeddb.leveldb');
          const lsDir = path.join(profileDir, 'Default', 'Local Storage', 'leveldb');
          fs.mkdirSync(idbDir, {{ recursive: true }});
          fs.mkdirSync(lsDir, {{ recursive: true }});

          // Write valid MANIFEST and logs
          const manifestRec = makeLogRecord(1, Buffer.from('leveldb-manifest-entry-1'));
          fs.writeFileSync(path.join(idbDir, 'CURRENT'), 'MANIFEST-000001\\n');
          fs.writeFileSync(path.join(idbDir, 'MANIFEST-000001'), manifestRec);
          fs.writeFileSync(path.join(lsDir, 'CURRENT'), 'MANIFEST-000001\\n');
          fs.writeFileSync(path.join(lsDir, 'MANIFEST-000001'), manifestRec);

          const rec1 = makeLogRecord(1, Buffer.from('noise-keypair-valid-record'));
          const rec2 = makeLogRecord(1, Buffer.from('signal-prekey-valid-record'));
          const validLog = Buffer.concat([rec1, rec2]);
          const logPath = path.join(idbDir, '000005.log');
          fs.writeFileSync(logPath, validLog);

          const cleanCheck = await mod.validateAndRepairSessionProfile(profileDir, backupDir, 't1', {{ quarantineBaseDir: qDir }});

          // Append torn incomplete power-outage tail bytes
          const tornTail = Buffer.from([0x12, 0x34, 0x56, 0x78, 0x99, 0x00, 0x01, 0xaa, 0xbb]);
          fs.writeFileSync(logPath, Buffer.concat([validLog, tornTail]));

          const repairCheck = await mod.validateAndRepairSessionProfile(profileDir, backupDir, 't1', {{ quarantineBaseDir: qDir }});
          const afterSize = fs.statSync(logPath).size;
          const postCheck = await mod.validateAndRepairSessionProfile(profileDir, backupDir, 't1', {{ quarantineBaseDir: qDir }});

          console.log(JSON.stringify({{
            cleanAction: cleanCheck.action,
            repairAction: repairCheck.action,
            validLen: validLog.length,
            afterSize,
            postAction: postCheck.action,
            quarantined: fs.existsSync(qDir) && fs.readdirSync(qDir).length >= 1
          }}));
        }})();
        """
    )
    assert res["cleanAction"] == "healthy"
    assert res["repairAction"] == "tail_truncated"
    assert res["afterSize"] == res["validLen"]
    assert res["postAction"] == "healthy"
    assert res["quarantined"] is True


def test_node_ab_backup_and_wiped_idb_protection_and_recovery(tmp_path):
    res = _run_node(
        f"""
        const fs = require('fs');
        const path = require('path');
        const mod = require({json.dumps(str(RESILIENCE_JS))});

        function makeLogRecord(type, payloadBuf) {{
          const headerAndType = Buffer.concat([Buffer.from([type]), payloadBuf]);
          const masked = mod.maskCrc(mod.crc32c(headerAndType));
          const hdr = Buffer.alloc(7);
          hdr.writeUInt32LE(masked >>> 0, 0);
          hdr.writeUInt16LE(payloadBuf.length, 4);
          hdr[6] = type;
          return Buffer.concat([hdr, payloadBuf]);
        }}

        (async () => {{
          const root = {json.dumps(str(tmp_path))};
          const profileDir = path.join(root, 'sessions', 'session-gc');
          const backupDir = path.join(root, 'sessions_backup');
          const qDir = path.join(root, 'sessions_quarantine');
          const idbDir = path.join(profileDir, 'Default', 'IndexedDB', 'https_web.whatsapp.com_0.indexeddb.leveldb');
          const lsDir = path.join(profileDir, 'Default', 'Local Storage', 'leveldb');
          fs.mkdirSync(idbDir, {{ recursive: true }});
          fs.mkdirSync(lsDir, {{ recursive: true }});

          const manifestRec = makeLogRecord(1, Buffer.from('manifest-entry'));
          fs.writeFileSync(path.join(idbDir, 'CURRENT'), 'MANIFEST-000001\\n');
          fs.writeFileSync(path.join(idbDir, 'MANIFEST-000001'), manifestRec);
          fs.writeFileSync(path.join(idbDir, '000010.ldb'), Buffer.alloc(3 * 1024 * 1024, 0x41));
          fs.writeFileSync(path.join(idbDir, '000011.log'), makeLogRecord(1, Buffer.from('active-log')));
          fs.writeFileSync(path.join(lsDir, 'CURRENT'), 'MANIFEST-000001\\n');
          fs.writeFileSync(path.join(lsDir, 'MANIFEST-000001'), manifestRec);

          // Commit slot_a, then slot_b
          const bk1 = await mod.commitColdSessionBackup(profileDir, backupDir, 'gc');
          const bk2 = await mod.commitColdSessionBackup(profileDir, backupDir, 'gc');

          // Corrupt slot_b MANIFEST while pointer points to slot_b -> failover to slot_a
          const slotBManifest = path.join(backupDir, 'session-gc', 'slot_b', 'Default', 'IndexedDB', 'https_web.whatsapp.com_0.indexeddb.leveldb', 'MANIFEST-000001');
          fs.writeFileSync(slotBManifest, Buffer.from('corrupt-bytes'));

          // Simulate Chrome wiping IndexedDB down to tiny empty DB (< 64 KB & <= 1 LDB)
          fs.unlinkSync(path.join(idbDir, '000010.ldb'));
          fs.writeFileSync(path.join(idbDir, '000011.log'), makeLogRecord(1, Buffer.from('tiny')));

          const refusedOverwrite = await mod.commitColdSessionBackup(profileDir, backupDir, 'gc');
          const recovered = await mod.validateAndRepairSessionProfile(profileDir, backupDir, 'gc', {{ quarantineBaseDir: qDir }});
          const ldbRestored = fs.existsSync(path.join(idbDir, '000010.ldb'));

          console.log(JSON.stringify({{
            bk1Slot: bk1.slot,
            bk2Slot: bk2.slot,
            refusedReason: refusedOverwrite.reason,
            recoveredAction: recovered.action,
            ldbRestored
          }}));
        }})();
        """
    )
    assert res["bk1Slot"] == "slot_a"
    assert res["bk2Slot"] == "slot_b"
    assert res["refusedReason"] == "refusing_to_overwrite_healthy_backup_with_shrunk_idb"
    assert res["recoveredAction"] == "restored_wiped_idb"
    assert res["ldbRestored"] is True


def test_node_resilient_local_auth_blocks_spurious_logout_wipe(tmp_path):
    res = _run_node(
        f"""
        const fs = require('fs');
        const path = require('path');
        const {{ ResilientLocalAuth }} = require({json.dumps(str(RESILIENCE_JS))});

        (async () => {{
          const dataPath = {json.dumps(str(tmp_path))};
          let blocked = false;
          const auth = new ResilientLocalAuth({{
            clientId: 'acct1',
            dataPath,
            onAutoLogoutBlocked: () => {{ blocked = true; }}
          }});
          auth.setup({{ options: {{ puppeteer: {{}} }} }});
          await auth.beforeBrowserInitialized();
          const sentinel = path.join(auth.userDataDir, 'keep.txt');
          fs.writeFileSync(sentinel, 'keys');

          // Spurious post_logout=1 trigger (allowExplicitLogout is false)
          await auth.logout();
          const existsAfterSpurious = fs.existsSync(sentinel);

          // Explicit user logout trigger
          auth.allowExplicitLogout = true;
          await auth.logout();
          const existsAfterExplicit = fs.existsSync(auth.userDataDir);

          console.log(JSON.stringify({{
            blocked,
            blockedCount: auth.blockedLogoutCount,
            existsAfterSpurious,
            existsAfterExplicit
          }}));
        }})();
        """
    )
    assert res["blocked"] is True
    assert res["blockedCount"] == 1
    assert res["existsAfterSpurious"] is True
    assert res["existsAfterExplicit"] is False


def test_node_chrome_config_storage_persist_and_cache_prune(tmp_path):
    res = _run_node(
        f"""
        const fs = require('fs');
        const path = require('path');
        const mod = require({json.dumps(str(RESILIENCE_JS))});

        (async () => {{
          // 1. Verify natural Chrome Puppeteer flags and protocolTimeout
          const popts = mod.createPuppeteerClientOptions();

          // 2. Verify storage.persist stub AND Dark Mode default when unset, preserving explicit light mode
          const origNavDesc = Object.getOwnPropertyDescriptor(globalThis, 'navigator');
          const origWinDesc = Object.getOwnPropertyDescriptor(globalThis, 'window');
          const storeFresh = new Map();
          const makeLs = (store) => ({{
            getItem: (k) => (store.has(k) ? store.get(k) : null),
            setItem: (k, v) => {{ store.set(k, String(v)); }},
          }});
          Object.defineProperty(globalThis, 'navigator', {{
            value: {{
              storage: {{
                persist: async () => false,
                persisted: async () => false,
              }}
            }},
            configurable: true,
            writable: true,
          }});
          Object.defineProperty(globalThis, 'window', {{
            value: {{ localStorage: makeLs(storeFresh) }},
            configurable: true,
            writable: true,
          }});
          mod.getBrowserInitScript()();
          const freshTheme = storeFresh.get('theme');
          const freshSysTheme = storeFresh.get('system-theme-mode');

          const storeLight = new Map([['theme', '"light"']]);
          Object.defineProperty(globalThis, 'window', {{
            value: {{ localStorage: makeLs(storeLight) }},
            configurable: true,
            writable: true,
          }});
          mod.getBrowserInitScript()();
          const preservedTheme = storeLight.get('theme');

          const persistGranted = await globalThis.navigator.storage.persist();
          const persistedGranted = await globalThis.navigator.storage.persisted();
          if (origNavDesc) Object.defineProperty(globalThis, 'navigator', origNavDesc);
          if (origWinDesc) Object.defineProperty(globalThis, 'window', origWinDesc);
          else delete globalThis.window;

          // 3. Verify async cache pruning preserves only 5 newest .html files
          const cacheDir = path.join({json.dumps(str(tmp_path))}, '.wwebjs_cache');
          fs.mkdirSync(cacheDir, {{ recursive: true }});
          for (let i = 0; i < 12; i++) {{
            const fp = path.join(cacheDir, `2.3000.${{1000 + i}}.html`);
            fs.writeFileSync(fp, 'html');
            const t = (Date.now() / 1000) - (100 - i);
            fs.utimesSync(fp, t, t);
          }}
          const removed = await mod.pruneWwebjsCache(cacheDir, 5);
          const remaining = fs.readdirSync(cacheDir).sort();

          console.log(JSON.stringify({{
            protocolTimeout: popts.protocolTimeout,
            defaultViewport: popts.defaultViewport,
            ignoreDefaultArgs: popts.ignoreDefaultArgs,
            args: popts.args,
            freshTheme,
            freshSysTheme,
            preservedTheme,
            persistGranted,
            persistedGranted,
            removed,
            remainingCount: remaining.length,
            newestKept: remaining[remaining.length - 1]
          }}));
        }})();
        """
    )
    assert res["protocolTimeout"] == 420000
    assert res["defaultViewport"] is None
    assert "--enable-automation" in res["ignoreDefaultArgs"]
    assert "--disable-hang-monitor" in res["ignoreDefaultArgs"]
    assert "--disable-background-networking" not in res["ignoreDefaultArgs"]
    assert "--disable-sync" not in res["ignoreDefaultArgs"]
    assert "--no-sandbox" not in res["args"]
    assert "--js-flags=--max-old-space-size=1536" not in res["args"]
    assert "--disk-cache-size=157286400" in res["args"]
    assert "--media-cache-size=104857600" in res["args"]
    assert "--no-restore-session-state" in res["args"]
    assert "--disable-session-crashed-bubble" in res["args"]
    assert "--disable-features=MemorySaverMode" in res["args"]
    assert "--hide-crash-restore-bubble" in res["args"]
    assert res["freshTheme"] == '"dark"'
    assert res["freshSysTheme"] == 'false'
    assert res["preservedTheme"] == '"light"'
    assert res["persistGranted"] is True
    assert res["persistedGranted"] is True
    assert res["removed"] == 7
    assert res["remainingCount"] == 5
    assert res["newestKept"] == "2.3000.1011.html"

    server_src = SERVER_JS.read_text(encoding="utf-8")
    resilience_src = RESILIENCE_JS.read_text(encoding="utf-8")
    assert "userAgent: false" in server_src
    assert "evalOnNewDoc: getBrowserInitScript()" in server_src
    assert "webVersionCache:" in server_src
    assert "type: 'local'" in server_src
    assert "shouldRunPreLaunchColdBackup" in server_src
    assert "new ResilientLocalAuth" in server_src
    assert "gracefulShutdownEngine" in server_src
    assert "'Local State'" in resilience_src
    assert "path.join('Default', 'Service Worker', 'Database')" in resilience_src


def test_node_skip_redundant_prelaunch_backup_when_recent_healthy(tmp_path):
    res = _run_node(
        f"""
        const fs = require('fs');
        const path = require('path');
        const mod = require({json.dumps(str(RESILIENCE_JS))});

        function makeLogRecord(type, payloadBuf) {{
          const headerAndType = Buffer.concat([Buffer.from([type]), payloadBuf]);
          const masked = mod.maskCrc(mod.crc32c(headerAndType));
          const hdr = Buffer.alloc(7);
          hdr.writeUInt32LE(masked >>> 0, 0);
          hdr.writeUInt16LE(payloadBuf.length, 4);
          hdr[6] = type;
          return Buffer.concat([hdr, payloadBuf]);
        }}

        (async () => {{
          const root = {json.dumps(str(tmp_path))};
          const profileDir = path.join(root, 'sessions', 'session-s1');
          const backupDir = path.join(root, 'sessions_backup');
          const idbDir = path.join(profileDir, 'Default', 'IndexedDB', 'https_web.whatsapp.com_0.indexeddb.leveldb');
          const lsDir = path.join(profileDir, 'Default', 'Local Storage', 'leveldb');
          fs.mkdirSync(idbDir, {{ recursive: true }});
          fs.mkdirSync(lsDir, {{ recursive: true }});

          const manifestRec = makeLogRecord(1, Buffer.from('manifest-entry'));
          fs.writeFileSync(path.join(idbDir, 'CURRENT'), 'MANIFEST-000001\\n');
          fs.writeFileSync(path.join(idbDir, 'MANIFEST-000001'), manifestRec);
          fs.writeFileSync(path.join(idbDir, '000010.ldb'), Buffer.alloc(128 * 1024, 0x41));
          fs.writeFileSync(path.join(lsDir, 'CURRENT'), 'MANIFEST-000001\\n');
          fs.writeFileSync(path.join(lsDir, 'MANIFEST-000001'), manifestRec);

          const beforeNeed = await mod.shouldRunPreLaunchColdBackup(backupDir, 's1');
          await mod.commitColdSessionBackup(profileDir, backupDir, 's1');
          const recentNeed = await mod.shouldRunPreLaunchColdBackup(backupDir, 's1', 2 * 60 * 60 * 1000);

          // Simulate stale backup > 3h old -> should run again
          const ptrPath = path.join(backupDir, 'session-s1', 'active_slot.json');
          const meta = JSON.parse(fs.readFileSync(ptrPath, 'utf8'));
          meta.committedAt = Date.now() - (3 * 60 * 60 * 1000);
          fs.writeFileSync(ptrPath, JSON.stringify(meta));
          const staleNeed = await mod.shouldRunPreLaunchColdBackup(backupDir, 's1', 2 * 60 * 60 * 1000);

          console.log(JSON.stringify({{ beforeNeed, recentNeed, staleNeed }}));
        }})();
        """
    )
    assert res["beforeNeed"] is True
    assert res["recentNeed"] is False
    assert res["staleNeed"] is True


def test_python_database_ab_backup_restore_repair_and_delete(tmp_path, monkeypatch):
    fake_db_file = tmp_path / "database.py"
    fake_db_file.write_text("# temp root anchor", encoding="utf-8")
    monkeypatch.setattr(database, "__file__", str(fake_db_file))
    monkeypatch.setenv("NEXUS_DB_PATH", str(tmp_path / "test_sessions.db"))
    database.init_db()
    database.add_account("account_x", "Account X", "923001112233")

    sess_dir = tmp_path / "wa_web_engine" / "sessions" / "session-account_x"
    idb_dir = sess_dir / "Default" / "IndexedDB" / "https_web.whatsapp.com_0.indexeddb.leveldb"
    idb_dir.mkdir(parents=True)
    (idb_dir / "CURRENT").write_text("MANIFEST-000001\n", encoding="utf-8")
    (idb_dir / "000005.ldb").write_bytes(b"signal-keys-payload")

    # Save A/B backup
    assert database.backup_session_keys("account_x") is True
    backup_root = tmp_path / "wa_web_engine" / "sessions_backup" / "session-account_x"
    ptr = json.loads((backup_root / "active_slot.json").read_text(encoding="utf-8"))
    assert ptr["slot"] in ("slot_a", "slot_b")

    # Simulate empty/corrupt primary folder still existing on disk
    (idb_dir / "CURRENT").unlink()
    (idb_dir / "000005.ldb").unlink()
    assert database.restore_session_keys("account_x") is True
    assert (idb_dir / "CURRENT").exists()
    assert (idb_dir / "000005.ldb").read_bytes() == b"signal-keys-payload"

    # Repair falls back cleanly when engine offline
    with patch("waha_client.WAHAClient.repair_session_sync", return_value={"status": "ERROR"}):
        assert database.repair_session_keys_in_place("account_x", rollback=True) is True

    # Delete removes session, A/B backup, and quarantine dirs
    q_dir = tmp_path / "wa_web_engine" / "sessions_quarantine" / "session-account_x-123"
    q_dir.mkdir(parents=True)
    database.delete_account("account_x")
    assert not sess_dir.exists()
    assert not backup_root.exists()
    assert not q_dir.exists()


def test_waha_launcher_graceful_shutdown_waits_before_taskkill(monkeypatch):
    monkeypatch.setattr(WAHALauncher, "is_waha_server_running", classmethod(lambda cls, port=3000: False))
    # First check: running (['4444']); during poll: exits cleanly ([]) -> taskkill MUST NOT run!
    pid_sequence = iter([["4444"], ["4444"], []])
    monkeypatch.setattr(WAHALauncher, "_get_listening_pids", staticmethod(lambda port: next(pid_sequence, [])))

    mock_post = MagicMock()
    mock_run = MagicMock()
    mock_cleanup = MagicMock()
    with patch("waha_launcher.httpx.post", mock_post), \
         patch("waha_launcher.subprocess.run", mock_run), \
         patch("waha_launcher.time.sleep", return_value=None), \
         patch.object(WAHALauncher, "cleanup_orphaned_chrome_processes", mock_cleanup):
        assert WAHALauncher.stop_waha_engine(port=3001, shutdown_wait_sec=2.0) is True

    mock_post.assert_called_once()
    assert mock_post.call_args.args[0] == "http://localhost:3001/api/shutdown"
    assert mock_post.call_args.kwargs.get("timeout") == 2.0
    mock_run.assert_not_called()
    mock_cleanup.assert_not_called()


def test_waha_client_start_enabled_sessions_sync(tmp_path, monkeypatch):
    monkeypatch.setenv("NEXUS_DB_PATH", str(tmp_path / "test_waha_enabled.db"))
    database.init_db()
    database.set_setting("waha_url", "http://localhost:3001")

    accounts = [
        {"session_name": "account_hg", "phone_number": "923177266718", "is_enabled": 1},
        {"session_name": "account_off", "phone_number": "923001111111", "is_enabled": 0},
        {"session_name": "account_unlinked", "phone_number": "", "is_enabled": 1},
    ]

    posted = []

    def fake_post(url, json=None, headers=None, **kwargs):
        posted.append((url, json))
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {"status": "OK"}
        return resp

    mock_http = MagicMock()
    mock_http.post.side_effect = fake_post
    mock_http.__enter__.return_value = mock_http
    mock_http.__exit__.return_value = None

    with patch("waha_client.httpx.Client", return_value=mock_http):
        started = WAHAClient().start_enabled_sessions_sync(accounts, require_linked=True)

    assert started == 1
    assert ("http://localhost:3001/api/sessions/enabled", {"sessions": ["account_hg"]}) in posted
    assert ("http://localhost:3001/api/sessions/start", {"session": "account_hg", "scan_qr": False}) in posted
    assert all(p[1].get("session") != "account_off" for p in posted if isinstance(p[1], dict))


def test_node_zero_byte_ldb_rejected_and_server_hardening_guards(tmp_path):
    res = _run_node(
        f"""
        const fs = require('fs');
        const path = require('path');
        const mod = require({json.dumps(str(RESILIENCE_JS))});

        function makeLogRecord(type, payloadBuf) {{
          const headerAndType = Buffer.concat([Buffer.from([type]), payloadBuf]);
          const masked = mod.maskCrc(mod.crc32c(headerAndType));
          const hdr = Buffer.alloc(7);
          hdr.writeUInt32LE(masked >>> 0, 0);
          hdr.writeUInt16LE(payloadBuf.length, 4);
          hdr[6] = type;
          return Buffer.concat([hdr, payloadBuf]);
        }}

        (async () => {{
          const idbDir = path.join({json.dumps(str(tmp_path))}, 'ldb_zero_test');
          fs.mkdirSync(idbDir, {{ recursive: true }});
          fs.writeFileSync(path.join(idbDir, 'CURRENT'), 'MANIFEST-000001\\n');
          fs.writeFileSync(path.join(idbDir, 'MANIFEST-000001'), makeLogRecord(1, Buffer.from('ok')));
          fs.writeFileSync(path.join(idbDir, '000001.ldb'), Buffer.alloc(0));
          const zeroSizeCheck = await mod.validateLevelDbDir(idbDir);

          fs.writeFileSync(path.join(idbDir, '000001.ldb'), Buffer.alloc(4096, 0x00));
          const zeroTailCheck = await mod.validateLevelDbDir(idbDir);

          fs.writeFileSync(path.join(idbDir, '000001.ldb'), Buffer.alloc(4096, 0x41));
          const healthyCheck = await mod.validateLevelDbDir(idbDir);

          console.log(JSON.stringify({{
            zeroSizeReason: zeroSizeCheck.reason,
            zeroTailReason: zeroTailCheck.reason,
            healthy: healthyCheck.healthy
          }}));
        }})();
        """
    )
    assert res["zeroSizeReason"].startswith("corrupt_ldb_size:")
    assert res["zeroTailReason"].startswith("corrupt_ldb_zeroed:")
    assert res["healthy"] is True

    server_src = SERVER_JS.read_text(encoding="utf-8")
    assert "recoveringFromLogout" in server_src
    assert "authTimeoutMs: 90000" in server_src
    assert "httpServer4.listen(PORT, '127.0.0.1'" in server_src
    assert "httpServer6.listen(PORT, '::1')" in server_src
    assert "WAHA_ALLOW_LOCAL_FILEPATH === '1'" in server_src

