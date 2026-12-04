'use strict';

const fs = require('fs');
const fsp = fs.promises;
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

function yieldEventLoop() {
  return new Promise((resolve) => setImmediate(resolve));
}

async function pathExists(p) {
  try {
    await fsp.access(p);
    return true;
  } catch (_) {
    return false;
  }
}

/**
 * Parses an in-memory LevelDB .log / MANIFEST buffer using exact 32KB block
 * and masked Castagnoli CRC32C record framing.
 */
function parseLevelDbLogBuffer(buf, fileName) {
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
        let allZeroRemaining = true;
        for (let k = p; k < size; k++) {
          if (buf[k] !== 0) {
            allZeroRemaining = false;
            break;
          }
        }
        if (allZeroRemaining) {
          return {
            file: fileName,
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
        if (inFragment) {
          corruptedAt = p;
          break;
        }
        lastValidEnd = p + 7 + len;
      } else if (type === 2) {
        if (inFragment) {
          corruptedAt = p;
          break;
        }
        inFragment = true;
      } else if (type === 3) {
        if (!inFragment) {
          corruptedAt = p;
          break;
        }
      } else if (type === 4) {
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
    file: fileName,
    size,
    records,
    lastValidEnd,
    corruptedAt: corruptedAt !== -1 ? corruptedAt : (inFragment ? lastValidEnd : -1),
    hasPartialTail: corruptedAt !== -1 || inFragment,
  };
}

/**
 * Inspects a Chromium LevelDB .log or MANIFEST-* file asynchronously without blocking Node's event loop.
 */
async function inspectLevelDbLogFile(filePath) {
  const buf = await fsp.readFile(filePath);
  return parseLevelDbLogBuffer(buf, path.basename(filePath));
}

/**
 * Validates a Chromium LevelDB folder (CURRENT, MANIFEST-*, *.log) asynchronously.
 */
async function validateLevelDbDir(dirPath) {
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

  if (!(await pathExists(dirPath))) return result;
  result.exists = true;

  let entries;
  try {
    entries = await fsp.readdir(dirPath, { withFileTypes: true });
  } catch (_) {
    return result;
  }

  const ldbFiles = [];
  for (const ent of entries) {
    if (!ent.isFile()) continue;
    const fp = path.join(dirPath, ent.name);
    try {
      const st = await fsp.stat(fp);
      result.totalBytes += st.size;
      if (ent.name.endsWith('.ldb')) {
        result.ldbCount++;
        ldbFiles.push({ name: ent.name, path: fp, size: st.size });
      }
    } catch (_) {}
  }

  for (const ldb of ldbFiles) {
    if (ldb.size < 48) {
      result.reason = `corrupt_ldb_size:${ldb.name}`;
      return result;
    }
    try {
      const tailLen = Math.min(64, ldb.size);
      const fh = await fsp.open(ldb.path, 'r');
      try {
        const tailBuf = Buffer.alloc(tailLen);
        await fh.read(tailBuf, 0, tailLen, ldb.size - tailLen);
        if (tailBuf.every((b) => b === 0)) {
          result.reason = `corrupt_ldb_zeroed:${ldb.name}`;
          return result;
        }
      } finally {
        await fh.close();
      }
    } catch (_) {
      result.reason = `unreadable_ldb:${ldb.name}`;
      return result;
    }
  }

  const currentFile = path.join(dirPath, 'CURRENT');
  if (!(await pathExists(currentFile))) {
    result.reason = 'missing_CURRENT';
    return result;
  }

  const manifestName = (await fsp.readFile(currentFile, 'utf8')).trim();
  result.currentManifest = manifestName;
  const manifestPath = path.join(dirPath, manifestName);
  if (!manifestName || !(await pathExists(manifestPath))) {
    result.reason = 'missing_MANIFEST';
    return result;
  }

  const mCheck = await inspectLevelDbLogFile(manifestPath);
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
    const lc = await inspectLevelDbLogFile(path.join(dirPath, lf));
    result.logChecks.push(lc);
    if (lc.corruptedAt !== -1) {
      result.reason = `corrupt_log:${lf}`;
    }
    await yieldEventLoop();
  }

  if (result.reason === 'missing') {
    result.healthy = true;
    result.reason = 'ok';
  }
  return result;
}

async function getDirStats(dirPath) {
  let bytes = 0;
  let files = 0;
  if (!(await pathExists(dirPath))) return { bytes, files };
  const stack = [dirPath];
  let visited = 0;

  while (stack.length > 0) {
    const cur = stack.pop();
    let entries;
    try {
      entries = await fsp.readdir(cur, { withFileTypes: true });
    } catch (_) {
      continue;
    }
    for (const ent of entries) {
      const full = path.join(cur, ent.name);
      if (ent.isDirectory()) {
        stack.push(full);
      } else if (ent.isFile()) {
        try {
          bytes += (await fsp.stat(full)).size;
          files++;
        } catch (_) {}
      }
      visited++;
      if (visited % 40 === 0) {
        await yieldEventLoop();
      }
    }
  }
  return { bytes, files };
}

async function getIndexedDbStats(profileDir) {
  const idbRoot = path.join(profileDir, 'Default', 'IndexedDB');
  const levelDbDir = path.join(idbRoot, 'https_web.whatsapp.com_0.indexeddb.leveldb');
  const blobDir = path.join(idbRoot, 'https_web.whatsapp.com_0.indexeddb.blob');
  const [levelStats, blobStats] = await Promise.all([
    getDirStats(levelDbDir),
    getDirStats(blobDir),
  ]);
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
 * Includes root Local State (Windows DPAPI os_crypt key) and Service Worker registration DB
 * while skipping multi-thousand-file Service Worker CacheStorage/ScriptCache blobs.
 */
const AUTH_ESSENTIAL_DIRS = [
  path.join('Default', 'IndexedDB'),
  path.join('Default', 'Local Storage'),
  path.join('Default', 'WebStorage'),
  path.join('Default', 'Session Storage'),
  path.join('Default', 'Network'),
  path.join('Default', 'Service Worker', 'Database'),
];

const AUTH_ESSENTIAL_FILES = [
  'Local State',
  path.join('Default', 'Preferences'),
  path.join('Default', 'Secure Preferences'),
];

async function ensureDir(dirPath) {
  await fsp.mkdir(dirPath, { recursive: true });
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
 * Non-blocking differential directory mirror from srcDir -> dstDir.
 */
async function syncDirDifferential(srcDir, dstDir) {
  if (!(await pathExists(srcDir))) return;
  await ensureDir(dstDir);

  const srcEntries = await fsp.readdir(srcDir, { withFileTypes: true });
  const srcNames = new Set();
  let ops = 0;

  for (const ent of srcEntries) {
    if (isTransientFileSkip(ent.name)) continue;
    srcNames.add(ent.name);
    const sPath = path.join(srcDir, ent.name);
    const dPath = path.join(dstDir, ent.name);

    if (ent.isDirectory()) {
      await syncDirDifferential(sPath, dPath);
    } else if (ent.isFile()) {
      let sStat;
      try {
        sStat = await fsp.stat(sPath);
      } catch (_) {
        continue;
      }
      let needCopy = true;
      if (await pathExists(dPath)) {
        try {
          const dStat = await fsp.stat(dPath);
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
        await ensureDir(path.dirname(dPath));
        await fsp.copyFile(sPath, dPath);
        try {
          await fsp.utimes(dPath, sStat.atime, sStat.mtime);
        } catch (_) {}
      }
    }

    ops++;
    if (ops % 20 === 0) {
      await yieldEventLoop();
    }
  }

  // Prune files removed by LevelDB compaction in dstDir
  if (await pathExists(dstDir)) {
    const dstEntries = await fsp.readdir(dstDir, { withFileTypes: true });
    for (const dEnt of dstEntries) {
      if (!srcNames.has(dEnt.name)) {
        try {
          await fsp.rm(path.join(dstDir, dEnt.name), { recursive: true, force: true });
        } catch (_) {}
      }
    }
  }
}

async function readActiveBackupMeta(backupSessionDir) {
  const pointerPath = path.join(backupSessionDir, 'active_slot.json');
  if (!(await pathExists(pointerPath))) return null;
  try {
    const parsed = JSON.parse(await fsp.readFile(pointerPath, 'utf8'));
    if (parsed && (parsed.slot === 'slot_a' || parsed.slot === 'slot_b')) {
      return parsed;
    }
  } catch (_) {}
  return null;
}

async function resolveBestBackupSlotDir(backupSessionDir) {
  if (!(await pathExists(backupSessionDir))) return null;
  const meta = await readActiveBackupMeta(backupSessionDir);
  const candidates = [];
  if (meta) {
    candidates.push({ dir: path.join(backupSessionDir, meta.slot), meta });
    const otherSlot = meta.slot === 'slot_a' ? 'slot_b' : 'slot_a';
    candidates.push({ dir: path.join(backupSessionDir, otherSlot), meta: null });
  } else {
    candidates.push({ dir: path.join(backupSessionDir, 'slot_a'), meta: null });
    candidates.push({ dir: path.join(backupSessionDir, 'slot_b'), meta: null });
  }
  candidates.push({ dir: backupSessionDir, meta: null });

  for (const cand of candidates) {
    const idbDir = path.join(cand.dir, 'Default', 'IndexedDB', 'https_web.whatsapp.com_0.indexeddb.leveldb');
    const check = await validateLevelDbDir(idbDir);
    if (!check.healthy) continue;

    const lsDir = path.join(cand.dir, 'Default', 'Local Storage', 'leveldb');
    if (await pathExists(lsDir)) {
      const lsCheck = await validateLevelDbDir(lsDir);
      if (!lsCheck.healthy) continue;
    }

    const localStatePath = path.join(cand.dir, 'Local State');
    if (await pathExists(localStatePath)) {
      try {
        const lsStat = await fsp.stat(localStatePath);
        if (lsStat.size === 0) continue;
      } catch (_) {
        continue;
      }
    }

    return { slotDir: cand.dir, meta: cand.meta, check };
  }
  return null;
}

/**
 * Commits an async cold verified A/B snapshot while Chromium is closed (0 file locks).
 */
async function commitColdSessionBackup(profileDir, backupBaseDir, sessionName) {
  try {
    if (!(await pathExists(profileDir))) return { ok: false, reason: 'profile_missing' };

    const stats = await getIndexedDbStats(profileDir);
    const idbCheck = await validateLevelDbDir(stats.levelDbDir);
    const lsCheck = await validateLevelDbDir(path.join(profileDir, 'Default', 'Local Storage', 'leveldb'));
    if (!idbCheck.healthy || !lsCheck.healthy) {
      return { ok: false, reason: `unhealthy_source:${idbCheck.reason}/${lsCheck.reason}` };
    }

    const backupSessionDir = path.join(backupBaseDir, `session-${sessionName}`);
    const existingMeta = await readActiveBackupMeta(backupSessionDir);
    if (
      existingMeta &&
      existingMeta.indexedDbBytes > 2 * 1024 * 1024 &&
      stats.indexedDbBytes < Math.max(512 * 1024, existingMeta.indexedDbBytes * 0.15)
    ) {
      return { ok: false, reason: 'refusing_to_overwrite_healthy_backup_with_shrunk_idb' };
    }

    await ensureDir(backupSessionDir);
    const targetSlot = existingMeta && existingMeta.slot === 'slot_a' ? 'slot_b' : 'slot_a';
    const targetDir = path.join(backupSessionDir, targetSlot);

    for (const relDir of AUTH_ESSENTIAL_DIRS) {
      await syncDirDifferential(path.join(profileDir, relDir), path.join(targetDir, relDir));
    }
    for (const relFile of AUTH_ESSENTIAL_FILES) {
      const sFile = path.join(profileDir, relFile);
      const dFile = path.join(targetDir, relFile);
      if (await pathExists(sFile)) {
        await ensureDir(path.dirname(dFile));
        await fsp.copyFile(sFile, dFile);
      }
    }

    const dstIdbDir = path.join(targetDir, 'Default', 'IndexedDB', 'https_web.whatsapp.com_0.indexeddb.leveldb');
    const dstCheck = await validateLevelDbDir(dstIdbDir);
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
    await fsp.writeFile(pointerTmp, JSON.stringify(nextMeta, null, 2), 'utf8');
    await fsp.rename(pointerTmp, pointerFinal);

    return { ok: true, slot: targetSlot, ...nextMeta };
  } catch (err) {
    return { ok: false, reason: err?.message || String(err) };
  }
}

async function quarantineProfileSnapshot(profileDir, quarantineBaseDir, sessionName, tag = 'corrupt') {
  try {
    if (!(await pathExists(profileDir))) return null;
    await ensureDir(quarantineBaseDir);
    const qDir = path.join(quarantineBaseDir, `session-${sessionName}-${tag}-${Date.now()}`);
    await ensureDir(qDir);

    for (const relDir of AUTH_ESSENTIAL_DIRS) {
      const s = path.join(profileDir, relDir);
      if (await pathExists(s)) {
        await syncDirDifferential(s, path.join(qDir, relDir));
      }
    }
    for (const relFile of AUTH_ESSENTIAL_FILES) {
      const sFile = path.join(profileDir, relFile);
      const dFile = path.join(qDir, relFile);
      if (await pathExists(sFile)) {
        await ensureDir(path.dirname(dFile));
        await fsp.copyFile(sFile, dFile);
      }
    }

    const prefix = `session-${sessionName}-`;
    const allQ = (await fsp.readdir(quarantineBaseDir))
      .filter((n) => n.startsWith(prefix))
      .sort()
      .reverse();
    for (const oldName of allQ.slice(2)) {
      try {
        await fsp.rm(path.join(quarantineBaseDir, oldName), { recursive: true, force: true });
      } catch (_) {}
    }
    return qDir;
  } catch (_) {
    return null;
  }
}

/**
 * Restores auth-critical profile directories asynchronously from the committed A/B cold backup.
 */
async function restoreFromColdBackup(profileDir, backupBaseDir, sessionName, quarantineBaseDir = null) {
  const backupSessionDir = path.join(backupBaseDir, `session-${sessionName}`);
  const resolved = await resolveBestBackupSlotDir(backupSessionDir);
  if (!resolved) {
    return { restored: false, reason: 'no_valid_backup_available' };
  }

  if (quarantineBaseDir && (await pathExists(profileDir))) {
    await quarantineProfileSnapshot(profileDir, quarantineBaseDir, sessionName, 'pre_restore');
  }

  await ensureDir(profileDir);
  for (const relDir of AUTH_ESSENTIAL_DIRS) {
    const bDir = path.join(resolved.slotDir, relDir);
    const pDir = path.join(profileDir, relDir);
    if (await pathExists(bDir)) {
      try {
        await fsp.rm(pDir, { recursive: true, force: true });
      } catch (_) {}
      await syncDirDifferential(bDir, pDir);
    }
  }
  for (const relFile of AUTH_ESSENTIAL_FILES) {
    const bFile = path.join(resolved.slotDir, relFile);
    const pFile = path.join(profileDir, relFile);
    if (await pathExists(bFile)) {
      await ensureDir(path.dirname(pFile));
      await fsp.copyFile(bFile, pFile);
    }
  }

  return {
    restored: true,
    slotDir: resolved.slotDir,
    committedAt: resolved.meta ? resolved.meta.committedAt : null,
  };
}

/**
 * Asynchronous pre-launch LevelDB CRC32C check, torn-tail truncation repair, and A/B rollback.
 */
async function validateAndRepairSessionProfile(profileDir, backupBaseDir, sessionName, options = {}) {
  const { quarantineBaseDir = null, forceRollbackIfBackupExists = false } = options;
  const backupSessionDir = path.join(backupBaseDir, `session-${sessionName}`);
  const backupMeta = await readActiveBackupMeta(backupSessionDir);

  if (!(await pathExists(profileDir))) {
    if (backupMeta || (await resolveBestBackupSlotDir(backupSessionDir))) {
      const r = await restoreFromColdBackup(profileDir, backupBaseDir, sessionName, null);
      return { action: r.restored ? 'restored_missing_profile' : 'new_profile', healthy: true, detail: r };
    }
    return { action: 'new_profile', healthy: true };
  }

  if (forceRollbackIfBackupExists && (await resolveBestBackupSlotDir(backupSessionDir))) {
    const r = await restoreFromColdBackup(profileDir, backupBaseDir, sessionName, quarantineBaseDir);
    return { action: r.restored ? 'forced_rollback' : 'none', healthy: r.restored, detail: r };
  }

  const stats = await getIndexedDbStats(profileDir);
  const lsDir = path.join(profileDir, 'Default', 'Local Storage', 'leveldb');
  const [idbCheck, lsCheck] = await Promise.all([
    validateLevelDbDir(stats.levelDbDir),
    validateLevelDbDir(lsDir),
  ]);

  // Trigger auto-rollback ONLY when IndexedDB truly vanished or collapsed to near-empty (< 64 KB & <= 1 LDB)
  const idbSuspiciouslyWiped =
    backupMeta &&
    backupMeta.indexedDbBytes > 2 * 1024 * 1024 &&
    stats.indexedDbBytes < 64 * 1024 &&
    idbCheck.ldbCount <= 1;

  if (idbSuspiciouslyWiped) {
    const r = await restoreFromColdBackup(profileDir, backupBaseDir, sessionName, quarantineBaseDir);
    if (r.restored) {
      return { action: 'restored_wiped_idb', healthy: true, detail: r };
    }
  }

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
            await quarantineProfileSnapshot(profileDir, quarantineBaseDir, sessionName, 'tail_repair');
          }
          await fsp.truncate(logPath, lc.lastValidEnd);
          repairedLogs.push({ file: lc.file, originalSize: lc.size, truncatedTo: lc.lastValidEnd });
        } else {
          unrepairable = true;
        }
      }
    }
  }

  if (unrepairable) {
    const r = await restoreFromColdBackup(profileDir, backupBaseDir, sessionName, quarantineBaseDir);
    return {
      action: r.restored ? 'restored_severe_corruption' : 'corrupt_no_backup',
      healthy: r.restored,
      detail: r,
    };
  }

  if (repairedLogs.length > 0) {
    return { action: 'tail_truncated', healthy: true, repairedLogs };
  }

  const healthyNow = (!idbCheck.exists && !lsCheck.exists) || (idbCheck.healthy && lsCheck.healthy);
  return {
    action: healthyNow ? 'healthy' : 'unpaired_or_incomplete',
    healthy: healthyNow,
    stats,
  };
}

/**
 * Removes stale Chromium singleton locks AND open-tab restore files (Default/Sessions)
 * after crashes/restarts so Chrome never restores duplicate WhatsApp tabs alongside
 * Puppeteer's controlled tab, while preserving IndexedDB, LocalStorage, Service Worker,
 * Cookies, and GPUCache intact.
 */
async function cleanStaleProfileLocks(profileDir) {
  const removals = [
    path.join(profileDir, 'SingletonLock'),
    path.join(profileDir, 'SingletonCookie'),
    path.join(profileDir, 'SingletonSocket'),
    path.join(profileDir, 'Crashpad', 'reports'),
    path.join(profileDir, 'Default', 'Sessions'),
  ];

  for (const itemPath of removals) {
    try {
      if (await pathExists(itemPath)) {
        await fsp.rm(itemPath, { recursive: true, force: true });
      }
    } catch (_) {}
  }
}

/**
 * Keeps only the newest N cached WhatsApp Web HTML files if cache dir exists.
 */
async function pruneWwebjsCache(cacheDir, keepCount = 5) {
  try {
    if (!(await pathExists(cacheDir))) return 0;
    const entries = await fsp.readdir(cacheDir, { withFileTypes: true });
    const htmlFiles = [];
    for (const e of entries) {
      if (e.isFile() && e.name.endsWith('.html')) {
        const full = path.join(cacheDir, e.name);
        try {
          const st = await fsp.stat(full);
          htmlFiles.push({ full, mtimeMs: st.mtimeMs });
        } catch (_) {}
      }
    }
    htmlFiles.sort((a, b) => b.mtimeMs - a.mtimeMs);

    let removed = 0;
    for (const item of htmlFiles.slice(keepCount)) {
      try {
        await fsp.unlink(item.full);
        removed++;
      } catch (_) {}
    }
    return removed;
  } catch (_) {
    return 0;
  }
}

/**
 * Runs inside page.evaluateOnNewDocument before WhatsApp Web scripts execute:
 * 1. Sets WhatsApp Web native Dark Mode by default on new profiles (without overriding explicit user light theme).
 * 2. Grants navigator.storage.persist()/persisted() so Chromium never evicts origin IndexedDB under storage pressure.
 */
function getBrowserInitScript() {
  return () => {
    try {
      if (typeof window !== 'undefined' && window.localStorage) {
        if (window.localStorage.getItem('theme') === null) {
          window.localStorage.setItem('theme', '"dark"');
          window.localStorage.setItem('system-theme-mode', 'false');
        }
      }
    } catch (_) {}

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
 * Subclasses LocalAuth so transient disconnects NEVER delete the session profile folder
 * unless an explicit user logout or delete was requested.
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
      console.warn(`🛡️ [ResilientLocalAuth] Blocked automatic profile wipe on unexpected LOGOUT for [${label}]`);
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

const CLIENT_PROTOCOL_TIMEOUT_MS = 420000;

/**
 * Checks whether a verified healthy cold A/B backup already exists within maxAgeMs
 * so clean restarts skip redundant 100+ MB HDD copies before Chromium boots.
 */
async function shouldRunPreLaunchColdBackup(backupBaseDir, sessionName, maxAgeMs = 2 * 60 * 60 * 1000) {
  const backupSessionDir = path.join(backupBaseDir, `session-${sessionName}`);
  const meta = await readActiveBackupMeta(backupSessionDir);
  if (!meta || !meta.committedAt || (Date.now() - meta.committedAt) >= maxAgeMs) {
    return true;
  }
  const best = await resolveBestBackupSlotDir(backupSessionDir);
  return !best;
}

/**
 * Strips Puppeteer automation/throttling flags while retaining Puppeteer's
 * background-networking and sync suppression so Chrome never shows
 * "launch when Windows starts" promo banners or performs background updater pings.
 */
const IGNORED_PUPPETEER_DEFAULT_ARGS = [
  '--enable-automation',
  '--disable-hang-monitor',
  '--disable-ipc-flooding-protection',
  '--disable-dev-shm-usage',
];

function getChromeLaunchArgs() {
  return [
    '--no-first-run',
    '--no-default-browser-check',
    '--no-restore-session-state',
    '--disable-session-crashed-bubble',
    '--hide-crash-restore-bubble',
    '--disk-cache-size=157286400',
    '--media-cache-size=104857600',
    '--disable-features=MemorySaverMode',
    ...(process.env.WA_DISABLE_GPU_RASTER === '1' ? ['--disable-gpu-rasterization'] : []),
  ];
}

function createPuppeteerClientOptions({ userDataDir } = {}) {
  const opts = {
    headless: false,
    defaultViewport: null,
    protocolTimeout: CLIENT_PROTOCOL_TIMEOUT_MS,
    ignoreDefaultArgs: [...IGNORED_PUPPETEER_DEFAULT_ARGS],
    args: getChromeLaunchArgs(),
  };
  if (userDataDir) {
    opts.userDataDir = userDataDir;
  }
  return opts;
}

module.exports = {
  CLIENT_PROTOCOL_TIMEOUT_MS,
  IGNORED_PUPPETEER_DEFAULT_ARGS,
  getChromeLaunchArgs,
  createPuppeteerClientOptions,
  crc32c,
  maskCrc,
  unmaskCrc,
  inspectLevelDbLogFile,
  validateLevelDbDir,
  getIndexedDbStats,
  shouldRunPreLaunchColdBackup,
  commitColdSessionBackup,
  restoreFromColdBackup,
  validateAndRepairSessionProfile,
  cleanStaleProfileLocks,
  pruneWwebjsCache,
  getBrowserInitScript,
  getStoragePersistInitScript: getBrowserInitScript,
  ResilientLocalAuth,
};
