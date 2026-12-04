const express = require('express');
const cors = require('cors');
const QRCode = require('qrcode');
const fs = require('fs');
const fsp = fs.promises;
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
  getBrowserInitScript,
  shouldRunPreLaunchColdBackup,
  validateAndRepairSessionProfile,
  commitColdSessionBackup,
  restoreFromColdBackup,
  cleanStaleProfileLocks,
  pruneWwebjsCache,
} = require('./session_resilience');

const PORT = process.env.PORT || 3000;
const WEBHOOK_URL = process.env.WEBHOOK_URL || 'http://127.0.0.1:8000/webhook';
const WAHA_API_KEY = (process.env.WAHA_API_KEY || '').trim();
const ENGINE_BOOT_TIMESTAMP_SEC = Math.floor(Date.now() / 1000);
// Ignore historical phone-sync messages older than 5 minutes before engine launch;
// never drop live/delayed messages received after startup.
const ENGINE_LAUNCH_CUTOFF_SEC = ENGINE_BOOT_TIMESTAMP_SEC - 300;

const app = express();
app.use(cors({
  origin(origin, cb) {
    if (!origin || /^https?:\/\/(localhost|127\.0\.0\.1|\[::1\])(?::\d+)?$/i.test(origin)) {
      return cb(null, true);
    }
    return cb(null, false);
  },
}));
app.use(express.json({ limit: '50mb' }));
app.use(express.urlencoded({ extended: true, limit: '50mb' }));

if (WAHA_API_KEY) {
  app.use('/api', (req, res, next) => {
    const provided = req.header('x-api-key') || '';
    if (provided !== WAHA_API_KEY) {
      return res.status(401).json({ error: 'Unauthorized gateway request' });
    }
    return next();
  });
}

// Track browser crash handlers without silently hiding fatal programming errors
process.on('uncaughtException', (err) => {
  console.error('⚠️ [CyberSolu Web Engine] Uncaught exception safely handled:', err?.stack || err?.message || err);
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
let hostOrchestratingStart = false;
let launchQueueTail = Promise.resolve();

/**
 * Serializes Chromium launches sequentially across accounts so multiple accounts
 * never contend on 7200 RPM HDD disk I/O during boot; released immediately once
 * the active session hits ready/qr/error (90s max safety timeout).
 */
function acquireLaunchSlot(maxHoldMs = 90000) {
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
        const col = window.require ? window.require('WAWebCollections') : null;
        const out = { ready: Boolean(col && col.Label), matchedLabelIds: [], entries: [] };
        try {
          if (!col || !col.Label) return out;
          if (!targetList || targetList.length === 0) return out;
          const targetSet = new Set(targetList.map(n => String(n || '').trim().toLowerCase()).filter(Boolean));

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
        try {
          const col = window.require ? window.require('WAWebCollections') : null;
          if (col && col.Label) {
            window.__nexusLabelSyncBound = true;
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

    if (!result || !result.ready) {
      return sessionObj.ignoredLabelChatCount || 0;
    }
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

function sendWebhookPayload(eventData, retriesLeft = 1) {
  try {
    const data = JSON.stringify(eventData);
    const url = new URL(WEBHOOK_URL);
    const req = http.request(url, {
      method: 'POST',
      timeout: 5000,
      headers: {
        'Content-Type': 'application/json',
        'Content-Length': Buffer.byteLength(data)
      }
    });
    req.on('timeout', () => {
      req.destroy();
    });
    req.on('error', (err) => {
      if (retriesLeft > 0 && !isShuttingDown) {
        setTimeout(() => sendWebhookPayload(eventData, retriesLeft - 1), 1200);
      } else if (!isShuttingDown) {
        console.warn(`⚠️ [Webhook] Delivery failed for ${eventData?.event || 'event'}:`, err?.message || 'error');
      }
    });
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
        sessionObj.recoveringFromLogout = false;
        sessionObj.pendingReloadResync = false;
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
      try { await fsp.rm(sessionDataDir, { recursive: true, force: true }); } catch (e) {}
      try { await fsp.rm(sessionBackupFolder, { recursive: true, force: true }); } catch (e) {}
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
        recoveringFromLogout: false,
        pendingReloadResync: false,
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
      sessionObj.recoveringFromLogout = false;
      sessionObj.pendingReloadResync = false;
      sessionObj.spuriousLogoutBlocked = false;
    }

    sendWebhookPayload({
      event: 'session.status',
      session: sessionName,
      payload: { status: 'STARTING', session: sessionName }
    });

    sessionObj.authenticatedClient = null;
    sessionObj.readyClient = null;

    sessionObj.launchPromise = (async () => {
    const releaseSlot = await acquireLaunchSlot(90000);
    let slotReleased = false;
    const safeReleaseSlot = () => {
      if (slotReleased) return;
      slotReleased = true;
      try { releaseSlot(); } catch (_) {}
    };

    if (isShuttingDown || sessionsMap.get(sessionName) !== sessionObj || sessionObj.status !== 'STARTING') {
      safeReleaseSlot();
      if (sessionObj.status === 'STARTING') {
        sessionObj.status = 'STOPPED';
      }
      return;
    }

    console.log(`🚀 [${sessionName}] Preparing & launching WhatsApp Web client in natural Chromium...`);

    const profileDir = path.join(sessionsDir, `session-${sessionName}`);
    await cleanStaleProfileLocks(profileDir);

    // Async non-blocking LevelDB CRC32C check, torn-tail repair, and cold A/B backup (skip redundant copies on clean restarts)
    if (!forceNew) {
      const checkRes = await validateAndRepairSessionProfile(profileDir, SESSIONS_BACKUP_DIR, sessionName, {
        quarantineBaseDir: SESSIONS_QUARANTINE_DIR,
      });
      if (checkRes.action === 'healthy') {
        const now = Date.now();
        const needPreBackup =
          (!sessionObj.lastColdBackupAt || (now - sessionObj.lastColdBackupAt) >= 15 * 60 * 1000) &&
          (await shouldRunPreLaunchColdBackup(SESSIONS_BACKUP_DIR, sessionName));
        if (needPreBackup) {
          const bkRes = await commitColdSessionBackup(profileDir, SESSIONS_BACKUP_DIR, sessionName);
          if (bkRes.ok) {
            sessionObj.lastColdBackupAt = now;
            console.log(`💾 [${sessionName}] Verified cold A/B backup committed (${bkRes.slot}, ${Math.round(bkRes.indexedDbBytes / 1024)} KB IDB).`);
          }
        } else {
          console.log(`⚡ [${sessionName}] Verified healthy profile; skipped redundant pre-launch backup copy.`);
        }
      } else if (checkRes.action !== 'new_profile') {
        console.warn(`🛠️ [${sessionName}] Pre-launch profile recovery [${checkRes.action}]:`, JSON.stringify(checkRes.repairedLogs || checkRes.detail || {}));
      }
    }

    if (isShuttingDown || sessionsMap.get(sessionName) !== sessionObj || sessionObj.status !== 'STARTING') {
      safeReleaseSlot();
      return;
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
      authTimeoutMs: 90000,
      takeoverOnConflict: false,
      takeoverTimeoutMs: 0,
      userAgent: false, // Keep browser's authentic desktop Chrome UA instead of stale hardcoded overrides
      evalOnNewDoc: getBrowserInitScript(),
      webVersionCache: {
        type: 'local',
        path: WWEB_CACHE_DIR,
      },
      puppeteer: createPuppeteerClientOptions(),
    });

    sessionObj.client = client;

    // Helper: Closes extra tabs so only primary tab remains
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

    const applyDefaultDarkColorScheme = async () => {
      try {
        if (!client.pupPage) return;
        const isExplicitLight = await client.pupPage.evaluate(() => {
          try {
            return window.localStorage && window.localStorage.getItem('theme') === '"light"';
          } catch (_) {
            return false;
          }
        }).catch(() => false);
        if (!isExplicitLight) {
          await client.pupPage.emulateMediaFeatures([
            { name: 'prefers-color-scheme', value: 'dark' }
          ]).catch(() => {});
        }
      } catch (_) {}
    };

    client.on('qr', async (qr) => {
      if (sessionObj.client !== client) return;
      safeReleaseSlot();
      enforceSingleTab();
      applyDefaultDarkColorScheme();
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
      if (sessionObj.authenticatedClient === client) return;
      sessionObj.authenticatedClient = client;
      enforceSingleTab();
      applyDefaultDarkColorScheme();
      console.log(`🔐 [${sessionName}] WhatsApp Authenticated successfully!`);
      if (sessionObj.status !== 'WORKING') {
        sessionObj.status = 'STARTING';
      }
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
      sessionObj.recoveringFromLogout = false;
      if (sessionObj.readyClient === client) {
        sessionObj.status = 'WORKING';
        if (sessionObj.pendingReloadResync) {
          sessionObj.pendingReloadResync = false;
          await applyDefaultDarkColorScheme();
          await syncSessionIgnoredLabels(sessionObj, sessionName, true).catch(() => {});
          setTimeout(() => {
            if (sessionObj.client === client && sessionObj.status === 'WORKING') {
              syncSessionIgnoredLabels(sessionObj, sessionName, false).catch(() => {});
            }
          }, 6000);
        }
        return;
      }
      sessionObj.readyClient = client;
      await enforceSingleTab();
      await applyDefaultDarkColorScheme();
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
          sessionObj.recoveringFromLogout = true;
          // Detach active client pointer immediately so late Client.js inject()->qr events are ignored
          sessionObj.client = null;
          console.warn(`🛡️ [${sessionName}] Unexpected LOGOUT detected — verifying native IndexedDB before any cold rollback...`);
          sessionObj.reconnectTimer = setTimeout(async () => {
            sessionObj.reconnectTimer = null;
            if (isShuttingDown || !sessionObj.recoveringFromLogout) return;
            sessionObj.recoveringFromLogout = false;
            try {
              await Promise.race([
                client.destroy().catch(() => {}),
                new Promise((r) => setTimeout(r, 8000)),
              ]);
            } catch (_) {}
            await new Promise((r) => setTimeout(r, 800));
            await cleanStaleProfileLocks(sessionDataDir);
            const diag = await validateAndRepairSessionProfile(sessionDataDir, SESSIONS_BACKUP_DIR, sessionName, {
              quarantineBaseDir: SESSIONS_QUARANTINE_DIR,
              forceRollbackIfBackupExists: false,
            });
            if (diag.healthy) {
              console.log(`🔄 [${sessionName}] Profile ready (${diag.action}) — attempting 1 clean relaunch...`);
              startWWebSession(sessionName, false).catch((e) => {
                console.error(`❌ [${sessionName}] Post-LOGOUT relaunch failed:`, e?.message || e);
              });
            } else {
              console.warn(`⚠️ [${sessionName}] Session unhealthy after unexpected LOGOUT (${diag.action}); preserved profile on disk.`);
              sendWebhookPayload({
                event: 'session.status',
                session: sessionName,
                payload: { status: 'STOPPED', session: sessionName, reason, error: 'Session unlinked / QR scan required' }
              });
            }
          }, 400);
          return;
        }

        sessionObj.error = 'Session unlinked / QR scan required — profile preserved';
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

      if (['TOS_BLOCK', 'SMB_TOS_BLOCK', 'DEPRECATED_VERSION'].includes(String(reason))) {
        console.warn(`🛑 [${sessionName}] Terminal disconnect (${reason}); skipping automatic reconnect.`);
        return;
      }

      // Bounded exponential backoff that keeps retrying during extended Wi-Fi / power outages
      const backoffScheduleMs = [10000, 20000, 40000, 60000, 120000];
      const attempt = (sessionObj.reconnectAttempts || 0) + 1;
      sessionObj.reconnectAttempts = attempt;
      const delayMs = backoffScheduleMs[Math.min(attempt - 1, backoffScheduleMs.length - 1)];

      console.log(`🔄 [${sessionName}] Reconnect attempt ${attempt} in ${Math.round(delayMs / 1000)}s...`);
      sessionObj.reconnectTimer = setTimeout(() => {
        sessionObj.reconnectTimer = null;
        if (!isShuttingDown && sessionObj.status === 'STOPPED' && (!enabledSessionsFilter || enabledSessionsFilter.has(sessionName))) {
          startWWebSession(sessionName, false).catch(() => {});
        }
      }, delayMs);
    });

    // Sliding-window message deduplication cache (trims oldest entries instead of full wipe)
    if (sessionObj.dedupeInterval) {
      clearInterval(sessionObj.dedupeInterval);
      sessionObj.dedupeInterval = null;
    }
    const processedMsgIds = new Set();
    sessionObj.dedupeInterval = setInterval(() => {
      if (processedMsgIds.size > 2500) {
        const toRemove = processedMsgIds.size - 1500;
        let removed = 0;
        for (const id of processedMsgIds) {
          processedMsgIds.delete(id);
          if (++removed >= toRemove) break;
        }
      }
    }, 60000);

    // Unified Message Handler: Text automation + outgoing Human VA detection (voice processing removed)
    const handleAnyMessage = async (msg) => {
      try {
        if (!msg) return;

        if (msg.id && !msg.id._serialized) {
          msg.id._serialized = msg.id.$1 || (msg.id.remote ? `${msg.id.fromMe ? 'true' : 'false'}_${msg.id.remote}_${msg.id.id}` : msg.id.id);
        }
        const messageId = (msg.id && msg.id._serialized) ? msg.id._serialized : ((msg.id && (msg.id.$1 || msg.id.id)) ? (msg.id.$1 || msg.id.id) : String(Date.now()));

        const fromJid = msg.from || '';
        const toJid = msg.to || '';
        const isFromMe = Boolean(msg.fromMe);
        const body = msg.body || '';
        const msgType = String(msg.type || '').toLowerCase();
        const hasMedia = Boolean(msg.hasMedia) || msgType === 'ptt' || msgType === 'audio' || msgType === 'voice';

        if (processedMsgIds.has(messageId)) return;
        const isEmptyPlaceholder = !isFromMe && !body.trim() && !hasMedia;
        if (!isEmptyPlaceholder) {
          processedMsgIds.add(messageId);
        }

        // Skip status broadcast and groups
        if (fromJid.endsWith('@g.us') || toJid.endsWith('@g.us') || fromJid.includes('@broadcast') || fromJid === 'status@broadcast') return;

        // Skip archived chats completely using in-memory Set (0ms)
        if (sessionObj.archivedChats && (sessionObj.archivedChats.has(fromJid) || sessionObj.archivedChats.has(toJid))) {
          console.log(`🗂️ [${sessionName}] Skipping message from archived chat: ${fromJid || toJid}`);
          return;
        }

        // Fast O(1) RAM check: skip inbound messages from ignored WhatsApp labels
        if (!isFromMe && isChatIgnoredByLabel(sessionObj, ignoredLabelsConfig, fromJid, null)) {
          console.log(`🏷️ [${sessionName}] Skipping message from ignored WhatsApp label chat: ${fromJid}`);
          return;
        }

        // Ignore inbound non-text messages completely (voice notes, audio, images without caption, stickers)
        if (!isFromMe && !body.trim()) {
          if (hasMedia) {
            console.log(`🔇 [${sessionName}] Skipping inbound non-text/voice/media message from ${fromJid}`);
          }
          return;
        }

        const timestamp = msg.timestamp || Math.floor(Date.now() / 1000);

        // Ignore old historical phone-sync messages older than 5 minutes before engine launch.
        // Never drop messages arriving after launch (e.g. during brief Wi-Fi/power glitches).
        if (Number(timestamp) < ENGINE_LAUNCH_CUTOFF_SEC) {
          console.log(`⌛ [${sessionName}] Skipping pre-launch historical synced message: ${messageId}`);
          return;
        }

        if (isFromMe) {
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
              type: msgType
            }
          });
        } else {
          const senderIdOnly = fromJid.split('@')[0];
          let pushName = msg.notifyName || (msg._data && (msg._data.notifyName || msg._data.verifiedName));
          let realPhoneNumber = null;

          if (fromJid.endsWith('@lid')) {
            realPhoneNumber = await resolveLidToPhone(sessionObj.client, fromJid);
          } else {
            realPhoneNumber = senderIdOnly;
          }

          if (realPhoneNumber && isChatIgnoredByLabel(sessionObj, ignoredLabelsConfig, fromJid, realPhoneNumber)) {
            console.log(`🏷️ [${sessionName}] Skipping message from ignored WhatsApp label chat (resolved phone): ${fromJid} -> ${realPhoneNumber}`);
            return;
          }

          const senderPhone = realPhoneNumber || senderIdOnly;
          if (!pushName || pushName === senderIdOnly) {
            pushName = senderPhone;
          }
          const displayBody = body;
          const myWid = (sessionObj.client && sessionObj.client.info && sessionObj.client.info.wid && sessionObj.client.info.wid._serialized) || '';
          const { quotedBody, quotedFromMe } = extractQuotedInfo(msg._data, myWid);
          console.log(`📩 [${sessionName}] Inbound message from ${pushName} (${fromJid}${realPhoneNumber ? ` -> ${realPhoneNumber}` : ''}): "${displayBody.slice(0, 80)}"${quotedBody ? ` [Quoted: "${quotedBody.slice(0, 40)}"]` : ''}`);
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
              type: msgType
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
      client.initialize()
        .then(async () => {
          if (sessionObj.client !== client) return;
          sessionObj.initRetryCount = 0;
          await enforceSingleTab();
        })
        .catch(async (err) => {
          safeReleaseSlot();
          if (sessionObj.client !== client) return;
          const errMsg = err?.message || String(err);
          console.error(`❌ [${sessionName}] client.initialize() error:`, errMsg);
          sessionObj.status = 'STOPPED';
          sessionObj.error = errMsg;
          sessionObj.client = null;
          try {
            await Promise.race([
              client.destroy().catch(() => {}),
              new Promise((r) => setTimeout(r, 4000)),
            ]);
          } catch (_) {}

          sendWebhookPayload({
            event: 'session.status',
            session: sessionName,
            payload: { status: 'STOPPED', session: sessionName, error: errMsg }
          });

          const frameErr = /detached|context was destroyed|ERR_ABORTED|Target closed|Cannot read properties of null|WAWebSocketModel|Socket/i.test(errMsg);
          const timeoutErr = /timed out|timeout/i.test(errMsg);
          const tries = sessionObj.initRetryCount || 0;
          const maxRetries = frameErr ? 2 : (timeoutErr ? 1 : 0);
          if (!isShuttingDown && (frameErr || timeoutErr) && tries < maxRetries) {
            sessionObj.initRetryCount = tries + 1;
            const retryMs = timeoutErr ? 4000 : 3000;
            console.log(`🔄 [${sessionName}] Launch interruption (${timeoutErr ? 'timeout' : 'transient'}) — retrying (${sessionObj.initRetryCount}/${maxRetries}) in ${(retryMs / 1000).toFixed(1)}s...`);
            if (sessionObj.reconnectTimer) clearTimeout(sessionObj.reconnectTimer);
            sessionObj.reconnectTimer = setTimeout(() => {
              sessionObj.reconnectTimer = null;
              if (!isShuttingDown && sessionObj.status === 'STOPPED') {
                startWWebSession(sessionName, false).catch(() => {});
              }
            }, retryMs);
          }
        });
    } catch (err) {
      safeReleaseSlot();
      console.error(`❌ [${sessionName}] Launch exception:`, err);
      sessionObj.status = 'STOPPED';
      sessionObj.error = err?.message || String(err);
      sendWebhookPayload({
        event: 'session.status',
        session: sessionName,
        payload: { status: 'STOPPED', session: sessionName, error: sessionObj.error }
      });
    }
    })().catch((err) => {
      safeReleaseSlot();
      const errMsg = err?.message || String(err);
      console.error(`❌ [${sessionName}] Serialized launch error:`, errMsg);
      if (sessionsMap.get(sessionName) === sessionObj && sessionObj.status === 'STARTING') {
        sessionObj.status = 'STOPPED';
        sessionObj.error = errMsg;
        sendWebhookPayload({
          event: 'session.status',
          session: sessionName,
          payload: { status: 'STOPPED', session: sessionName, error: errMsg }
        });
      }
    });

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
  hostOrchestratingStart = true;
  const list = Array.isArray(req.body?.sessions) ? req.body.sessions.map(s => String(s || '').trim()).filter(Boolean) : [];
  enabledSessionsFilter = new Set(list);
  console.log(`📋 Synced enabled sessions list from host: [${list.join(', ') || 'none'}]`);
  res.json({ status: 'OK', enabled: list });
});

app.post('/api/sessions/start', async (req, res) => {
  hostOrchestratingStart = true;
  const sessionName = req.body.session || 'default';
  const forceNew = Boolean(req.body.scan_qr || req.body.force_new);
  if (enabledSessionsFilter) {
    enabledSessionsFilter.add(sessionName);
  }
  try {
    const existing = sessionsMap.get(sessionName);
    if (!forceNew && existing && existing.status === 'WORKING') {
      sendWebhookPayload({
        event: 'session.status',
        session: sessionName,
        payload: { status: 'WORKING', session: sessionName, phone: existing.phone || '' }
      });
      if (existing.client && existing.client.pupPage) {
        existing.client.pupPage.bringToFront().catch(() => {});
      }
      return res.json({ status: 'WORKING', session: sessionName, phone: existing.phone || '' });
    }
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
    await cleanStaleProfileLocks(profileDir);
    const repairResult = await validateAndRepairSessionProfile(profileDir, SESSIONS_BACKUP_DIR, sessionName, {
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
    sessionObj.pendingReloadResync = true;
    await sessionObj.client.pupPage.reload({ waitUntil: 'domcontentloaded' });
    setTimeout(() => {
      if (sessionObj && sessionObj.client && sessionObj.status === 'WORKING' && sessionObj.pendingReloadResync) {
        sessionObj.pendingReloadResync = false;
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
  if (enabledSessionsFilter) {
    enabledSessionsFilter.delete(sessionName);
  }
  const sessionObj = sessionsMap.get(sessionName);

  if (sessionObj) {
    sessionObj.recoveringFromLogout = false;
    sessionObj.pendingReloadResync = false;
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
      try {
        await Promise.race([
          sessionObj.client.destroy().catch(() => {}),
          new Promise((r) => setTimeout(r, 8000)),
        ]);
      } catch (e) {}
    }
  }

  await new Promise((r) => setTimeout(r, 600));
  const sessionDataDir = path.join(SESSIONS_ROOT_DIR, `session-${sessionName}`);
  const sessionBackupDir = path.join(SESSIONS_BACKUP_DIR, `session-${sessionName}`);
  try { await fsp.rm(sessionDataDir, { recursive: true, force: true, maxRetries: 4, retryDelay: 400 }); } catch (e) {}
  try { await fsp.rm(sessionBackupDir, { recursive: true, force: true, maxRetries: 4, retryDelay: 400 }); } catch (e) {}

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
  if (enabledSessionsFilter) {
    enabledSessionsFilter.delete(sessionName);
  }
  const sessionObj = sessionsMap.get(sessionName);

  if (sessionObj) {
    sessionObj.recoveringFromLogout = false;
    sessionObj.pendingReloadResync = false;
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
      try {
        await Promise.race([
          sessionObj.client.destroy().catch(() => {}),
          new Promise((r) => setTimeout(r, 8000)),
        ]);
      } catch (e) {}
    }
  }

  await new Promise((r) => setTimeout(r, 600));
  const sessionDataDir = path.join(SESSIONS_ROOT_DIR, `session-${sessionName}`);
  const sessionBackupDir = path.join(SESSIONS_BACKUP_DIR, `session-${sessionName}`);
  try { await fsp.rm(sessionDataDir, { recursive: true, force: true, maxRetries: 4, retryDelay: 400 }); } catch (e) {}
  try { await fsp.rm(sessionBackupDir, { recursive: true, force: true, maxRetries: 4, retryDelay: 400 }); } catch (e) {}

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
    } else if (process.env.WAHA_ALLOW_LOCAL_FILEPATH === '1' && targetPath && fs.existsSync(targetPath)) {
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
    console.error('❌ Error sending file:', err.message);
    res.status(500).json({ error: err.message });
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

                const text = (m.body || m.caption || '').trim();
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
              let msgId = `UNREAD_${c.id._serialized || c.id.$1 || c.id.user}_${Date.now()}`;

              if (lastMsg) {
                msgId = lastMsg.id ? (lastMsg.id._serialized || lastMsg.id.$1 || lastMsg.id.id || msgId) : msgId;
                if (!body) {
                  body = lastMsg.body || lastMsg.caption || '';
                }
              } else if (!body) {
                body = c.previewMessage ? (c.previewMessage.body || c.previewMessage.caption || '') : '';
              }

              // Skip unread chats that contain only voice/media with no text inquiry (voice feature removed)
              if (!body.trim()) {
                continue;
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

app.post('/api/labels/save-contacts/abort', async (req, res) => {
  const sessionName = (req.body && req.body.session) || 'default';
  const sessionObj = sessionsMap.get(sessionName);
  if (sessionObj && sessionObj.client && sessionObj.client.pupPage) {
    try {
      await sessionObj.client.pupPage.evaluate(() => {
        window.__nexusAbortSaveContacts = true;
      });
    } catch (_) {}
  }
  res.json({ status: 'ABORT_REQUESTED', session: sessionName });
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
      window.__nexusAbortSaveContacts = false;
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

      // 3. Sequential numbering and saving (honors abort signal from Stop button)
      let currentId = startId;
      let savedCount = 0;
      let skippedCount = 0;
      let aborted = false;
      const details = [];

      const saveAction = window.require ? window.require('WAWebSaveContactAction') : null;

      for (const chat of chatList) {
        if (window.__nexusAbortSaveContacts) {
          aborted = true;
          break;
        }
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

        await new Promise(r => setTimeout(r, 100));
      }

      return {
        status: aborted ? 'ABORTED' : 'SUCCESS',
        aborted,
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

    console.log(`🏷️ [${sessionName}] Order Saver finished (${saveResult.status}): ${saveResult.savedCount} saved, ${saveResult.skippedCount} skipped.`);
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
  const destroyTasks = [];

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
    if (sessionObj.status === 'WORKING') {
      workingSessionsToBackup.push(sName);
    }
    if (sessionObj.client) {
      const c = sessionObj.client;
      console.log(`Closing browser for [${sName}]...`);
      destroyTasks.push(
        Promise.race([
          c.destroy().catch(() => {}),
          new Promise((r) => setTimeout(r, 10000)),
        ])
      );
    }
  }

  if (destroyTasks.length > 0) {
    await Promise.allSettled(destroyTasks);
  }

  if (workingSessionsToBackup.length > 0) {
    // Allow Windows OS handles on LevelDB LOCK/WAL files to release cleanly, then back up sequentially to avoid HDD thrashing
    await new Promise(r => setTimeout(r, 1000));
    for (const sName of workingSessionsToBackup) {
      const profileDir = path.join(SESSIONS_ROOT_DIR, `session-${sName}`);
      const bkRes = await commitColdSessionBackup(profileDir, SESSIONS_BACKUP_DIR, sName);
      if (bkRes.ok) {
        console.log(`💾 [${sName}] Shutdown cold A/B backup committed (${bkRes.slot}).`);
      } else {
        console.warn(`⚠️ [${sName}] Shutdown cold backup skipped/failed: ${bkRes.reason}`);
      }
    }
  }

  if (httpServer4) {
    try { httpServer4.close(); } catch (_) {}
  }
  if (httpServer6) {
    try { httpServer6.close(); } catch (_) {}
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

// Dual loopback listeners (127.0.0.1 + ::1): keeps LAN 0.0.0.0/:: completely closed
// while preventing Windows IPv6 localhost fallback stalls (~2000ms -> ~2ms).
const httpServer4 = http.createServer(app);
const httpServer6 = http.createServer(app);
httpServer6.on('error', () => {});

httpServer4.listen(PORT, '127.0.0.1', async () => {
  httpServer6.listen(PORT, '::1');
  console.log(`🚀 CyberSolu WhatsApp Web Engine (whatsapp-web.js) running on http://127.0.0.1:${PORT} (dual-loopback)`);
  pruneWwebjsCache(WWEB_CACHE_DIR, 5).catch(() => {});

  // Wait briefly so Python host (main.py) can orchestrate enabled accounts without race
  await new Promise(r => setTimeout(r, 2500));
  if (isShuttingDown || hostOrchestratingStart) return;

  try {
    const entries = await fsp.readdir(SESSIONS_ROOT_DIR, { withFileTypes: true });
    const sessionFolders = entries.filter(e => e.isDirectory() && e.name.startsWith('session-')).map(e => e.name);
    for (const folder of sessionFolders) {
      if (isShuttingDown || hostOrchestratingStart) break;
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
  } catch (_) {}
});
