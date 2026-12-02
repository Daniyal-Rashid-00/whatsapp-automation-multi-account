const express = require('express');
const cors = require('cors');
const QRCode = require('qrcode');
const fs = require('fs');
const path = require('path');
const http = require('http');
const { Client, MessageMedia } = require('whatsapp-web.js');
const {
  normalizeLabelNames,
  applyIgnoredLabelSyncResult,
  isChatIgnoredByLabel,
} = require('./label_filter');
const {
  ResilientLocalAuth,
  createPuppeteerClientOptions,
  getStoragePersistInitScript,
  validateAndRepairSessionProfile,
  commitColdSessionBackup,
  restoreFromColdBackup,
  cleanStaleProfileLocks,
  pruneWwebjsCache,
} = require('./session_resilience');

const PORT = process.env.PORT || 3000;
const WEBHOOK_URL = process.env.WEBHOOK_URL || 'http://127.0.0.1:8000/webhook';

const app = express();
app.use(cors());
app.use(express.json({ limit: '50mb' }));
app.use(express.urlencoded({ extended: true, limit: '50mb' }));

// Bulletproof crash protection
process.on('uncaughtException', (err) => {
  console.warn('⚠️ [CyberSolu Web Engine] Uncaught exception safely handled:', err?.message || err);
});

process.on('unhandledRejection', (reason) => {
  console.warn('⚠️ [CyberSolu Web Engine] Unhandled promise rejection safely handled:', reason?.message || reason);
});

// Map of sessionName -> sessionObj: { name, status, qr, phone, client, error }
const sessionsMap = new Map();
const lidToPhoneCache = new Map();

const SESSIONS_ROOT_DIR = path.join(__dirname, 'sessions');
const SESSIONS_BACKUP_DIR = path.join(__dirname, 'sessions_backup');
const SESSIONS_QUARANTINE_DIR = path.join(__dirname, 'sessions_quarantine');
const WWEB_CACHE_DIR = path.join(__dirname, '.wwebjs_cache');

let isShuttingDown = false;
let enabledSessionsFilter = null; // null until Python syncs allowed enabled session names
let launchQueueTail = Promise.resolve();

/**
 * Serializes heavy Chromium launches 1-by-1 (max 20s wait per slot) so multiple accounts
 * never contend concurrently on the 7200 RPM HDD during IndexedDB/LevelDB startup.
 */
function acquireLaunchSlot(maxHoldMs = 20000) {
  const prev = launchQueueTail;
  let releaseFn = null;
  let released = false;
  let timer = null;

  const currentDone = new Promise((resolve) => {
    releaseFn = () => {
      if (released) return;
      released = true;
      if (timer) {
        clearTimeout(timer);
        timer = null;
      }
      resolve();
    };
  });

  launchQueueTail = prev.then(() => currentDone);

  return prev.then(() => {
    timer = setTimeout(() => {
      if (releaseFn) releaseFn();
    }, maxHoldMs);
    return releaseFn;
  });
}

// Global Ignored WhatsApp Labels config synced from Python Settings (defaults to 'issue')
const ignoredLabelsConfig = {
  enabled: true,
  names: normalizeLabelNames(['issue']),
};

/**
 * Ensures the browser-to-Node label callback is exposed once per Puppeteer page
 * and syncs ignored label chat JIDs + attaches event-driven Backbone listeners.
 */
async function syncSessionIgnoredLabels(sessionObj, sessionName, attachListeners = false) {
  if (!sessionObj || !sessionObj.client || !sessionObj.client.pupPage) return 0;
  const page = sessionObj.client.pupPage;
  const targetNames = ignoredLabelsConfig.enabled ? Array.from(ignoredLabelsConfig.names) : [];

  try {
    if (attachListeners && !page.__nexusLabelExposeBound) {
      page.__nexusLabelExposeBound = true;
      try {
        await page.exposeFunction('__nexusOnLabelSync', (payload) => {
          const count = applyIgnoredLabelSyncResult(sessionObj, payload);
          console.log(`🏷️ [${sessionName}] Live label update synced: ${count} chat(s) in ignored label(s).`);
        });
      } catch (e) {
        // Ignore if already exposed on this page context
      }
    }

    const result = await page.evaluate((names, doAttach) => {
      window.__nexusTargetIgnoredLabels = Array.isArray(names) ? names : [];

      const collectIgnored = (targetList) => {
        const out = { matchedLabelIds: [], entries: [] };
        try {
          if (!targetList || targetList.length === 0) return out;
          const targetSet = new Set(targetList.map(n => String(n || '').trim().toLowerCase()).filter(Boolean));
          const col = window.require ? window.require('WAWebCollections') : null;
          if (!col || !col.Label) return out;

          const matchedIdSet = new Set();
          const jidSet = new Set();
          const rawLabels = col.Label.getModelsArray ? col.Label.getModelsArray() : (col.Label.models || col.Label._models || []);

          for (const l of rawLabels) {
            if (!l) continue;
            const lName = String(l.name || l.title || '').trim().toLowerCase();
            if (!targetSet.has(lName)) continue;
            const lId = String(l.id || (l.id && l.id._serialized) || '').trim();
            if (lId) matchedIdSet.add(lId);

            const items = l.labelItemCollection
              ? (l.labelItemCollection.getModelsArray ? l.labelItemCollection.getModelsArray() : (l.labelItemCollection.models || l.labelItemCollection._models || []))
              : [];
            for (const item of items) {
              if (item && item.parentType === 'Chat' && item.parentId) {
                const jidStr = String(item.parentId).trim();
                if (jidStr && !jidStr.endsWith('@g.us')) jidSet.add(jidStr);
              }
            }
          }

          // Cross-check Chat.labels in RAM in case a chat updated before labelItemCollection synced
          if (col.Chat && matchedIdSet.size > 0) {
            const chats = col.Chat.getModelsArray ? col.Chat.getModelsArray() : (col.Chat.models || col.Chat._models || []);
            for (const c of chats) {
              if (!c || !c.id || !Array.isArray(c.labels) || c.labels.length === 0) continue;
              if (c.labels.some(id => matchedIdSet.has(String(id)))) {
                const jidStr = c.id._serialized || (c.id.user ? `${c.id.user}@c.us` : String(c.id));
                if (jidStr && !jidStr.endsWith('@g.us')) jidSet.add(jidStr);
              }
            }
          }

          out.matchedLabelIds = Array.from(matchedIdSet);
          for (const jid of jidSet) {
            let phone = '';
            try {
              const contact = col.Contact ? col.Contact.get(jid) : null;
              if (contact && contact.phoneNumber && contact.phoneNumber.user) {
                phone = String(contact.phoneNumber.user);
              }
            } catch (e) {}
            out.entries.push({ jid, phone });
          }
        } catch (e) {}
        return out;
      };

      // Expose collector on window so debounced Backbone handlers always read current logic & target names
      window.__nexusCollectIgnoredLabels = collectIgnored;

      if (doAttach && !window.__nexusLabelSyncBound) {
        window.__nexusLabelSyncBound = true;
        try {
          const col = window.require ? window.require('WAWebCollections') : null;
          if (col) {
            let timer = null;
            const schedulePush = () => {
              if (timer) clearTimeout(timer);
              timer = setTimeout(() => {
                timer = null;
                try {
                  if (typeof window.__nexusOnLabelSync === 'function' && typeof window.__nexusCollectIgnoredLabels === 'function') {
                    window.__nexusOnLabelSync(window.__nexusCollectIgnoredLabels(window.__nexusTargetIgnoredLabels || []));
                  }
                } catch (e) {}
              }, 250);
            };

            const bindLabelModel = (l) => {
              if (!l || l.__nexusItemBound) return;
              l.__nexusItemBound = true;
              if (l.labelItemCollection && typeof l.labelItemCollection.on === 'function') {
                l.labelItemCollection.on('add remove reset', schedulePush);
              }
            };

            if (col.Chat && typeof col.Chat.on === 'function') {
              col.Chat.on('change:labels', schedulePush);
            }
            if (col.Label && typeof col.Label.on === 'function') {
              const existing = col.Label.getModelsArray ? col.Label.getModelsArray() : (col.Label.models || []);
              for (const l of existing) bindLabelModel(l);
              col.Label.on('add', (l) => {
                bindLabelModel(l);
                schedulePush();
              });
              col.Label.on('remove change:name', schedulePush);
            }
          }
        } catch (e) {}
      }

      return collectIgnored(window.__nexusTargetIgnoredLabels);
    }, targetNames, attachListeners);

    const count = applyIgnoredLabelSyncResult(sessionObj, result);
    return count;
  } catch (err) {
    return 0;
  }
}

function setLidCache(cleanLid, val) {
  if (lidToPhoneCache.size >= 5000) {
    const firstKey = lidToPhoneCache.keys().next().value;
    if (firstKey !== undefined) {
      lidToPhoneCache.delete(firstKey);
    }
  }
  lidToPhoneCache.set(cleanLid, val);
}

/**
 * Extracts quoted message preview text & sender ownership directly from serialized msg._data
 * in 0ms without triggering Puppeteer CDP round-trips.
 */
function extractQuotedInfo(msgData, myWid) {
  if (!msgData || !msgData.quotedMsg) {
    return { quotedBody: '', quotedFromMe: false };
  }
  const qm = msgData.quotedMsg;
  const qTitle = (qm.title || '').trim();
  const qMain = (qm.body || qm.caption || qm.description || qm.pollName || '').trim();
  let quotedBody = '';
  if (qTitle && qMain && qTitle !== qMain && !qMain.includes(qTitle)) {
    quotedBody = `${qTitle} - ${qMain}`;
  } else {
    quotedBody = qTitle || qMain;
  }
  if (quotedBody.length > 180) {
    quotedBody = quotedBody.slice(0, 180) + '...';
  }
  const qp = msgData.quotedParticipant || '';
  const quotedFromMe = Boolean(
    (qm.id && qm.id.fromMe) ||
    (qp && myWid && (qp === myWid || (typeof qp === 'object' && qp._serialized === myWid)))
  );
  return { quotedBody, quotedFromMe };
}

async function sendWebhookPayload(eventData) {
  try {
    const data = JSON.stringify(eventData);
    const url = new URL(WEBHOOK_URL);
    const req = http.request(url, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'Content-Length': Buffer.byteLength(data)
      }
    });
    req.on('error', () => {});
    req.write(data);
    req.end();
  } catch (e) {}
}

function formatChatId(target) {
  if (!target) return null;
  target = String(target).trim();
  if (target.endsWith('@c.us') || target.endsWith('@g.us') || target.endsWith('@lid') || target.endsWith('@newsletter')) {
    return target;
  }
  if (target.endsWith('@s.whatsapp.net')) {
    return target.replace('@s.whatsapp.net', '@c.us');
  }
  if (target.includes('@')) {
    const parts = target.split('@');
    const user = parts[0].replace(/[^0-9]/g, '');
    const domain = parts[1];
    if (domain === 'lid') {
      return `${user}@lid`;
    }
    return user ? `${user}@c.us` : null;
  }
  const clean = target.replace(/[^0-9]/g, '');
  if (!clean) return null;
  return `${clean}@c.us`;
}

/**
 * Resolves a WhatsApp LID JID (e.g. 264678030753912@lid) to its real phone number digits (e.g. 92313...).
 * Uses 3-tier resolution:
 * 1. In-memory cache (validated so it's not the LID digits themselves)
 * 2. whatsapp-web.js getContactLidAndPhone
 * 3. WhatsApp Web internal WidFactory & WAWebApiContact / enforceLidAndPnRetrieval via page evaluate
 */
async function resolveLidToPhone(sessionClient, lidJid) {
  if (!lidJid || !String(lidJid).endsWith('@lid')) return null;

  const cleanLid = String(lidJid).trim();
  const lidDigits = cleanLid.split('@')[0].replace(/[^0-9]/g, '');

  // Tier 1: Check in-memory cache (including negative cache to avoid repeated evaluates)
  if (lidToPhoneCache.has(cleanLid)) {
    const cached = lidToPhoneCache.get(cleanLid);
    if (cached === 'UNRESOLVED') return null;
    if (cached && cached !== lidDigits) {
      return cached;
    }
  }

  // Tier 2: Query whatsapp-web.js getContactLidAndPhone
  if (sessionClient && typeof sessionClient.getContactLidAndPhone === 'function') {
    try {
      const res = await sessionClient.getContactLidAndPhone([cleanLid]);
      if (res && res[0] && res[0].pn) {
        const pnDigits = res[0].pn.split('@')[0].replace(/[^0-9]/g, '');
        if (pnDigits && pnDigits !== lidDigits) {
          setLidCache(cleanLid, pnDigits);
          return pnDigits;
        }
      }
    } catch (e) {}
  }

  // Tier 3: Direct WhatsApp Web page evaluate fallback
  if (sessionClient && sessionClient.pupPage) {
    try {
      const pnDigits = await sessionClient.pupPage.evaluate(async (targetLid) => {
        try {
          const WidFactory = window.require ? window.require('WAWebWidFactory') : null;
          const ApiContact = window.require ? window.require('WAWebApiContact') : null;
          if (WidFactory && ApiContact) {
            const wid = WidFactory.createWid(targetLid);
            const pn = ApiContact.getPhoneNumber(wid);
            if (pn) {
              const str = pn._serialized || pn.user || String(pn);
              const digits = str.split('@')[0].replace(/[^0-9]/g, '');
              if (digits) return digits;
            }
          }
          if (window.WWebJS && typeof window.WWebJS.enforceLidAndPnRetrieval === 'function') {
            const pair = await window.WWebJS.enforceLidAndPnRetrieval(targetLid);
            if (pair && pair.phone) {
              const str = pair.phone._serialized || pair.phone.user || String(pair.phone);
              const digits = str.split('@')[0].replace(/[^0-9]/g, '');
              if (digits) return digits;
            }
          }
        } catch (e) {}
        return null;
      }, cleanLid);

      if (pnDigits && pnDigits !== lidDigits) {
        setLidCache(cleanLid, pnDigits);
        return pnDigits;
      }
    } catch (e) {}
  }

  // Negative cache to prevent hammering Puppeteer evaluate on every subsequent message from this LID
  setLidCache(cleanLid, 'UNRESOLVED');
  return null;
}

const sessionStartingLocks = new Map();

async function startWWebSession(sessionName = 'default', forceNew = false) {
  if (isShuttingDown) {
    return sessionsMap.get(sessionName) || null;
  }
  if (sessionStartingLocks.has(sessionName)) {
    return sessionStartingLocks.get(sessionName);
  }

  const startPromise = (async () => {
    const sessionsDir = SESSIONS_ROOT_DIR;
    if (!fs.existsSync(sessionsDir)) {
      fs.mkdirSync(sessionsDir, { recursive: true });
    }

    const sessionDataDir = path.join(sessionsDir, `session-${sessionName}`);
    const sessionBackupFolder = path.join(SESSIONS_BACKUP_DIR, `session-${sessionName}`);

    let sessionObj = sessionsMap.get(sessionName);

    if (forceNew) {
      if (sessionObj) {
        if (sessionObj.reconnectTimer) {
          clearTimeout(sessionObj.reconnectTimer);
          sessionObj.reconnectTimer = null;
        }
        if (sessionObj.authStrategy) {
          sessionObj.authStrategy.allowExplicitLogout = true;
        }
        if (sessionObj.client) {
          try { await sessionObj.client.destroy(); } catch (e) {}
          sessionObj.client = null;
        }
      }
      try { fs.rmSync(sessionDataDir, { recursive: true, force: true }); } catch (e) {}
      try { fs.rmSync(sessionBackupFolder, { recursive: true, force: true }); } catch (e) {}
      sessionsMap.delete(sessionName);
      sessionObj = null;
    }

    // GUARD: If session is already starting, waiting for QR, or connected, do NOT re-create client
    if (sessionObj && (sessionObj.status === 'STARTING' || sessionObj.status === 'SCAN_QR_CODE' || sessionObj.status === 'WORKING')) {
      return sessionObj;
    }

    if (!sessionObj) {
      sessionObj = {
        name: sessionName,
        status: 'STARTING',
        qr: null,
        phone: null,
        client: null,
        authStrategy: null,
        archivedChats: new Set(),
        reconnectAttempts: 0,
        reconnectTimer: null,
        recoveryAttempted: false,
        spuriousLogoutBlocked: false,
        lastColdBackupAt: 0,
        error: null
      };
      sessionsMap.set(sessionName, sessionObj);
    } else {
      if (sessionObj.reconnectTimer) {
        clearTimeout(sessionObj.reconnectTimer);
        sessionObj.reconnectTimer = null;
      }
      sessionObj.status = 'STARTING';
      sessionObj.error = null;
      sessionObj.spuriousLogoutBlocked = false;
    }

    sendWebhookPayload({
      event: 'session.status',
      session: sessionName,
      payload: { status: 'STARTING', session: sessionName }
    });

    const releaseSlot = await acquireLaunchSlot(20000);
    let slotReleased = false;
    const safeReleaseSlot = () => {
      if (slotReleased) return;
      slotReleased = true;
      try { releaseSlot(); } catch (_) {}
    };

    if (isShuttingDown) {
      safeReleaseSlot();
      sessionObj.status = 'STOPPED';
      return sessionObj;
    }

    console.log(`🚀 [${sessionName}] Preparing & launching WhatsApp Web client in visible Chromium...`);

    const profileDir = path.join(sessionsDir, `session-${sessionName}`);
    cleanStaleProfileLocks(profileDir);
    pruneWwebjsCache(WWEB_CACHE_DIR, 5);

    // Pre-launch LevelDB CRC32C check, torn-tail truncation repair, and A/B cold backup/restore
    if (!forceNew) {
      const checkRes = validateAndRepairSessionProfile(profileDir, SESSIONS_BACKUP_DIR, sessionName, {
        quarantineBaseDir: SESSIONS_QUARANTINE_DIR,
      });
      if (checkRes.action === 'healthy') {
        const now = Date.now();
        if (!sessionObj.lastColdBackupAt || (now - sessionObj.lastColdBackupAt) >= 15 * 60 * 1000) {
          const bkRes = commitColdSessionBackup(profileDir, SESSIONS_BACKUP_DIR, sessionName);
          if (bkRes.ok) {
            sessionObj.lastColdBackupAt = now;
            console.log(`💾 [${sessionName}] Verified cold A/B backup committed (${bkRes.slot}, ${Math.round(bkRes.indexedDbBytes / 1024)} KB IDB).`);
          }
        }
      } else if (checkRes.action !== 'new_profile') {
        console.warn(`🛠️ [${sessionName}] Pre-launch profile recovery [${checkRes.action}]:`, JSON.stringify(checkRes.repairedLogs || checkRes.detail || {}));
      }
    }

    const sessionStartTime = Date.now();
    const authStrategy = new ResilientLocalAuth({
      clientId: sessionName,
      dataPath: sessionsDir,
      onAutoLogoutBlocked: () => {
        sessionObj.spuriousLogoutBlocked = true;
      },
    });
    sessionObj.authStrategy = authStrategy;

    const client = new Client({
      authStrategy,
      takeoverOnConflict: false,
      takeoverTimeoutMs: 0,
      userAgent: false, // Prevents whatsapp-web.js from overriding with ancient macOS Chrome/101 UA
      evalOnNewDoc: getStoragePersistInitScript(),
      webVersionCache: {
        type: 'local',
        path: WWEB_CACHE_DIR,
      },
      puppeteer: createPuppeteerClientOptions(),
    });

    sessionObj.client = client;

    // Helper: Closes any extra/duplicate restored tabs in Chromium so only 1 single tab remains
    const enforceSingleTab = async () => {
      if (client.pupBrowser) {
        try {
          const pages = await client.pupBrowser.pages();
          if (pages.length > 1) {
            const primaryPage = client.pupPage || pages[0];
            for (const p of pages) {
              if (p !== primaryPage) {
                try { await p.close(); } catch (e) {}
              }
            }
          }
        } catch (e) {}
      }
    };

    client.on('qr', async (qr) => {
      if (sessionObj.client !== client) return;
      safeReleaseSlot();
      enforceSingleTab();
      try {
        const qrDataUrl = await QRCode.toDataURL(qr, { margin: 2, scale: 8 });
        sessionObj.qr = qrDataUrl;
        sessionObj.status = 'SCAN_QR_CODE';
        console.log(`📸 [${sessionName}] QR code generated. Ready for scan in UI.`);
        sendWebhookPayload({
          event: 'session.status',
          session: sessionName,
          payload: { status: 'SCAN_QR_CODE', session: sessionName, qr: qrDataUrl }
        });
      } catch (err) {
        console.error(`❌ [${sessionName}] QR conversion error:`, err);
      }
    });

    client.on('authenticated', () => {
      if (sessionObj.client !== client) return;
      enforceSingleTab();
      console.log(`🔐 [${sessionName}] WhatsApp Authenticated successfully!`);
      sessionObj.status = 'STARTING';
      sessionObj.qr = null;
    });

    client.on('auth_failure', (msg) => {
      if (sessionObj.client !== client) return;
      safeReleaseSlot();
      console.error(`❌ [${sessionName}] WhatsApp Authentication failure:`, msg);
      sessionObj.status = 'STOPPED';
      sessionObj.error = String(msg);
      sessionObj.qr = null;
      sendWebhookPayload({
        event: 'session.status',
        session: sessionName,
        payload: { status: 'STOPPED', session: sessionName, error: msg }
      });
    });

    client.on('ready', async () => {
      if (sessionObj.client !== client) return;
      safeReleaseSlot();
      await enforceSingleTab();
      const widUser = (client.info && client.info.wid && client.info.wid.user) ? client.info.wid.user : '';
      sessionObj.status = 'WORKING';
      sessionObj.phone = widUser;
      sessionObj.qr = null;
      sessionObj.error = null;
      sessionObj.reconnectAttempts = 0;
      sessionObj.recoveryAttempted = false;
      sessionObj.spuriousLogoutBlocked = false;

      const durationSec = ((Date.now() - sessionStartTime) / 1000).toFixed(1);
      console.log(`✅ [${sessionName}] WhatsApp session ready & operational in ${durationSec}s! Phone: ${widUser}`);

      sendWebhookPayload({
        event: 'session.status',
        session: sessionName,
        payload: { status: 'WORKING', session: sessionName, phone: widUser }
      });

      // Populate archived chats Set once on ready to eliminate CDP evaluates during hot message loop
      try {
        if (client.pupPage) {
          const archived = await client.pupPage.evaluate(() => {
            try {
              const col = window.require ? window.require('WAWebCollections') : null;
              if (col && col.Chat) {
                const models = col.Chat.getModelsArray ? col.Chat.getModelsArray() : (col.Chat.models || []);
                return models.filter(c => c && (c.archive === true || c.isArchived === true || c.archived === true || c.archive === 1))
                             .map(c => c.id?._serialized || c.id?.user || String(c.id));
              }
            } catch (e) {}
            return [];
          });
          if (Array.isArray(archived)) {
            sessionObj.archivedChats = new Set(archived.filter(Boolean));
            console.log(`🗂️ [${sessionName}] Pre-cached ${sessionObj.archivedChats.size} archived chats in memory.`);
          }

          // Cache ignored WhatsApp label chats + attach event-driven Backbone listeners (zero polling)
          const ignCount = await syncSessionIgnoredLabels(sessionObj, sessionName, true);
          console.log(`🏷️ [${sessionName}] Pre-cached ${ignCount} chat(s) in ignored WhatsApp label(s).`);

          // One-shot delayed sync (+6s) in case Business Label items finish syncing shortly after ready
          setTimeout(() => {
            if (sessionObj.client === client && sessionObj.status === 'WORKING') {
              syncSessionIgnoredLabels(sessionObj, sessionName, false).catch(() => {});
            }
          }, 6000);
        }
      } catch (e) {}
    });

    client.on('chat_archived', (chat, curr, prev) => {
      if (!sessionObj.archivedChats) sessionObj.archivedChats = new Set();
      const cid = chat.id?._serialized || (chat.id && chat.id.user ? `${chat.id.user}@c.us` : String(chat.id));
      if (curr) {
        sessionObj.archivedChats.add(cid);
      } else {
        sessionObj.archivedChats.delete(cid);
      }
    });

    client.on('disconnected', (reason) => {
      if (sessionObj.client !== client) return;
      safeReleaseSlot();
      console.warn(`⚠️ [${sessionName}] WhatsApp disconnected:`, reason);
      if (sessionObj.dedupeInterval) {
        clearInterval(sessionObj.dedupeInterval);
        sessionObj.dedupeInterval = null;
      }
      if (sessionObj.reconnectTimer) {
        clearTimeout(sessionObj.reconnectTimer);
        sessionObj.reconnectTimer = null;
      }
      sessionObj.status = 'STOPPED';
      sessionObj.qr = null;
      sessionObj.error = String(reason);

      if (isShuttingDown) return;

      const isExplicitLogout = Boolean(sessionObj.authStrategy && sessionObj.authStrategy.allowExplicitLogout);

      if (reason === 'LOGOUT') {
        if (!isExplicitLogout && !sessionObj.recoveryAttempted) {
          sessionObj.recoveryAttempted = true;
          console.warn(`🛡️ [${sessionName}] Spurious LOGOUT detected — attempting 1-shot cold A/B backup recovery...`);
          sessionObj.reconnectTimer = setTimeout(async () => {
            sessionObj.reconnectTimer = null;
            if (isShuttingDown || sessionObj.status !== 'STOPPED') return;
            try { await client.destroy(); } catch (_) {}
            await new Promise((r) => setTimeout(r, 600));
            const rest = restoreFromColdBackup(sessionDataDir, SESSIONS_BACKUP_DIR, sessionName, SESSIONS_QUARANTINE_DIR);
            if (rest.restored) {
              console.log(`🔄 [${sessionName}] Cold A/B backup restored cleanly, relaunching session...`);
              startWWebSession(sessionName, false).catch(() => {});
            } else {
              console.warn(`⚠️ [${sessionName}] No valid cold backup available for recovery; preserved profile on disk.`);
              sendWebhookPayload({
                event: 'session.status',
                session: sessionName,
                payload: { status: 'STOPPED', session: sessionName, reason }
              });
            }
          }, 1200);
          return;
        }

        sendWebhookPayload({
          event: 'session.status',
          session: sessionName,
          payload: { status: 'STOPPED', session: sessionName, reason }
        });
        return;
      }

      sendWebhookPayload({
        event: 'session.status',
        session: sessionName,
        payload: { status: 'STOPPED', session: sessionName, reason }
      });

      const backoffScheduleMs = [10000, 20000, 40000, 80000, 80000];
      const attempt = (sessionObj.reconnectAttempts || 0) + 1;
      sessionObj.reconnectAttempts = attempt;

      if (attempt <= backoffScheduleMs.length) {
        const delayMs = backoffScheduleMs[attempt - 1];
        console.log(`🔄 [${sessionName}] Reconnect attempt ${attempt}/${backoffScheduleMs.length} in ${Math.round(delayMs / 1000)}s...`);
        sessionObj.reconnectTimer = setTimeout(() => {
          sessionObj.reconnectTimer = null;
          if (!isShuttingDown && sessionObj.status === 'STOPPED') {
            startWWebSession(sessionName, false).catch(() => {});
          }
        }, delayMs);
      } else {
        console.error(`⛔ [${sessionName}] Max reconnect attempts (${backoffScheduleMs.length}) reached; stopping auto-reload loop.`);
        sessionObj.error = `Disconnected (${reason}) — paused after ${backoffScheduleMs.length} retries`;
      }
    });

    // Message Deduplication cache to prevent duplicate webhooks
    if (sessionObj.dedupeInterval) {
      clearInterval(sessionObj.dedupeInterval);
      sessionObj.dedupeInterval = null;
    }
    const processedMsgIds = new Set();
    sessionObj.dedupeInterval = setInterval(() => {
      if (processedMsgIds.size > 2000) {
        processedMsgIds.clear();
      }
    }, 60000);

    // Unified Message Handler: Captures 100% of messages (saved contacts, active chats, background sync, incoming & outgoing)
    const handleAnyMessage = async (msg) => {
      try {
        if (!msg) return;

        // Ensure msg.id._serialized exists for whatsapp-web.js internal evaluate calls (downloadMedia)
        if (msg.id) {
          if (!msg.id._serialized) {
            msg.id._serialized = msg.id.$1 || (msg.id.remote ? `${msg.id.fromMe ? 'true' : 'false'}_${msg.id.remote}_${msg.id.id}` : msg.id.id);
          }
        }
        const messageId = (msg.id && msg.id._serialized) ? msg.id._serialized : ((msg.id && (msg.id.$1 || msg.id.id)) ? (msg.id.$1 || msg.id.id) : String(Date.now()));
        
        const fromJid = msg.from || '';
        const toJid = msg.to || '';
        const isFromMe = Boolean(msg.fromMe);
        const body = msg.body || '';
        const msgTypeInit = String(msg.type || '').toLowerCase();
        const isVoiceInit = msgTypeInit === 'ptt' || msgTypeInit === 'audio' || msgTypeInit === 'voice';
        const hasMediaInit = Boolean(msg.hasMedia) || isVoiceInit;

        // Prevent duplicate processing - lock immediately in-memory (0ms)
        if (processedMsgIds.has(messageId)) return;
        const isEmptyPlaceholder = !isFromMe && !body.trim() && !hasMediaInit && !isVoiceInit;
        if (!isEmptyPlaceholder) {
          processedMsgIds.add(messageId);
        }

        // Skip status broadcast and groups
        if (fromJid.endsWith('@g.us') || toJid.endsWith('@g.us') || fromJid.includes('@broadcast') || fromJid === 'status@broadcast') return;

        // Skip archived chats completely using in-memory Set (0ms, 0 CPU, eliminates CDP evaluate)
        if (sessionObj.archivedChats && (sessionObj.archivedChats.has(fromJid) || sessionObj.archivedChats.has(toJid))) {
          console.log(`🗂️ [${sessionName}] Skipping message from archived chat: ${fromJid || toJid}`);
          return;
        }

        // Fast O(1) RAM check: skip inbound messages & voice notes from ignored WhatsApp labels (e.g. 'Issue')
        if (!isFromMe && isChatIgnoredByLabel(sessionObj, ignoredLabelsConfig, fromJid, null)) {
          console.log(`🏷️ [${sessionName}] Skipping message from ignored WhatsApp label chat: ${fromJid}`);
          return;
        }

        const msgType = String(msg.type || '').toLowerCase();
        const isVoice = msgType === 'ptt' || msgType === 'audio' || msgType === 'voice';
        let hasMedia = Boolean(msg.hasMedia) || isVoice;
        let audioBase64 = null;
        let audioMime = null;

        // If it's an inbound voice note / audio, download the media payload for Gemini AI
        if (!isFromMe && isVoice) {
          msg.hasMedia = true; // Overwrite false directPath on PTT messages
          for (let attempt = 1; attempt <= 4; attempt++) {
            try {
              console.log(`🎙️ [${sessionName}] Downloading incoming voice note from ${fromJid} (attempt ${attempt}/4)...`);
              let media = null;
              try {
                media = await msg.downloadMedia();
              } catch (e) {}

              // Direct page evaluate fallback if helper returned null/undefined
              if ((!media || !media.data) && sessionObj.client && sessionObj.client.pupPage) {
                try {
                  const evalResult = await sessionObj.client.pupPage.evaluate(async (rawMsgId, targetChatId) => {
                    const logs = [];
                    try {
                      const collections = window.require ? window.require('WAWebCollections') : null;
                      if (!collections) return { error: 'WAWebCollections not available', logs };
                      
                      const cleanId = String(rawMsgId);
                      const shortId = cleanId.split('_').pop(); // e.g. AC45FC18DBC9B7C6B066F2FCE5BD675A

                      const getModelId = (x) => {
                        if (!x || !x.id) return '';
                        if (typeof x.id === 'string') return x.id;
                        return x.id._serialized || x.id.$1 || x.id.id || String(x.id);
                      };

                      const isMatch = (x) => {
                        if (!x) return false;
                        const sid = getModelId(x);
                        return sid === cleanId || sid.includes(shortId) || (x.id && (x.id.id === shortId || x.id.$1 === cleanId || x.id.$1 === shortId));
                      };

                      let m = null;
                      // 1. Search in global Msg collection
                      if (collections.Msg) {
                        m = collections.Msg.get(cleanId) || collections.Msg.get(shortId);
                        if (!m && collections.Msg.getModelsArray) {
                          m = collections.Msg.getModelsArray().find(isMatch);
                        }
                      }

                      // 2. Search in Chat msgs
                      if (!m && collections.Chat && targetChatId) {
                        const chat = collections.Chat.get(targetChatId) || (collections.Chat.getModelsArray && collections.Chat.getModelsArray().find(c => String(c.id).includes(targetChatId)));
                        if (chat && chat.msgs) {
                          const chatMsgs = chat.msgs.getModelsArray ? chat.msgs.getModelsArray() : (chat.msgs.models || []);
                          m = chatMsgs.find(isMatch);
                        }
                      }

                      if (!m) {
                        return { error: `Msg model not found for ${cleanId} (shortId: ${shortId})`, logs };
                      }

                      logs.push(`Found msg model: type=${m.type}, hasMedia=${Boolean(m.mediaData)}`);

                      // 3. Try to download media if needed
                      if (m.downloadMedia && m.mediaData && m.mediaData.mediaStage !== 'RESOLVED') {
                        try {
                          await m.downloadMedia({ downloadEvenIfExpensive: true, rmrReason: 1 });
                          logs.push(`downloadMedia called, new stage=${m.mediaData?.mediaStage}`);
                        } catch (e) {
                          logs.push(`downloadMedia err: ${e.message}`);
                        }
                      }

                      // 4. Try to fetch directly from renderableUrl / blob
                      if (m.mediaData && m.mediaData.renderableUrl) {
                        try {
                          const resp = await fetch(m.mediaData.renderableUrl);
                          const buffer = await resp.arrayBuffer();
                          if (buffer && buffer.byteLength > 0 && window.WWebJS && window.WWebJS.arrayBufferToBase64Async) {
                            const b64 = await window.WWebJS.arrayBufferToBase64Async(buffer);
                            return { data: b64, mimetype: m.mimetype || m.mediaData.mimetype || 'audio/ogg', logs };
                          }
                        } catch (e) {
                          logs.push(`renderableUrl fetch err: ${e.message}`);
                        }
                      }

                      // 5. Fallback to downloadManager.downloadAndMaybeDecrypt
                      const dm = window.require ? window.require('WAWebDownloadManager') : null;
                      if (dm && dm.downloadManager) {
                        const mediaData = m.mediaData || {};
                        const decryptedMedia = await dm.downloadManager.downloadAndMaybeDecrypt({
                          directPath: m.directPath || mediaData.directPath,
                          encFilehash: m.encFilehash || mediaData.encFilehash,
                          filehash: m.filehash || mediaData.filehash,
                          mediaKey: m.mediaKey || mediaData.mediaKey,
                          mediaKeyTimestamp: m.mediaKeyTimestamp || mediaData.mediaKeyTimestamp,
                          type: m.type || 'ptt',
                          signal: new AbortController().signal,
                          downloadQpl: {
                            addAnnotations: function () { return this; },
                            addPoint: function () { return this; }
                          }
                        });

                        if (decryptedMedia && window.WWebJS && window.WWebJS.arrayBufferToBase64Async) {
                          const b64 = await window.WWebJS.arrayBufferToBase64Async(decryptedMedia);
                          return { data: b64, mimetype: m.mimetype || mediaData.mimetype || 'audio/ogg', logs };
                        }
                      }

                      return { error: 'No media extracted after all fallbacks', logs };
                    } catch (e) {
                      return { error: `Exception in evaluate: ${e.message}`, logs };
                    }
                  }, messageId, fromJid);

                  if (evalResult && evalResult.data) {
                    media = { data: evalResult.data, mimetype: evalResult.mimetype };
                  } else if (evalResult && evalResult.error) {
                    console.log(`🎙️ [${sessionName}] Audio extraction detail: ${evalResult.error} | logs: ${JSON.stringify(evalResult.logs)}`);
                  }
                } catch (e) {
                  console.warn(`⚠️ [${sessionName}] Evaluate execution error: ${e.message}`);
                }
              }

              if (media && media.data) {
                audioBase64 = media.data;
                audioMime = media.mimetype ? media.mimetype.split(';')[0] : 'audio/ogg';
                console.log(`🎙️ [${sessionName}] Voice note downloaded successfully (${Math.round(audioBase64.length / 1024)} KB, ${audioMime})`);
                break;
              }
            } catch (e) {
              console.warn(`⚠️ [${sessionName}] Could not download voice note (attempt ${attempt}): ${e?.message || e}`);
            }
            await new Promise(r => setTimeout(r, 600));
          }
        }

        // Skip inbound non-voice media-only messages (silent images, stickers, videos with NO text caption)
        if (!isFromMe && !body.trim() && hasMedia && !isVoice) {
          console.log(`📷 [${sessionName}] Skipping inbound media-only message (no text, non-voice) from ${fromJid}`);
          return;
        }

        const timestamp = msg.timestamp || Math.floor(Date.now() / 1000);
        const nowSec = Math.floor(Date.now() / 1000);

        // Skip historical messages synced from phone during startup (older than 60 seconds)
        // Ensures each new session starts completely fresh with 0 backlog
        if (nowSec - Number(timestamp) > 60) {
          console.log(`⌛ [${sessionName}] Skipping historical synced message (${nowSec - Number(timestamp)}s old): ${messageId}`);
          return;
        }

        if (isFromMe) {
          // Outbound message sent by human from phone/web -> triggers Human Takeover in backend
          const customerPhone = toJid.split('@')[0];
          console.log(`📤 [${sessionName}] Outbound message to ${toJid}: "${body.slice(0, 50)}"`);
          sendWebhookPayload({
            event: 'message',
            session: sessionName,
            payload: {
              id: messageId,
              session: sessionName,
              from: fromJid,
              to: toJid,
              chatId: toJid,
              phone: customerPhone,
              body: body,
              fromMe: true,
              timestamp: timestamp,
              hasMedia: hasMedia,
              type: msgType,
              isVoice: isVoice
            }
          });
        } else {
          // Inbound customer message (saved contacts, @lid, @c.us, active chats)
          const senderIdOnly = fromJid.split('@')[0];
          // Use in-memory pushname directly from message model to avoid heavy CDP evaluate
          let pushName = msg.notifyName || (msg._data && (msg._data.notifyName || msg._data.verifiedName));
          let realPhoneNumber = null;

          if (fromJid.endsWith('@lid')) {
            realPhoneNumber = await resolveLidToPhone(sessionObj.client, fromJid);
          } else {
            // For standard @c.us, senderPhone is directly the user digits of JID (0ms, 0 CDP calls)
            realPhoneNumber = senderIdOnly;
          }

          // Second O(1) label check using resolved phone number (handles @lid <-> @c.us label storage)
          if (realPhoneNumber && isChatIgnoredByLabel(sessionObj, ignoredLabelsConfig, fromJid, realPhoneNumber)) {
            console.log(`🏷️ [${sessionName}] Skipping message from ignored WhatsApp label chat (resolved phone): ${fromJid} -> ${realPhoneNumber}`);
            return;
          }

          const senderPhone = realPhoneNumber || senderIdOnly;
          if (!pushName || pushName === senderIdOnly) {
            pushName = senderPhone;
          }
          const displayBody = body || (isVoice ? '🎤 [Voice Note]' : '');
          const myWid = (sessionObj.client && sessionObj.client.info && sessionObj.client.info.wid && sessionObj.client.info.wid._serialized) || '';
          const { quotedBody, quotedFromMe } = extractQuotedInfo(msg._data, myWid);
          console.log(`📩 [${sessionName}] Inbound message from ${pushName} (${fromJid}${realPhoneNumber ? ` -> ${realPhoneNumber}` : ''}): "${displayBody.slice(0, 80)}"${quotedBody ? ` [Quoted: "${quotedBody.slice(0, 40)}"]` : ''} (isVoice: ${isVoice})`);
          sendWebhookPayload({
            event: 'message',
            session: sessionName,
            payload: {
              id: messageId,
              session: sessionName,
              from: fromJid,
              chatId: fromJid,
              phone: senderPhone,
              realPhone: realPhoneNumber,
              lid: fromJid.endsWith('@lid') ? fromJid : null,
              name: pushName,
              body: displayBody,
              quotedBody: quotedBody || null,
              quotedFromMe: quotedFromMe,
              fromMe: false,
              timestamp: timestamp,
              hasMedia: hasMedia,
              type: msgType,
              isVoice: isVoice,
              mediaData: audioBase64,
              mimeType: audioMime
            }
          });
        }
      } catch (err) {
        console.warn(`⚠️ [${sessionName}] Error handling message:`, err?.message);
      }
    };

    // Single event listener: message_create captures 100% of messages (inbound + outbound)
    // Removing the duplicate 'message' listener eliminates 50% of CDP evaluate and CPU load during chats
    client.on('message_create', handleAnyMessage);

    try {
      client.initialize().catch(err => {
        safeReleaseSlot();
        console.error(`❌ [${sessionName}] client.initialize() error:`, err?.message || err);
        sessionObj.status = 'STOPPED';
        sessionObj.error = err?.message || String(err);
      });
    } catch (err) {
      safeReleaseSlot();
      console.error(`❌ [${sessionName}] Launch exception:`, err);
      sessionObj.status = 'STOPPED';
      sessionObj.error = err?.message || String(err);
    }

    return sessionObj;
  })();

  sessionStartingLocks.set(sessionName, startPromise);
  try {
    return await startPromise;
  } finally {
    sessionStartingLocks.delete(sessionName);
  }
}

// REST Endpoints

app.get('/', (req, res) => {
  res.json({ app: 'CyberSolu Auto — WhatsApp Web Engine', status: 'OK', activeSessions: sessionsMap.size });
});

app.get('/health', (req, res) => {
  const sessionName = req.query.session || 'default';
  const sessionObj = sessionsMap.get(sessionName);
  res.json({ status: 'OK', session: sessionObj ? sessionObj.status : 'STOPPED' });
});

app.get('/api/debug/msg', async (req, res) => {
  const sessionName = req.query.session || 'default';
  const msgId = req.query.msgId;
  const sessionObj = sessionsMap.get(sessionName);
  if (!sessionObj || !sessionObj.client || !sessionObj.client.pupPage) {
    return res.status(503).json({ error: 'Session not active' });
  }

  try {
    const diag = await sessionObj.client.pupPage.evaluate(async (targetId) => {
      const collections = window.require ? window.require('WAWebCollections') : null;
      if (!collections || !collections.Msg) return { error: 'WAWebCollections not available' };
      
      const allMsgs = collections.Msg.getModelsArray ? collections.Msg.getModelsArray() : (collections.Msg.models || []);
      const pttMsgs = allMsgs.filter(m => m.type === 'ptt' || m.type === 'audio' || (m.mediaData && m.mediaData.type === 'ptt')).slice(-5);
      
      const summary = pttMsgs.map(m => ({
        id: m.id ? (m.id._serialized || m.id) : null,
        type: m.type,
        mimetype: m.mimetype,
        directPath: m.directPath,
        mediaData: m.mediaData ? {
          type: m.mediaData.type,
          mediaStage: m.mediaData.mediaStage,
          directPath: m.mediaData.directPath,
          renderableUrl: m.mediaData.renderableUrl,
          mimetype: m.mediaData.mimetype,
          filehash: m.mediaData.filehash ? 'present' : 'none',
          mediaKey: m.mediaData.mediaKey ? 'present' : 'none'
        } : null
      }));

      // Test downloading the last PTT message
      let testDownload = null;
      let downloadError = null;
      if (pttMsgs.length > 0) {
        const lastMsg = pttMsgs[pttMsgs.length - 1];
        try {
          if (lastMsg.downloadMedia && lastMsg.mediaData && lastMsg.mediaData.mediaStage !== 'RESOLVED') {
            await lastMsg.downloadMedia({ downloadEvenIfExpensive: true, rmrReason: 1 });
          }
          const dm = window.require ? window.require('WAWebDownloadManager') : null;
          if (dm && dm.downloadManager) {
            const md = lastMsg.mediaData || {};
            const buf = await dm.downloadManager.downloadAndMaybeDecrypt({
              directPath: lastMsg.directPath || md.directPath,
              encFilehash: lastMsg.encFilehash || md.encFilehash,
              filehash: lastMsg.filehash || md.filehash,
              mediaKey: lastMsg.mediaKey || md.mediaKey,
              mediaKeyTimestamp: lastMsg.mediaKeyTimestamp || md.mediaKeyTimestamp,
              type: lastMsg.type || 'ptt',
              signal: new AbortController().signal,
              downloadQpl: { addAnnotations: () => {}, addPoint: () => {} }
            });
            if (buf) {
              testDownload = { size: buf.byteLength, status: 'SUCCESS' };
            }
          }
        } catch (e) {
          downloadError = e.message || String(e);
        }
      }

      return {
        totalMsgsInRAM: allMsgs.length,
        pttCount: pttMsgs.length,
        recentPtt: summary,
        testDownload,
        downloadError
      };
    }, msgId);

    res.json(diag);
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
});

app.get('/api/qr', async (req, res) => {
  const sessionName = req.query.session || 'default';
  let sessionObj = sessionsMap.get(sessionName);

  if (!sessionObj || sessionObj.status === 'STOPPED') {
    try {
      sessionObj = await startWWebSession(sessionName, false);
    } catch (e) {}
  }

  res.json({
    status: sessionObj ? sessionObj.status : 'STOPPED',
    qr: sessionObj ? sessionObj.qr : null
  });
});

app.get('/api/sessions', (req, res) => {
  const list = [];
  sessionsMap.forEach((val, key) => {
    list.push({
      session: key,
      status: val.status,
      phone: val.phone || '',
      error: val.error
    });
  });
  res.json(list);
});

app.post('/api/sessions/enabled', (req, res) => {
  const list = Array.isArray(req.body?.sessions) ? req.body.sessions.map(s => String(s || '').trim()).filter(Boolean) : [];
  enabledSessionsFilter = new Set(list);
  console.log(`📋 Synced enabled sessions list from host: [${list.join(', ') || 'none'}]`);
  res.json({ status: 'OK', enabled: list });
});

app.post('/api/sessions/start', async (req, res) => {
  const sessionName = req.body.session || 'default';
  const forceNew = Boolean(req.body.scan_qr || req.body.force_new);
  try {
    const sessionObj = await startWWebSession(sessionName, forceNew);
    res.json({ status: sessionObj ? sessionObj.status : 'STARTING', session: sessionName });
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
});

app.post('/api/sessions/repair', async (req, res) => {
  const sessionName = req.body.session || 'default';
  const forceRollback = Boolean(req.body && req.body.rollback);
  try {
    const sessionObj = sessionsMap.get(sessionName);
    if (sessionObj) {
      if (sessionObj.dedupeInterval) {
        clearInterval(sessionObj.dedupeInterval);
        sessionObj.dedupeInterval = null;
      }
      if (sessionObj.reconnectTimer) {
        clearTimeout(sessionObj.reconnectTimer);
        sessionObj.reconnectTimer = null;
      }
      if (sessionObj.client) {
        try { await sessionObj.client.destroy(); } catch (e) {}
      }
      sessionsMap.delete(sessionName);
    }
    await new Promise(r => setTimeout(r, 500));
    const profileDir = path.join(SESSIONS_ROOT_DIR, `session-${sessionName}`);
    cleanStaleProfileLocks(profileDir);
    const repairResult = validateAndRepairSessionProfile(profileDir, SESSIONS_BACKUP_DIR, sessionName, {
      quarantineBaseDir: SESSIONS_QUARANTINE_DIR,
      forceRollbackIfBackupExists: forceRollback,
    });
    await startWWebSession(sessionName, false);
    res.json({ status: 'REPAIRED', session: sessionName, recovery: repairResult.action });
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
});

app.post('/api/sessions/reload', async (req, res) => {
  const sessionName = req.body.session || 'default';
  const sessionObj = sessionsMap.get(sessionName);
  if (!sessionObj || !sessionObj.client || !sessionObj.client.pupPage) {
    return res.status(404).json({ success: false, error: 'Session page not active' });
  }
  try {
    console.log(`♻️ Reloading WhatsApp Web tab for session [${sessionName}] to free in-page JS heap...`);
    await sessionObj.client.pupPage.reload({ waitUntil: 'domcontentloaded' });
    setTimeout(() => {
      if (sessionObj && sessionObj.client && sessionObj.status === 'WORKING') {
        syncSessionIgnoredLabels(sessionObj, sessionName, true).catch(() => {});
      }
    }, 5000);
    return res.json({ success: true, message: `Tab reloaded for [${sessionName}]`, session: sessionName });
  } catch (err) {
    console.error(`Failed to reload tab for [${sessionName}]:`, err);
    return res.status(500).json({ success: false, error: err.message });
  }
});

app.post('/api/sessions/logout', async (req, res) => {
  const sessionName = req.body.session || 'default';
  const sessionObj = sessionsMap.get(sessionName);

  if (sessionObj) {
    if (sessionObj.dedupeInterval) {
      clearInterval(sessionObj.dedupeInterval);
      sessionObj.dedupeInterval = null;
    }
    if (sessionObj.reconnectTimer) {
      clearTimeout(sessionObj.reconnectTimer);
      sessionObj.reconnectTimer = null;
    }
    if (sessionObj.authStrategy) {
      sessionObj.authStrategy.allowExplicitLogout = true;
    }
    if (sessionObj.client) {
      try { await sessionObj.client.logout(); } catch (e) {}
      try { await sessionObj.client.destroy(); } catch (e) {}
    }
  }

  const sessionDataDir = path.join(SESSIONS_ROOT_DIR, `session-${sessionName}`);
  const sessionBackupDir = path.join(SESSIONS_BACKUP_DIR, `session-${sessionName}`);
  try { fs.rmSync(sessionDataDir, { recursive: true, force: true }); } catch (e) {}
  try { fs.rmSync(sessionBackupDir, { recursive: true, force: true }); } catch (e) {}

  if (sessionObj) {
    sessionObj.status = 'STOPPED';
    sessionObj.qr = null;
    sessionObj.client = null;
    sessionObj.phone = null;
    sessionObj.error = 'Logged out';
  }

  sendWebhookPayload({
    event: 'session.status',
    session: sessionName,
    payload: { status: 'STOPPED', session: sessionName }
  });

  res.json({ status: 'LOGGED_OUT', session: sessionName });
});

app.delete('/api/sessions/:session', async (req, res) => {
  const sessionName = req.params.session;
  const sessionObj = sessionsMap.get(sessionName);

  if (sessionObj) {
    if (sessionObj.dedupeInterval) {
      clearInterval(sessionObj.dedupeInterval);
      sessionObj.dedupeInterval = null;
    }
    if (sessionObj.reconnectTimer) {
      clearTimeout(sessionObj.reconnectTimer);
      sessionObj.reconnectTimer = null;
    }
    if (sessionObj.authStrategy) {
      sessionObj.authStrategy.allowExplicitLogout = true;
    }
    if (sessionObj.client) {
      try { await sessionObj.client.destroy(); } catch (e) {}
    }
  }

  const sessionDataDir = path.join(SESSIONS_ROOT_DIR, `session-${sessionName}`);
  const sessionBackupDir = path.join(SESSIONS_BACKUP_DIR, `session-${sessionName}`);
  try { fs.rmSync(sessionDataDir, { recursive: true, force: true }); } catch (e) {}
  try { fs.rmSync(sessionBackupDir, { recursive: true, force: true }); } catch (e) {}

  sessionsMap.delete(sessionName);

  sendWebhookPayload({
    event: 'session.status',
    session: sessionName,
    payload: { status: 'DELETED', session: sessionName }
  });

  res.json({ status: 'DELETED', session: sessionName });
});

app.post('/api/sendText', async (req, res) => {
  try {
    const { chatId, phone, text, session } = req.body;
    const sessionName = session || 'default';
    const targetJid = formatChatId(chatId || phone);

    const sessionObj = sessionsMap.get(sessionName);
    if (!targetJid || !text) {
      return res.status(400).json({ error: 'Missing target chatId/phone or text' });
    }

    if (!sessionObj || sessionObj.status !== 'WORKING' || !sessionObj.client) {
      return res.status(503).json({ error: `WhatsApp session [${sessionName}] not connected` });
    }

    const sent = await sessionObj.client.sendMessage(targetJid, text);
    const sentId = (sent && sent.id && sent.id._serialized) ? sent.id._serialized : ((sent && sent.id && sent.id.id) ? sent.id.id : 'OK');
    console.log(`📤 [${sessionName}] Message dispatched to ${targetJid}: "${text.slice(0, 30)}..."`);
    res.json({ status: 'SUCCESS', id: sentId });
  } catch (err) {
    console.error('❌ Error sending message:', err.message);
    res.status(500).json({ error: err.message });
  }
});

app.post('/api/sendFile', async (req, res) => {
  try {
    const { chatId, phone, caption, file_path, filePath, file, filename, session } = req.body;
    const sessionName = session || 'default';
    let targetJid = formatChatId(chatId || phone);
    const targetPath = file_path || filePath;

    const sessionObj = sessionsMap.get(sessionName);
    if (!targetJid) {
      return res.status(400).json({ error: 'Missing target chatId or phone' });
    }

    if (!sessionObj || sessionObj.status !== 'WORKING' || !sessionObj.client) {
      return res.status(503).json({ error: `WhatsApp session [${sessionName}] not connected` });
    }

    // RESOLVE @lid FOR MEDIA ATTACHMENTS:
    // WhatsApp Web's internal media send pipeline crashes with memoize getter error
    // when targetJid is an @lid because WAWebCollections.Contact only indexes @c.us Wid contacts.
    if (targetJid.endsWith('@lid')) {
      let resolvedPhone = null;
      if (phone) {
        const cleanPhone = String(phone).split('@')[0].replace(/[^0-9]/g, '');
        if (cleanPhone && !targetJid.includes(cleanPhone)) {
          resolvedPhone = cleanPhone;
        }
      }
      if (!resolvedPhone) {
        resolvedPhone = await resolveLidToPhone(sessionObj.client, targetJid);
      }
      if (resolvedPhone) {
        console.log(`🔄 [${sessionName}] Resolved LID ${targetJid} -> ${resolvedPhone}@c.us for media dispatch`);
        targetJid = `${resolvedPhone}@c.us`;
      }
    }

    let media = null;

    if (file && file.data) {
      const mimetype = file.mimetype || 'application/octet-stream';
      media = new MessageMedia(mimetype, file.data, filename || file.filename || 'file');
    } else if (targetPath && fs.existsSync(targetPath)) {
      media = MessageMedia.fromFilePath(targetPath);
      if (filename) media.filename = filename;
    }

    if (media) {
      let sent;
      try {
        sent = await sessionObj.client.sendMessage(targetJid, media, { caption: caption || '' });
      } catch (sendErr) {
        // Defensive Fallback: If media send threw memoize/LID error, attempt emergency LID-to-phone conversion and retry
        const errStr = String(sendErr?.message || sendErr || '');
        if (targetJid.endsWith('@lid') || errStr.includes('getter') || errStr.includes('memoize')) {
          console.warn(`⚠️ [${sessionName}] Retrying media dispatch with resolved @c.us due to: ${errStr}`);
          const emergencyPhone = await resolveLidToPhone(sessionObj.client, chatId || targetJid);
          if (emergencyPhone) {
            const fallbackJid = `${emergencyPhone}@c.us`;
            sent = await sessionObj.client.sendMessage(fallbackJid, media, { caption: caption || '' });
            targetJid = fallbackJid;
          } else {
            throw sendErr;
          }
        } else {
          throw sendErr;
        }
      }

      const sentId = (sent && sent.id && sent.id._serialized) ? sent.id._serialized : ((sent && sent.id && sent.id.id) ? sent.id.id : 'OK');
      console.log(`📎 [${sessionName}] Media attachment dispatched to ${targetJid}`);
      return res.json({ status: 'SUCCESS', id: sentId });
    }

    if (caption) {
      const sent = await sessionObj.client.sendMessage(targetJid, caption);
      const sentId = (sent && sent.id && sent.id._serialized) ? sent.id._serialized : ((sent && sent.id && sent.id.id) ? sent.id.id : 'OK');
      return res.json({ status: 'SUCCESS', id: sentId });
    }

    res.status(400).json({ error: 'File path or data not found' });
  } catch (err) {
    console.error('❌ Error sending file:', err.message, err.stack);
    res.status(500).json({ error: err.message, stack: err.stack });
  }
});


// =========================================================================
// ON-DEMAND UNREAD CHATS CATCH-UP ENDPOINT
// Direct WhatsApp Web Store extraction for 100% reliability and 0ms speed
// =========================================================================
app.get('/api/unread-messages', async (req, res) => {
  const targetSession = req.query.session || 'all';
  const maxHours = parseFloat(req.query.maxHours) || 0;
  const cutoffTime = maxHours > 0 ? (Math.floor(Date.now() / 1000) - (maxHours * 3600)) : 0;

  const targetSessions = [];
  if (targetSession === 'all') {
    for (const [name, obj] of sessionsMap.entries()) {
      if (obj && obj.client && obj.status === 'WORKING') {
        targetSessions.push({ name, client: obj.client, pupPage: obj.client.pupPage });
      }
    }
  } else {
    const obj = sessionsMap.get(targetSession);
    if (obj && obj.client && obj.status === 'WORKING') {
      targetSessions.push({ name: targetSession, client: obj.client, pupPage: obj.client.pupPage });
    }
  }

  if (targetSessions.length === 0) {
    return res.json({
      success: true,
      totalUnread: 0,
      messages: [],
      note: 'No active WORKING sessions found'
    });
  }

  const allUnread = [];
  const activeIgnoredLabels = ignoredLabelsConfig.enabled ? Array.from(ignoredLabelsConfig.names) : [];

  for (const { name: sName, client, pupPage } of targetSessions) {
    try {
      if (pupPage) {
        const storeResults = await pupPage.evaluate((cutoff, ignoredNames) => {
          const results = [];
          try {
            const getChatModels = () => {
              if (window.Store && window.Store.Chat) {
                return window.Store.Chat.getModelsArray ? window.Store.Chat.getModelsArray() : (window.Store.Chat.models || window.Store.Chat._models || []);
              }
              if (typeof window.require === 'function') {
                try {
                  const col = window.require('WAWebCollections');
                  if (col && col.Chat) {
                    return col.Chat.getModelsArray ? col.Chat.getModelsArray() : (col.Chat.models || col.Chat._models || []);
                  }
                } catch (e) {}
              }
              return [];
            };

            // Build ignored label ID & JID sets once inside evaluate (<0.1ms)
            const ignoredIdSet = new Set();
            const ignoredJidSet = new Set();
            if (Array.isArray(ignoredNames) && ignoredNames.length > 0 && typeof window.require === 'function') {
              try {
                const col = window.require('WAWebCollections');
                if (col && col.Label) {
                  const targetSet = new Set(ignoredNames.map(n => String(n || '').trim().toLowerCase()).filter(Boolean));
                  const rawLabels = col.Label.getModelsArray ? col.Label.getModelsArray() : (col.Label.models || col.Label._models || []);
                  for (const l of rawLabels) {
                    if (!l) continue;
                    const lName = String(l.name || l.title || '').trim().toLowerCase();
                    if (!targetSet.has(lName)) continue;
                    const lId = String(l.id || (l.id && l.id._serialized) || '').trim();
                    if (lId) ignoredIdSet.add(lId);
                    const items = l.labelItemCollection
                      ? (l.labelItemCollection.getModelsArray ? l.labelItemCollection.getModelsArray() : (l.labelItemCollection.models || l.labelItemCollection._models || []))
                      : [];
                    for (const item of items) {
                      if (item && item.parentType === 'Chat' && item.parentId) {
                        ignoredJidSet.add(String(item.parentId).trim());
                      }
                    }
                  }
                }
              } catch (e) {}
            }

            const chatList = getChatModels();

            for (const c of chatList) {
              if (!c || !c.id) continue;
              const jid = c.id._serialized || c.id.user || '';
              if (jid.endsWith('@g.us') || jid.includes('@broadcast') || jid.includes('@newsletter')) continue;

              // Ignore archived chats completely
              if (c.archive === true || c.isArchived === true || c.archived === true || c.archive === 1) continue;

              // Ignore chats tagged with any ignored WhatsApp label (e.g. 'Issue')
              if (ignoredJidSet.has(jid)) continue;
              if (ignoredIdSet.size > 0 && Array.isArray(c.labels) && c.labels.some(id => ignoredIdSet.has(String(id)))) continue;

              const unread = Number(c.unreadCount || c.unreadMsgCount || (c.hasUnread ? 1 : 0) || 0);
              const markedUnread = Boolean(c.markedUnread);

              // Only chats with unreadCount > 0 or marked unread
              if (unread <= 0 && !markedUnread) continue;

              // Collect unread customer messages + quoted context + recent agent questions in one evaluate pass
              let lastMsg = null;
              const chatMsgs = c.msgs ? (c.msgs.getModelsArray ? c.msgs.getModelsArray() : (c.msgs.models || c.msgs._models || [])) : [];
              const unreadTexts = [];
              const quotedTexts = [];
              const priorAgentTexts = [];
              let quotedFromMe = false;
              let hasVoice = false;
              const unreadLimit = Math.max(unread, 1);
              let collected = 0;

              for (let i = chatMsgs.length - 1; i >= 0; i--) {
                const m = chatMsgs[i];
                if (!m) continue;
                const isFromMe = Boolean(m.fromMe || (m.id && m.id.fromMe));
                if (isFromMe) {
                  // Collect up to 2 recent agent/bot messages right above unread batch for context, then stop
                  let j = i;
                  let agentCount = 0;
                  while (j >= 0 && agentCount < 2 && (i - j) < 6) {
                    const am = chatMsgs[j];
                    j--;
                    if (!am) continue;
                    const amFromMe = Boolean(am.fromMe || (am.id && am.id.fromMe));
                    if (!amFromMe) break;
                    const aText = (am.body || am.caption || '').trim();
                    if (aText && !aText.startsWith('/9j/') && aText.length <= 280) {
                      priorAgentTexts.unshift(aText.length > 140 ? aText.slice(0, 140) + '...' : aText);
                      agentCount++;
                    }
                  }
                  break;
                }
                if (!lastMsg) {
                  lastMsg = m;
                }
                const mType = String(m.type || '').toLowerCase();
                const mIsVoice = (mType === 'ptt' || mType === 'audio' || mType === 'voice');
                if (mIsVoice) hasVoice = true;

                // Read inline quoted message model if customer swiped/replied to a specific message
                const qm = m.quotedMsg || (m._data && m._data.quotedMsg) || null;
                if (qm && quotedTexts.length < 2) {
                  const qTitle = (qm.title || '').trim();
                  const qMain = (qm.body || qm.caption || qm.description || qm.pollName || '').trim();
                  const qCombined = (qTitle && qMain && qTitle !== qMain && !qMain.includes(qTitle)) ? `${qTitle} - ${qMain}` : (qTitle || qMain);
                  if (qCombined) {
                    quotedTexts.unshift(qCombined.length > 120 ? qCombined.slice(0, 120) + '...' : qCombined);
                    if (qm.id && qm.id.fromMe) quotedFromMe = true;
                  }
                }

                const text = (m.body || m.caption || (mIsVoice ? '🎤 [Voice Note]' : '')).trim();
                if (text) {
                  unreadTexts.unshift(text); // Preserve chronological order
                }
                collected++;
                if (collected >= unreadLimit && collected >= 5) {
                  break;
                }
              }

              // Fallback to lastReceivedKey
              if (!lastMsg && c.lastReceivedKey && window.Store && window.Store.Msg) {
                try {
                  lastMsg = window.Store.Msg.get(c.lastReceivedKey);
                } catch (e) {}
              }

              let msgTimestamp = c.t || (lastMsg ? (lastMsg.t || lastMsg.timestamp) : 0) || 0;
              if (cutoff > 0 && msgTimestamp > 0 && msgTimestamp < cutoff) {
                continue; // Skip by time cutoff
              }

              let body = unreadTexts.length > 0 ? unreadTexts.join(" | ") : '';
              let isVoice = hasVoice;
              let msgId = `UNREAD_${c.id._serialized || c.id.$1 || c.id.user}_${Date.now()}`;

              if (lastMsg) {
                msgId = lastMsg.id ? (lastMsg.id._serialized || lastMsg.id.$1 || lastMsg.id.id || msgId) : msgId;
                if (!body) {
                  body = lastMsg.body || lastMsg.caption || '';
                }
                const mType = String(lastMsg.type || '').toLowerCase();
                if (mType === 'ptt' || mType === 'audio' || mType === 'voice') {
                  isVoice = true;
                }
              } else if (!body) {
                body = c.previewMessage ? (c.previewMessage.body || c.previewMessage.caption || '') : '';
              }

              if (isVoice && !body) {
                body = '🎤 [Voice Note]';
              }

              const customerName = c.formattedTitle || c.name || (c.contact ? (c.contact.pushname || c.contact.name || '') : '') || '';

              results.push({
                chatId: jid,
                customerName: customerName,
                unreadCount: unread || 1,
                messageId: msgId,
                body: body,
                quotedBody: quotedTexts.length > 0 ? quotedTexts.join(' | ') : null,
                quotedFromMe: quotedFromMe,
                priorAgentContext: priorAgentTexts.length > 0 ? priorAgentTexts.join(' | ') : null,
                isVoice: isVoice,
                timestamp: msgTimestamp || Math.floor(Date.now() / 1000)
              });
            }
          } catch (e) {
            results.push({ error: e.message });
          }
          return results;
        }, cutoffTime, activeIgnoredLabels);

        if (Array.isArray(storeResults)) {
          for (const item of storeResults) {
            if (item && !item.error && item.chatId) {
              allUnread.push({
                session: sName,
                chatId: item.chatId,
                customerName: item.customerName,
                unreadCount: item.unreadCount,
                messageId: item.messageId,
                body: item.body,
                quotedBody: item.quotedBody || null,
                quotedFromMe: Boolean(item.quotedFromMe),
                priorAgentContext: item.priorAgentContext || null,
                isVoice: item.isVoice,
                timestamp: item.timestamp,
                timeFormatted: new Date(item.timestamp * 1000).toLocaleString()
              });
            }
          }
        }
      }
    } catch (err) {
      console.warn(`⚠️ [${sName}] pupPage.evaluate unread scan error:`, err.message);
    }
  }

  return res.json({
    success: true,
    totalUnread: allUnread.length,
    messages: allUnread
  });
});

app.get('/api/ignored-labels', (req, res) => {
  const sessionCounts = {};
  let totalIgnoredChats = 0;
  for (const [sName, sObj] of sessionsMap.entries()) {
    const cnt = sObj && typeof sObj.ignoredLabelChatCount === 'number' ? sObj.ignoredLabelChatCount : 0;
    sessionCounts[sName] = cnt;
    totalIgnoredChats += cnt;
  }
  res.json({
    success: true,
    enabled: ignoredLabelsConfig.enabled,
    labels: Array.from(ignoredLabelsConfig.names),
    sessions: sessionCounts,
    totalIgnoredChats
  });
});

app.post('/api/ignored-labels', async (req, res) => {
  try {
    const { enabled, labels } = req.body || {};
    if (typeof enabled === 'boolean') {
      ignoredLabelsConfig.enabled = enabled;
    }
    if (labels !== undefined) {
      ignoredLabelsConfig.names = normalizeLabelNames(labels);
    }

    const sessionCounts = {};
    let totalIgnoredChats = 0;
    for (const [sName, sObj] of sessionsMap.entries()) {
      if (sObj && sObj.status === 'WORKING' && sObj.client) {
        const cnt = await syncSessionIgnoredLabels(sObj, sName, true);
        sessionCounts[sName] = cnt;
        totalIgnoredChats += cnt;
      } else if (sObj) {
        sObj.ignoredLabelIds = new Set();
        sObj.ignoredLabelJids = new Set();
        sObj.ignoredLabelChatCount = 0;
        sessionCounts[sName] = 0;
      }
    }

    console.log(`🏷️ Ignored Labels synced (enabled=${ignoredLabelsConfig.enabled}, labels=[${Array.from(ignoredLabelsConfig.names).join(', ')}], matched=${totalIgnoredChats})`);
    res.json({
      success: true,
      enabled: ignoredLabelsConfig.enabled,
      labels: Array.from(ignoredLabelsConfig.names),
      sessions: sessionCounts,
      totalIgnoredChats
    });
  } catch (err) {
    res.status(500).json({ success: false, error: err.message });
  }
});

app.get('/api/debug/label', async (req, res) => {
  const sessionName = req.query.session || 'default';
  const sessionObj = sessionsMap.get(sessionName);
  if (!sessionObj || !sessionObj.client) return res.status(503).json({ error: 'offline' });
  try {
    const debug = await sessionObj.client.pupPage.evaluate(() => {
      let labelsInfo = [];
      try {
        const collections = window.require('WAWebCollections');
        if (collections && collections.Label) {
          const raw = collections.Label.getModelsArray ? collections.Label.getModelsArray() : collections.Label.models;
          labelsInfo = (raw || []).map(l => {
            const items = l.labelItemCollection ? (l.labelItemCollection.getModelsArray ? l.labelItemCollection.getModelsArray() : (l.labelItemCollection.models || [])) : [];
            return {
              id: l.id,
              name: l.name,
              itemsCount: items.length,
              sampleItem: items[0] ? { parentId: items[0].parentId, parentType: items[0].parentType } : null
            };
          });
        }
      } catch (e) {
        labelsInfo = [{ error: e.message }];
      }
      return {
        hasWAWebCollections: typeof window.require === 'function',
        labelsCount: labelsInfo.length,
        labels: labelsInfo
      };
    });
    res.json(debug);
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
});

app.get('/api/debug/test-contact', async (req, res) => {
  const sessionName = req.query.session || 'default';
  const sessionObj = sessionsMap.get(sessionName);
  if (!sessionObj || !sessionObj.client) return res.status(503).json({ error: 'offline' });
  try {
    const testResult = await sessionObj.client.pupPage.evaluate(async () => {
      const collections = window.require('WAWebCollections');
      const label642 = collections.Label.get('642');
      const items = label642 ? (label642.labelItemCollection.getModelsArray ? label642.labelItemCollection.getModelsArray() : label642.labelItemCollection.models) : [];
      const chatItem = items.find(it => it.parentType === 'Chat' && it.parentId);
      if (!chatItem) return { error: 'no chat item found' };

      const jid = String(chatItem.parentId);
      const contactObj = collections.Contact ? collections.Contact.get(jid) : null;
      let resolvedPhone = null;
      try {
        if (window.WWebJS && window.WWebJS.enforceLidAndPnRetrieval) {
          const r = await window.WWebJS.enforceLidAndPnRetrieval(jid);
          resolvedPhone = r?.phone?._serialized || null;
        }
      } catch (e) {
        resolvedPhone = e.message;
      }

      return {
        jid,
        contactObjKeys: contactObj ? Object.keys(contactObj) : [],
        contactPhoneNumber: contactObj?.phoneNumber,
        contactName: contactObj?.name,
        contactPushname: contactObj?.pushname,
        contactIsMyContact: contactObj?.isMyContact,
        contactIsAddressBook: contactObj?.isAddressBookContact,
        resolvedPhone
      };
    });
    res.json(testResult);
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
});

app.get('/api/labels', async (req, res) => {
  const sessionName = req.query.session || 'default';
  const sessionObj = sessionsMap.get(sessionName);
  if (!sessionObj || sessionObj.status !== 'WORKING' || !sessionObj.client) {
    return res.status(503).json({ error: `Session [${sessionName}] not connected` });
  }
  try {
    const listData = await sessionObj.client.pupPage.evaluate(() => {
      const out = [];
      try {
        const collections = window.require('WAWebCollections');
        if (collections && collections.Label) {
          const raw = collections.Label.getModelsArray ? collections.Label.getModelsArray() : (collections.Label.models || collections.Label._models || []);
          for (const l of raw) {
            const lId = String(l.id || (l.id && l.id._serialized) || '');
            const lName = String(l.name || l.title || '');
            if (!lId && !lName) continue;

            const items = l.labelItemCollection ? (l.labelItemCollection.getModelsArray ? l.labelItemCollection.getModelsArray() : (l.labelItemCollection.models || l.labelItemCollection._models || [])) : [];
            
            // Count distinct chat JIDs (matching only Chat parentType)
            const chatJids = new Set();
            for (const item of items) {
              if (item.parentType === 'Chat' && item.parentId) {
                const jidStr = String(item.parentId);
                if (!jidStr.endsWith('@g.us')) {
                  chatJids.add(jidStr);
                }
              }
            }

            out.push({
              id: lId,
              name: lName,
              hexColor: l.hexColor || '#25D366',
              count: chatJids.size
            });
          }
        }
      } catch (e) {}
      return out;
    });

    res.json(listData);
  } catch (err) {
    console.error(`❌ Error fetching labels for [${sessionName}]:`, err);
    res.status(500).json({ error: err.message });
  }
});

app.post('/api/labels/save-contacts', async (req, res) => {
  const { session, labelId, startOrderId, overwriteExisting } = req.body;
  const sessionName = session || 'default';
  const sessionObj = sessionsMap.get(sessionName);
  if (!sessionObj || sessionObj.status !== 'WORKING' || !sessionObj.client) {
    return res.status(503).json({ error: `Session [${sessionName}] not connected` });
  }

  let startIdNum = parseInt(startOrderId, 10);
  if (isNaN(startIdNum)) {
    return res.status(400).json({ error: 'Invalid startOrderId. Must be an integer number.' });
  }

  try {
    const saveResult = await sessionObj.client.pupPage.evaluate(async (targetLabelId, startId, overwrite) => {
      const targetStr = String(targetLabelId);
      const matchedJids = new Set();
      const collections = window.require ? window.require('WAWebCollections') : null;

      if (!collections || !collections.Label) {
        return { error: 'WAWebCollections not ready' };
      }

      // 1. Find Label and get items
      const label = collections.Label.get(targetStr) || 
                    (collections.Label.getModelsArray ? collections.Label.getModelsArray().find(l => String(l.id) === targetStr || String(l.name) === targetStr) : null);
      if (label && label.labelItemCollection) {
        const items = label.labelItemCollection.getModelsArray ? label.labelItemCollection.getModelsArray() : (label.labelItemCollection.models || []);
        for (const item of items) {
          if (item.parentType === 'Chat' && item.parentId) {
            const jid = String(item.parentId);
            if (!jid.endsWith('@g.us')) matchedJids.add(jid);
          }
        }
      }

      // 2. Gather chat metadata and resolve clean phone numbers instantly from RAM
      const chatList = [];
      for (const jid of matchedJids) {
        let cleanPhone = '';
        let pushname = '';
        let contactName = '';
        let isSaved = false;
        let timestamp = 0;

        try {
          const chat = collections.Chat ? collections.Chat.get(jid) : null;
          const contact = collections.Contact ? collections.Contact.get(jid) : null;

          if (chat) {
            timestamp = chat.t || chat.timestamp || 0;
            contactName = chat.name || chat.formattedTitle || '';
          }

          if (contact) {
            pushname = contact.pushname || '';
            contactName = contact.name || contactName;

            // Resolve real phone number instantly from in-memory contact model
            if (contact.phoneNumber && contact.phoneNumber.user) {
              cleanPhone = String(contact.phoneNumber.user);
            } else if (contact.phoneNumber && contact.phoneNumber._serialized) {
              cleanPhone = String(contact.phoneNumber._serialized).split('@')[0];
            } else if (contact.phoneNumber && typeof contact.phoneNumber === 'string') {
              cleanPhone = contact.phoneNumber.replace(/\D/g, '');
            } else if (jid.includes('@c.us')) {
              cleanPhone = jid.split('@')[0];
            }

            if (!cleanPhone) cleanPhone = String(jid).split('@')[0];

            // Contact is genuinely saved only if in phone address book or has custom contact name
            isSaved = Boolean(
              contact.isAddressBookContact || 
              contact.isMyContact || 
              (contact.name && contact.name !== cleanPhone && contact.name !== pushname && !contact.name.startsWith('+'))
            );
          } else {
            cleanPhone = String(jid).split('@')[0];
          }
        } catch (e) {
          cleanPhone = String(jid).split('@')[0];
        }

        chatList.push({
          jid: String(jid),
          phone: cleanPhone,
          name: contactName || pushname || cleanPhone,
          pushname: pushname,
          isSaved: isSaved,
          timestamp: timestamp
        });
      }

      // Sort chronologically (earliest orders first)
      chatList.sort((a, b) => (a.timestamp || 0) - (b.timestamp || 0));

      // 3. Sequential numbering and saving
      let currentId = startId;
      let savedCount = 0;
      let skippedCount = 0;
      const details = [];

      const saveAction = window.require ? window.require('WAWebSaveContactAction') : null;

      for (const chat of chatList) {
        if (chat.isSaved && !overwrite) {
          skippedCount++;
          details.push({
            chatId: chat.jid,
            phone: chat.phone,
            action: 'skipped',
            name: chat.name,
            reason: 'Already saved'
          });
          continue;
        }

        const assignedName = String(currentId);
        currentId++;
        let success = false;

        // Action A: Save to WhatsApp address book with race protection
        try {
          if (saveAction && saveAction.saveContactAction && chat.phone) {
            const p = saveAction.saveContactAction({
              firstName: assignedName,
              lastName: '',
              phoneNumber: chat.phone,
              prevPhoneNumber: chat.phone,
              syncToAddressbook: false,
              username: undefined
            });
            await Promise.race([p, new Promise(r => setTimeout(r, 600))]);
            success = true;
          }
        } catch (e) {}

        // Action B: Update local contact display name model
        try {
          const c = collections.Contact ? collections.Contact.get(chat.jid) : null;
          if (c) {
            if (c.setDisplayName) await c.setDisplayName(assignedName);
            if (c.setName) await c.setName(assignedName);
            c.name = assignedName;
            c.formattedTitle = assignedName;
            success = true;
          }
        } catch (e) {}

        savedCount++;
        details.push({
          chatId: chat.jid,
          phone: chat.phone,
          assignedName: assignedName,
          action: 'saved',
          status: 'OK'
        });

        // Small 100ms pause between saves
        await new Promise(r => setTimeout(r, 100));
      }

      return {
        status: 'SUCCESS',
        totalChats: chatList.length,
        savedCount: savedCount,
        skippedCount: skippedCount,
        nextAvailableId: currentId,
        details: details
      };
    }, labelId, startIdNum, Boolean(overwriteExisting));

    if (saveResult && saveResult.error) {
      return res.status(500).json({ error: saveResult.error });
    }

    console.log(`🏷️ [${sessionName}] Order Saver completed: ${saveResult.savedCount} saved, ${saveResult.skippedCount} skipped.`);
    res.json(saveResult);

  } catch (err) {
    console.error(`❌ Error in save-contacts:`, err);
    res.status(500).json({ error: err.message });
  }
});

async function gracefulShutdownEngine(sourceSignal = 'API') {
  if (isShuttingDown) return;
  isShuttingDown = true;
  console.log(`🛑 [${sourceSignal}] Graceful shutdown started. Flushing & closing browsers...`);

  const workingSessionsToBackup = [];

  for (const [sName, sessionObj] of sessionsMap.entries()) {
    if (!sessionObj) continue;
    if (sessionObj.dedupeInterval) {
      clearInterval(sessionObj.dedupeInterval);
      sessionObj.dedupeInterval = null;
    }
    if (sessionObj.reconnectTimer) {
      clearTimeout(sessionObj.reconnectTimer);
      sessionObj.reconnectTimer = null;
    }
    const wasWorking = sessionObj.status === 'WORKING';
    if (wasWorking) {
      workingSessionsToBackup.push(sName);
    }
    if (sessionObj.client) {
      try {
        console.log(`Closing browser for [${sName}]...`);
        await sessionObj.client.destroy();
      } catch (e) {}
    }
  }

  if (workingSessionsToBackup.length > 0) {
    // Allow Windows OS handles on LevelDB LOCK / WAL files to close cleanly before cold snapshot
    await new Promise(r => setTimeout(r, 600));
    for (const sName of workingSessionsToBackup) {
      const profileDir = path.join(SESSIONS_ROOT_DIR, `session-${sName}`);
      const bkRes = commitColdSessionBackup(profileDir, SESSIONS_BACKUP_DIR, sName);
      if (bkRes.ok) {
        console.log(`💾 [${sName}] Shutdown cold A/B backup committed (${bkRes.slot}).`);
      }
    }
  }

  process.exit(0);
}

process.on('SIGINT', () => { gracefulShutdownEngine('SIGINT').catch(() => process.exit(0)); });
process.on('SIGTERM', () => { gracefulShutdownEngine('SIGTERM').catch(() => process.exit(0)); });

app.post('/api/shutdown', async (req, res) => {
  res.json({ status: 'SHUTTING_DOWN' });
  setTimeout(() => {
    gracefulShutdownEngine('HTTP').catch(() => process.exit(0));
  }, 50);
});

// Start Express Server & Auto-Restore Allowed Saved Sessions Sequentially
app.listen(PORT, async () => {
  console.log(`🚀 CyberSolu WhatsApp Web Engine (whatsapp-web.js) running on http://localhost:${PORT}`);
  pruneWwebjsCache(WWEB_CACHE_DIR, 5);

  // Brief window allows Python host (main.py) to push /api/sessions/enabled before auto-starting orphaned/disabled folders
  await new Promise(r => setTimeout(r, 2800));
  if (isShuttingDown) return;

  if (fs.existsSync(SESSIONS_ROOT_DIR)) {
    const folders = fs.readdirSync(SESSIONS_ROOT_DIR);
    const sessionFolders = folders.filter(f => f.startsWith('session-'));
    for (const folder of sessionFolders) {
      if (isShuttingDown) break;
      const sessionName = folder.replace('session-', '');
      if (enabledSessionsFilter !== null && !enabledSessionsFilter.has(sessionName)) {
        console.log(`⏭️ Skipping auto-start for disabled/unregistered folder [${sessionName}]`);
        continue;
      }
      if (!sessionsMap.has(sessionName)) {
        console.log(`🔄 Auto-starting saved WhatsApp Web session sequentially: [${sessionName}]...`);
        await startWWebSession(sessionName, false).catch(err => {
          console.error(`Failed to start session [${sessionName}]:`, err);
        });
      }
    }
  }
});
