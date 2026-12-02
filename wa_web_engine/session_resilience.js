'use strict';

const fs = require('fs');
const path = require('path');
const { LocalAuth } = require('whatsapp-web.js');

const LEVELDB_BLOCK_SIZE = 32768;
const CRC32C_POLY = 0x82f63b78;
const CRC32C_TABLE = (() => {
  const table = new Uint32Array(256);
  for (let i = 0; i < 256; i++) {
    let c = i;
    for (let k = 0; k < 8; k++) {
      c = (c & 1) ? (CRC32C_POLY ^ (c >>> 1)) : (c >>> 1);
    }
    table[i] = c >>> 0;
  }
  return table;
})();

function crc32c(buf) {
  let c = 0xffffffff;
  for (let i = 0; i < buf.length; i++) {
    c = CRC32C_TABLE[(c ^ buf[i]) & 0xff] ^ (c >>> 8);
  }
  return (c ^ 0xffffffff) >>> 0;
}

function unmaskCrc(masked) {
  const rot = (masked - 0xa282ead8) >>> 0;
  return (((rot >>> 17) | (rot << 15)) >>> 0);
}

function maskCrc(crc) {
  return ((((crc >>> 15) | (crc << 17)) >>> 0) + 0xa282ead8) >>> 0;
}

/**
 * Inspects a Chromium LevelDB .log or MANIFEST-* file using exact 32KB block
 * and masked Castagnoli CRC32C record framing.
 */
function inspectLevelDbLogFile(filePath) {
  const buf = fs.readFileSync(filePath);
  const size = buf.length;
  let blockOff = 0;
  let records = 0;
  let lastValidEnd = 0;
  let corruptedAt = -1;
  let inFragment = false;

  while (blockOff < size) {
    let off = 0;
    const blockEnd = Math.min(blockOff + LEVELDB_BLOCK_SIZE, size);

    while (blockOff + off + 7 <= blockEnd) {
      const p = blockOff + off;
      const masked = buf.readUInt32LE(p);
      const len = buf.readUInt16LE(p + 4);
      const type = buf[p + 6];

      if (masked === 0 && len === 0 && type === 0) {
        // Valid LevelDB trailer or pre-zeroed tail check
        let allZeroRemaining = true;
        for (let k = p; k < size; k++) {
          if (buf[k] !== 0) {
            allZeroRemaining = false;
            break;
          }
        }
        if (allZeroRemaining) {
          return {
            file: path.basename(filePath),
            size,
            records,
            lastValidEnd,
            corruptedAt: inFragment ? lastValidEnd : -1,
            hasPartialTail: inFragment,
          };
        }
        corruptedAt = p;
        break;
      }

      if (type < 1 || type > 4 || p + 7 + len > blockEnd) {
        corruptedAt = p;
        break;
      }

      const expected = unmaskCrc(masked);
      const actual = crc32c(buf.subarray(p + 6, p + 7 + len));
      if (expected !== actual) {
        corruptedAt = p;
        break;
      }

      if (type === 1) {
        // FULL record
        if (inFragment) {
          corruptedAt = p;
          break;
        }
        lastValidEnd = p + 7 + len;
      } else if (type === 2) {
        // FIRST fragment
        if (inFragment) {
          corruptedAt = p;
          break;
        }
        inFragment = true;
      } else if (type === 3) {
        // MIDDLE fragment
        if (!inFragment) {
          corruptedAt = p;
          break;
        }
      } else if (type === 4) {
        // LAST fragment
        if (!inFragment) {
          corruptedAt = p;
          break;
        }
        inFragment = false;
        lastValidEnd = p + 7 + len;
      }

      records++;
      off += 7 + len;
    }

    if (corruptedAt !== -1) break;

    // Leftover < 7 bytes inside a block is a standard trailer if all zero
    const remainingStart = blockOff + off;
    if (remainingStart < blockEnd) {
      let trailerZero = true;
      for (let k = remainingStart; k < blockEnd; k++) {
        if (buf[k] !== 0) {
          trailerZero = false;
          break;
        }
      }
      if (!trailerZero) {
        corruptedAt = remainingStart;
        break;
      }
    }

    blockOff += LEVELDB_BLOCK_SIZE;
  }

  return {
    file: path.basename(filePath),
    size,
    records,
    lastValidEnd,
    corruptedAt: corruptedAt !== -1 ? corruptedAt : (inFragment ? lastValidEnd : -1),
    hasPartialTail: corruptedAt !== -1 || inFragment,
  };
}

/**
 * Validates a Chromium LevelDB folder (CURRENT, MANIFEST-*, *.log).
 */
function validateLevelDbDir(dirPath) {
  const result = {
    exists: false,
    healthy: false,
    reason: 'missing',
    currentManifest: null,
    manifestCheck: null,
    logChecks: [],
    ldbCount: 0,
    totalBytes: 0,
  };

  if (!fs.existsSync(dirPath)) return result;
  result.exists = true;

  const entries = fs.readdirSync(dirPath, { withFileTypes: true });
  for (const ent of entries) {
    if (!ent.isFile()) continue;
    const fp = path.join(dirPath, ent.name);
    try {
      const st = fs.statSync(fp);
      result.totalBytes += st.size;
      if (ent.name.endsWith('.ldb')) result.ldbCount++;
    } catch (_) {}
  }

  const currentFile = path.join(dirPath, 'CURRENT');
  if (!fs.existsSync(currentFile)) {
    result.reason = 'missing_CURRENT';
    return result;
  }

  const manifestName = fs.readFileSync(currentFile, 'utf8').trim();
  result.currentManifest = manifestName;
  const manifestPath = path.join(dirPath, manifestName);
  if (!manifestName || !fs.existsSync(manifestPath)) {
    result.reason = 'missing_MANIFEST';
    return result;
  }

  const mCheck = inspectLevelDbLogFile(manifestPath);
  result.manifestCheck = mCheck;
  if (mCheck.corruptedAt !== -1 || mCheck.records === 0) {
    result.reason = 'corrupt_MANIFEST';
    return result;
  }

  const logFiles = entries
    .filter((e) => e.isFile() && e.name.endsWith('.log'))
    .map((e) => e.name)
    .sort();

  for (const lf of logFiles) {
    const lc = inspectLevelDbLogFile(path.join(dirPath, lf));
    result.logChecks.push(lc);
    if (lc.corruptedAt !== -1) {
      result.reason = `corrupt_log:${lf}`;
    }
  }

  if (result.reason === 'missing') {
    result.healthy = true;
    result.reason = 'ok';
  }
  return result;
}

function getDirStats(dirPath) {
  let bytes = 0;
  let files = 0;
  if (!fs.existsSync(dirPath)) return { bytes, files };
  const stack = [dirPath];
  while (stack.length > 0) {
    const cur = stack.pop();
    let entries;
    try {
      entries = fs.readdirSync(cur, { withFileTypes: true });
    } catch (_) {
      continue;
    }
    for (const ent of entries) {
      const full = path.join(cur, ent.name);
      if (ent.isDirectory()) {
        stack.push(full);
      } else if (ent.isFile()) {
        try {
          bytes += fs.statSync(full).size;
          files++;
        } catch (_) {}
      }
    }
  }
  return { bytes, files };
}

function getIndexedDbStats(profileDir) {
  const idbRoot = path.join(profileDir, 'Default', 'IndexedDB');
  const levelDbDir = path.join(idbRoot, 'https_web.whatsapp.com_0.indexeddb.leveldb');
  const blobDir = path.join(idbRoot, 'https_web.whatsapp.com_0.indexeddb.blob');
  const levelStats = getDirStats(levelDbDir);
  const blobStats = getDirStats(blobDir);
  return {
    levelDbDir,
    blobDir,
    indexedDbBytes: levelStats.bytes + blobStats.bytes,
    indexedDbFiles: levelStats.files + blobStats.files,
    blobFiles: blobStats.files,
  };
}

/**
 * Auth-critical relative subpaths inside a Chromium LocalAuth userDataDir.
 * Caches/GPUCache/Code Cache/Crashpad are intentionally omitted for fast cold snapshots.
 */
const AUTH_ESSENTIAL_DIRS = [
  path.join('Default', 'IndexedDB'),
  path.join('Default', 'Local Storage'),
  path.join('Default', 'WebStorage'),
  path.join('Default', 'Session Storage'),
  path.join('Default', 'Network'),
];

const AUTH_ESSENTIAL_FILES = [
  path.join('Default', 'Cookies'),
  path.join('Default', 'Preferences'),
  path.join('Default', 'Secure Preferences'),
];

function ensureDir(dirPath) {
  fs.mkdirSync(dirPath, { recursive: true });
}

function isTransientFileSkip(name) {
  return (
    name === 'LOCK' ||
    name === 'SingletonLock' ||
    name === 'SingletonCookie' ||
    name === 'SingletonSocket'
  );
}

/**
 * Incrementally mirrors srcDir -> dstDir (skipping LOCK/Singleton* and unchanged files).
 */
function syncDirDifferential(srcDir, dstDir) {
  if (!fs.existsSync(srcDir)) return;
  ensureDir(dstDir);

  const srcEntries = fs.readdirSync(srcDir, { withFileTypes: true });
  const srcNames = new Set();

  for (const ent of srcEntries) {
    if (isTransientFileSkip(ent.name)) continue;
    srcNames.add(ent.name);
    const sPath = path.join(srcDir, ent.name);
    const dPath = path.join(dstDir, ent.name);

    if (ent.isDirectory()) {
      syncDirDifferential(sPath, dPath);
    } else if (ent.isFile()) {
      let sStat;
      try {
        sStat = fs.statSync(sPath);
      } catch (_) {
        continue;
      }
      let needCopy = true;
      if (fs.existsSync(dPath)) {
        try {
          const dStat = fs.statSync(dPath);
          if (
            dStat.isFile() &&
            dStat.size === sStat.size &&
            Math.abs(dStat.mtimeMs - sStat.mtimeMs) < 1000
          ) {
            needCopy = false;
          }
        } catch (_) {}
      }
      if (needCopy) {
        ensureDir(path.dirname(dPath));
        fs.copyFileSync(sPath, dPath);
        try {
          fs.utimesSync(dPath, sStat.atime, sStat.mtime);
        } catch (_) {}
      }
    }
  }

  // Prune files removed by LevelDB compaction in dstDir
  if (fs.existsSync(dstDir)) {
    for (const dEnt of fs.readdirSync(dstDir, { withFileTypes: true })) {
      if (!srcNames.has(dEnt.name)) {
        try {
          fs.rmSync(path.join(dstDir, dEnt.name), { recursive: true, force: true });
        } catch (_) {}
      }
    }
  }
}

function readActiveBackupMeta(backupSessionDir) {
  const pointerPath = path.join(backupSessionDir, 'active_slot.json');
  if (!fs.existsSync(pointerPath)) return null;
  try {
    const parsed = JSON.parse(fs.readFileSync(pointerPath, 'utf8'));
    if (parsed && (parsed.slot === 'slot_a' || parsed.slot === 'slot_b')) {
      return parsed;
    }
  } catch (_) {}
  return null;
}

function resolveBestBackupSlotDir(backupSessionDir) {
  if (!fs.existsSync(backupSessionDir)) return null;
  const meta = readActiveBackupMeta(backupSessionDir);
  const candidates = [];
  if (meta) {
    candidates.push({ dir: path.join(backupSessionDir, meta.slot), meta });
    const otherSlot = meta.slot === 'slot_a' ? 'slot_b' : 'slot_a';
    candidates.push({ dir: path.join(backupSessionDir, otherSlot), meta: null });
  } else {
    candidates.push({ dir: path.join(backupSessionDir, 'slot_a'), meta: null });
    candidates.push({ dir: path.join(backupSessionDir, 'slot_b'), meta: null });
  }
  // Legacy flat backup fallback
  candidates.push({ dir: backupSessionDir, meta: null });

  for (const cand of candidates) {
    const idbDir = path.join(cand.dir, 'Default', 'IndexedDB', 'https_web.whatsapp.com_0.indexeddb.leveldb');
    const check = validateLevelDbDir(idbDir);
    if (check.healthy) {
      return { slotDir: cand.dir, meta: cand.meta, check };
    }
  }
  return null;
}

/**
 * Commits a cold verified A/B snapshot while Chromium is closed (0 file locks).
 */
function commitColdSessionBackup(profileDir, backupBaseDir, sessionName) {
  try {
    if (!fs.existsSync(profileDir)) return { ok: false, reason: 'profile_missing' };

    const stats = getIndexedDbStats(profileDir);
    const idbCheck = validateLevelDbDir(stats.levelDbDir);
    const lsCheck = validateLevelDbDir(path.join(profileDir, 'Default', 'Local Storage', 'leveldb'));
    if (!idbCheck.healthy || !lsCheck.healthy) {
      return { ok: false, reason: `unhealthy_source:${idbCheck.reason}/${lsCheck.reason}` };
    }

    const backupSessionDir = path.join(backupBaseDir, `session-${sessionName}`);
    const existingMeta = readActiveBackupMeta(backupSessionDir);
    if (
      existingMeta &&
      existingMeta.indexedDbBytes > 2 * 1024 * 1024 &&
      stats.indexedDbBytes < Math.max(512 * 1024, existingMeta.indexedDbBytes * 0.15)
    ) {
      return { ok: false, reason: 'refusing_to_overwrite_healthy_backup_with_shrunk_idb' };
    }

    ensureDir(backupSessionDir);
    const targetSlot = existingMeta && existingMeta.slot === 'slot_a' ? 'slot_b' : 'slot_a';
    const targetDir = path.join(backupSessionDir, targetSlot);

    for (const relDir of AUTH_ESSENTIAL_DIRS) {
      syncDirDifferential(path.join(profileDir, relDir), path.join(targetDir, relDir));
    }
    for (const relFile of AUTH_ESSENTIAL_FILES) {
      const sFile = path.join(profileDir, relFile);
      const dFile = path.join(targetDir, relFile);
      if (fs.existsSync(sFile)) {
        ensureDir(path.dirname(dFile));
        fs.copyFileSync(sFile, dFile);
      }
    }

    // Verify target slot before committing atomic pointer
    const dstIdbDir = path.join(targetDir, 'Default', 'IndexedDB', 'https_web.whatsapp.com_0.indexeddb.leveldb');
    const dstCheck = validateLevelDbDir(dstIdbDir);
    if (!dstCheck.healthy) {
      return { ok: false, reason: `target_verify_failed:${dstCheck.reason}` };
    }

    const nextMeta = {
      slot: targetSlot,
      committedAt: Date.now(),
      indexedDbBytes: stats.indexedDbBytes,
      indexedDbFiles: stats.indexedDbFiles,
      blobFiles: stats.blobFiles,
    };
    const pointerTmp = path.join(backupSessionDir, 'active_slot.json.tmp');
    const pointerFinal = path.join(backupSessionDir, 'active_slot.json');
    fs.writeFileSync(pointerTmp, JSON.stringify(nextMeta, null, 2), 'utf8');
    fs.renameSync(pointerTmp, pointerFinal);

    return { ok: true, slot: targetSlot, ...nextMeta };
  } catch (err) {
    return { ok: false, reason: err?.message || String(err) };
  }
}

function quarantineProfileSnapshot(profileDir, quarantineBaseDir, sessionName, tag = 'corrupt') {
  try {
    if (!fs.existsSync(profileDir)) return null;
    ensureDir(quarantineBaseDir);
    const qDir = path.join(quarantineBaseDir, `session-${sessionName}-${tag}-${Date.now()}`);
    ensureDir(qDir);

    for (const relDir of AUTH_ESSENTIAL_DIRS) {
      const s = path.join(profileDir, relDir);
      if (fs.existsSync(s)) {
        syncDirDifferential(s, path.join(qDir, relDir));
      }
    }

    // Keep only the 2 most recent quarantine directories per session
    const prefix = `session-${sessionName}-`;
    const allQ = fs
      .readdirSync(quarantineBaseDir)
      .filter((n) => n.startsWith(prefix))
      .sort()
      .reverse();
    for (const oldName of allQ.slice(2)) {
      try {
        fs.rmSync(path.join(quarantineBaseDir, oldName), { recursive: true, force: true });
      } catch (_) {}
    }
    return qDir;
  } catch (_) {
    return null;
  }
}

/**
 * Restores auth-critical profile directories from the committed A/B cold backup.
 */
function restoreFromColdBackup(profileDir, backupBaseDir, sessionName, quarantineBaseDir = null) {
  const backupSessionDir = path.join(backupBaseDir, `session-${sessionName}`);
  const resolved = resolveBestBackupSlotDir(backupSessionDir);
  if (!resolved) {
    return { restored: false, reason: 'no_valid_backup_available' };
  }

  if (quarantineBaseDir && fs.existsSync(profileDir)) {
    quarantineProfileSnapshot(profileDir, quarantineBaseDir, sessionName, 'pre_restore');
  }

  ensureDir(profileDir);
  for (const relDir of AUTH_ESSENTIAL_DIRS) {
    const bDir = path.join(resolved.slotDir, relDir);
    const pDir = path.join(profileDir, relDir);
    if (fs.existsSync(bDir)) {
      try {
        fs.rmSync(pDir, { recursive: true, force: true });
      } catch (_) {}
      syncDirDifferential(bDir, pDir);
    }
  }
  for (const relFile of AUTH_ESSENTIAL_FILES) {
    const bFile = path.join(resolved.slotDir, relFile);
    const pFile = path.join(profileDir, relFile);
    if (fs.existsSync(bFile)) {
      ensureDir(path.dirname(pFile));
      fs.copyFileSync(bFile, pFile);
    }
  }

  return {
    restored: true,
    slotDir: resolved.slotDir,
    committedAt: resolved.meta ? resolved.meta.committedAt : null,
  };
}

/**
 * Pre-launch LevelDB CRC32C check, torn-tail truncation repair, and A/B rollback.
 */
function validateAndRepairSessionProfile(profileDir, backupBaseDir, sessionName, options = {}) {
  const { quarantineBaseDir = null, forceRollbackIfBackupExists = false } = options;
  const backupSessionDir = path.join(backupBaseDir, `session-${sessionName}`);
  const backupMeta = readActiveBackupMeta(backupSessionDir);

  if (!fs.existsSync(profileDir)) {
    if (backupMeta || resolveBestBackupSlotDir(backupSessionDir)) {
      const r = restoreFromColdBackup(profileDir, backupBaseDir, sessionName, null);
      return { action: r.restored ? 'restored_missing_profile' : 'new_profile', healthy: true, detail: r };
    }
    return { action: 'new_profile', healthy: true };
  }

  if (forceRollbackIfBackupExists && resolveBestBackupSlotDir(backupSessionDir)) {
    const r = restoreFromColdBackup(profileDir, backupBaseDir, sessionName, quarantineBaseDir);
    return { action: r.restored ? 'forced_rollback' : 'none', healthy: r.restored, detail: r };
  }

  const stats = getIndexedDbStats(profileDir);
  const lsDir = path.join(profileDir, 'Default', 'Local Storage', 'leveldb');
  const idbCheck = validateLevelDbDir(stats.levelDbDir);
  const lsCheck = validateLevelDbDir(lsDir);

  // Detect browser-wiped IndexedDB (e.g. collapsed from 100+ MB to <1 MB fresh empty store)
  const idbSuspiciouslyWiped =
    backupMeta &&
    backupMeta.indexedDbBytes > 2 * 1024 * 1024 &&
    stats.indexedDbBytes < Math.max(768 * 1024, backupMeta.indexedDbBytes * 0.12) &&
    idbCheck.ldbCount <= 2;

  if (idbSuspiciouslyWiped) {
    const r = restoreFromColdBackup(profileDir, backupBaseDir, sessionName, quarantineBaseDir);
    if (r.restored) {
      return { action: 'restored_wiped_idb', healthy: true, detail: r };
    }
  }

  // Attempt surgical tail truncation if MANIFEST is valid and only *.log has a torn tail
  const repairedLogs = [];
  let unrepairable = false;

  for (const [dir, check] of [
    [stats.levelDbDir, idbCheck],
    [lsDir, lsCheck],
  ]) {
    if (!check.exists) continue;
    if (check.reason === 'missing_CURRENT' || check.reason === 'missing_MANIFEST' || check.reason === 'corrupt_MANIFEST') {
      unrepairable = true;
      break;
    }
    for (const lc of check.logChecks) {
      if (lc.corruptedAt !== -1) {
        const logPath = path.join(dir, lc.file);
        if (lc.lastValidEnd >= 0 && lc.lastValidEnd < lc.size) {
          if (quarantineBaseDir) {
            quarantineProfileSnapshot(profileDir, quarantineBaseDir, sessionName, 'tail_repair');
          }
          fs.truncateSync(logPath, lc.lastValidEnd);
          repairedLogs.push({ file: lc.file, originalSize: lc.size, truncatedTo: lc.lastValidEnd });
        } else {
          unrepairable = true;
        }
      }
    }
  }

  if (unrepairable) {
    const r = restoreFromColdBackup(profileDir, backupBaseDir, sessionName, quarantineBaseDir);
    return {
      action: r.restored ? 'restored_severe_corruption' : 'corrupt_no_backup',
      healthy: r.restored,
      detail: r,
    };
  }

  if (repairedLogs.length > 0) {
    return { action: 'tail_truncated', healthy: true, repairedLogs };
  }

  // Fresh/unlinked folder with no DB yet is normal pre-QR state
  const healthyNow = (!idbCheck.exists && !lsCheck.exists) || (idbCheck.healthy && lsCheck.healthy);
  return {
    action: healthyNow ? 'healthy' : 'unpaired_or_incomplete',
    healthy: healthyNow,
    stats,
  };
}

/**
 * Removes stale Chromium singleton lock files and disposable crash artifacts.
 * Preserves IndexedDB, Local Storage, WebStorage, Code Cache, and Service Worker.
 */
function cleanStaleProfileLocks(profileDir) {
  const removals = [
    { p: path.join(profileDir, 'Default', 'Sessions'), recursive: true },
    { p: path.join(profileDir, 'SingletonLock'), recursive: false },
    { p: path.join(profileDir, 'SingletonCookie'), recursive: false },
    { p: path.join(profileDir, 'SingletonSocket'), recursive: false },
    { p: path.join(profileDir, 'Crashpad', 'reports'), recursive: true },
    { p: path.join(profileDir, 'Default', 'GPUCache'), recursive: true },
  ];

  for (const item of removals) {
    try {
      if (fs.existsSync(item.p)) {
        fs.rmSync(item.p, { recursive: item.recursive, force: true });
      }
    } catch (_) {}
  }
}

/**
 * Keeps only the newest N cached WhatsApp Web HTML files in .wwebjs_cache.
 */
function pruneWwebjsCache(cacheDir, keepCount = 5) {
  try {
    if (!fs.existsSync(cacheDir)) return 0;
    const htmlFiles = fs
      .readdirSync(cacheDir, { withFileTypes: true })
      .filter((e) => e.isFile() && e.name.endsWith('.html'))
      .map((e) => {
        const full = path.join(cacheDir, e.name);
        return { full, mtimeMs: fs.statSync(full).mtimeMs };
      })
      .sort((a, b) => b.mtimeMs - a.mtimeMs);

    let removed = 0;
    for (const item of htmlFiles.slice(keepCount)) {
      try {
        fs.unlinkSync(item.full);
        removed++;
      } catch (_) {}
    }
    return removed;
  } catch (_) {
    return 0;
  }
}

/**
 * Auto-grants navigator.storage.persist() and persisted() in automated Puppeteer
 * Chromium on Windows so WhatsApp Web stops purging IndexedDB & redirecting to post_logout=1.
 */
function getStoragePersistInitScript() {
  return () => {
    try {
      if (typeof navigator !== 'undefined' && navigator.storage) {
        const storage = navigator.storage;
        const origPersist = typeof storage.persist === 'function' ? storage.persist.bind(storage) : null;
        const wrapPersist = async () => {
          if (origPersist) {
            try {
              await origPersist();
            } catch (_) {}
          }
          return true;
        };
        const wrapPersisted = async () => true;

        try {
          Object.defineProperty(storage, 'persist', {
            value: wrapPersist,
            configurable: true,
            writable: true,
          });
          Object.defineProperty(storage, 'persisted', {
            value: wrapPersisted,
            configurable: true,
            writable: true,
          });
        } catch (_) {
          try {
            const proto = Object.getPrototypeOf(storage);
            if (proto) {
              Object.defineProperty(proto, 'persist', {
                value: wrapPersist,
                configurable: true,
                writable: true,
              });
              Object.defineProperty(proto, 'persisted', {
                value: wrapPersisted,
                configurable: true,
                writable: true,
              });
            }
          } catch (_) {}
        }
      }
    } catch (_) {}
  };
}

/**
 * Subclasses LocalAuth so transient post_logout=1 / crash redirects NEVER delete
 * the session profile folder unless an explicit user logout/delete was requested.
 */
class ResilientLocalAuth extends LocalAuth {
  constructor(options = {}) {
    super(options);
    this.allowExplicitLogout = false;
    this.blockedLogoutCount = 0;
    this.onAutoLogoutBlocked = typeof options.onAutoLogoutBlocked === 'function' ? options.onAutoLogoutBlocked : null;
  }

  async logout() {
    if (!this.allowExplicitLogout) {
      this.blockedLogoutCount++;
      const label = this.clientId ? `session-${this.clientId}` : 'session';
      console.warn(`🛡️ [ResilientLocalAuth] Blocked automatic profile wipe on spurious LOGOUT for [${label}]`);
      if (this.onAutoLogoutBlocked) {
        try {
          await this.onAutoLogoutBlocked(this.userDataDir);
        } catch (_) {}
      }
      return;
    }

    if (this.userDataDir) {
      try {
        await super.logout();
      } catch (err) {
        const msg = err?.message || String(err);
        if (msg.includes('EBUSY') || msg.includes('EPERM') || msg.includes('ENOTEMPTY')) {
          console.warn(`⚠️ [ResilientLocalAuth] Ignored busy-lock during explicit logout cleanup: ${msg}`);
          return;
        }
        throw err;
      }
    }
  }
}

const CLIENT_PROTOCOL_TIMEOUT_MS = 300000;

function getChromeLaunchArgs() {
  return [
    '--no-sandbox',
    '--disable-setuid-sandbox',
    '--disable-dev-shm-usage',
    '--no-first-run',
    '--disable-blink-features=AutomationControlled',
    '--disable-background-networking',
    '--disable-component-update',
    '--disable-domain-reliability',
    '--disable-client-side-phishing-detection',
    '--disable-hang-monitor',
    '--autoplay-policy=user-gesture-required',
    '--no-pings',
    '--disable-background-timer-throttling',
    '--disable-backgrounding-occluded-windows',
    '--disable-renderer-backgrounding',
    '--disable-ipc-flooding-protection',
    '--no-restore-session-state',
    '--disable-session-crashed-bubble',
    '--hide-crash-restore-bubble',
    '--no-default-browser-check',
    '--js-flags=--max-old-space-size=1536',
    '--disk-cache-size=314572800',
    '--media-cache-size=157286400',
    '--disable-features=MemorySaverMode',
    '--disable-extensions',
    '--disable-sync',
    '--disable-default-apps',
    '--disable-translate',
    '--metrics-recording-only',
    ...(process.env.WA_DISABLE_GPU_RASTER === '1' ? ['--disable-gpu-rasterization'] : []),
  ];
}

function createPuppeteerClientOptions({ userDataDir } = {}) {
  const opts = {
    headless: false,
    protocolTimeout: CLIENT_PROTOCOL_TIMEOUT_MS,
    args: getChromeLaunchArgs(),
  };
  if (userDataDir) {
    opts.userDataDir = userDataDir;
  }
  return opts;
}

module.exports = {
  CLIENT_PROTOCOL_TIMEOUT_MS,
  getChromeLaunchArgs,
  createPuppeteerClientOptions,
  crc32c,
  maskCrc,
  unmaskCrc,
  inspectLevelDbLogFile,
  validateLevelDbDir,
  getIndexedDbStats,
  commitColdSessionBackup,
  restoreFromColdBackup,
  validateAndRepairSessionProfile,
  cleanStaleProfileLocks,
  pruneWwebjsCache,
  getStoragePersistInitScript,
  ResilientLocalAuth,
};
