'use strict';

/**
 * Normalizes a label list (array or comma/newline-separated string)
 * into a lowercase, trimmed Set for case-insensitive matching ('ISSUE' == 'Issue' == 'issue').
 */
function normalizeLabelNames(input) {
  const out = new Set();
  if (!input) return out;
  const items = Array.isArray(input) ? input : String(input).split(/[\n,]+/);
  for (const item of items) {
    const clean = String(item || '').trim().toLowerCase();
    if (clean) out.add(clean);
  }
  return out;
}

/**
 * Extracts normalized digit identifier from a WhatsApp JID or phone string.
 */
function extractDigits(value) {
  if (!value) return '';
  return String(value).split('@')[0].replace(/[^0-9]/g, '');
}

/**
 * Populates sessionObj.ignoredLabelIds and sessionObj.ignoredLabelJids
 * with raw JIDs, phone @c.us JIDs, and bare digits for fast O(1) lookups.
 */
function applyIgnoredLabelSyncResult(sessionObj, syncResult) {
  if (!sessionObj) return 0;
  const ids = new Set();
  const jids = new Set();
  let uniqueCount = 0;

  if (syncResult && Array.isArray(syncResult.matchedLabelIds)) {
    for (const id of syncResult.matchedLabelIds) {
      const s = String(id || '').trim();
      if (s) ids.add(s);
    }
  }

  if (syncResult && Array.isArray(syncResult.entries)) {
    const seenPrimary = new Set();
    for (const entry of syncResult.entries) {
      if (!entry) continue;
      const rawJid = typeof entry === 'string' ? entry.trim() : String(entry.jid || '').trim();
      const rawPhone = typeof entry === 'object' ? extractDigits(entry.phone || '') : '';

      if (rawJid) {
        jids.add(rawJid);
        seenPrimary.add(rawJid);
        const jidDigits = extractDigits(rawJid);
        if (jidDigits && !rawJid.endsWith('@lid')) {
          jids.add(jidDigits);
        }
      }
      if (rawPhone) {
        jids.add(rawPhone);
        jids.add(`${rawPhone}@c.us`);
      }
    }
    uniqueCount = seenPrimary.size;
  }

  sessionObj.ignoredLabelIds = ids;
  sessionObj.ignoredLabelJids = jids;
  sessionObj.ignoredLabelChatCount = uniqueCount;
  return uniqueCount;
}

/**
 * O(1) RAM lookup checking whether an inbound chat/phone belongs to any ignored WhatsApp label.
 */
function isChatIgnoredByLabel(sessionObj, ignoredLabelsConfig, jid, realPhone = null) {
  if (!ignoredLabelsConfig || !ignoredLabelsConfig.enabled) return false;
  if (!ignoredLabelsConfig.names || ignoredLabelsConfig.names.size === 0) return false;
  if (!sessionObj || !sessionObj.ignoredLabelJids || sessionObj.ignoredLabelJids.size === 0) return false;

  const set = sessionObj.ignoredLabelJids;
  if (jid) {
    const cleanJid = String(jid).trim();
    if (set.has(cleanJid)) return true;
    if (!cleanJid.endsWith('@lid')) {
      const digits = extractDigits(cleanJid);
      if (digits && set.has(digits)) return true;
    }
  }

  if (realPhone) {
    const phoneDigits = extractDigits(realPhone);
    if (phoneDigits && (set.has(phoneDigits) || set.has(`${phoneDigits}@c.us`))) {
      return true;
    }
  }

  return false;
}

module.exports = {
  normalizeLabelNames,
  extractDigits,
  applyIgnoredLabelSyncResult,
  isChatIgnoredByLabel,
};
