/* Retain the tab's current attachment selection and release copies after removal, reload, or close. */

export function createAttachmentDrafts({ getFiles }) {
  const releaseStorageKey = 'helios.attachmentDraftRelease';
  const uuidPattern = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
  const keepaliveLimit = 60000;
  let draftId = null;
  let desired = [];
  let saved = '[]';
  let running = null;
  let refresh = false;
  let activeController = null;
  let uncertainUpdate = false;
  let unloading = false;
  let recovering = false;
  const observed = new Set();
  const superseded = new Map();

  function isUuid(value) {
    return typeof value === 'string' && uuidPattern.test(value);
  }

  function readPendingReleases() {
    try {
      const parsed = JSON.parse(sessionStorage.getItem(releaseStorageKey) || '[]');
      if (!Array.isArray(parsed)) return [];
      return parsed
        .filter(entry => entry && typeof entry === 'object' && isUuid(entry.draftId) && Array.isArray(entry.released))
        .map(entry => ({
          draftId: entry.draftId,
          released: [...new Set(entry.released.filter(isUuid))].sort()
        }));
    } catch {
      return [];
    }
  }

  function writePendingReleases(entries) {
    try {
      if (entries.length) sessionStorage.setItem(releaseStorageKey, JSON.stringify(entries.slice(-20)));
      else sessionStorage.removeItem(releaseStorageKey);
    } catch { /* Draft cleanup still falls back to server TTL when session storage is unavailable. */ }
  }

  function rememberPendingRelease(id, released) {
    if (!isUuid(id)) return;
    const entries = readPendingReleases().filter(entry => entry.draftId !== id);
    entries.push({ draftId: id, released: [...new Set(released.filter(isUuid))].sort() });
    writePendingReleases(entries);
  }

  function forgetPendingRelease(id) {
    writePendingReleases(readPendingReleases().filter(entry => entry.draftId !== id));
  }

  function closeDraft(id, released, options) {
    const full = JSON.stringify({ close: true, attachment_ids: [], released_attachment_ids: released });
    const body = options.keepalive && full.length > keepaliveLimit
      ? JSON.stringify({ close: true, attachment_ids: [] })
      : full;
    return fetch(`/api/attachments/drafts/${id}`, {
      method: 'PUT', headers: { 'Content-Type': 'application/json' }, body, ...options
    });
  }

  async function flushPendingReleases() {
    if (unloading || recovering) return;
    recovering = true;
    try {
      for (const entry of readPendingReleases()) {
        if (unloading) return;
        try {
          const response = await closeDraft(entry.draftId, entry.released, { signal: AbortSignal.timeout(10000) });
          if (response.ok || response.status === 422) forgetPendingRelease(entry.draftId);
        } catch { /* Leave the release pending for the next connection or renewal. */ }
      }
    } finally { recovering = false; }
  }

  function getDesiredIds() {
    return [...new Set(getFiles().filter(file => file.reference.source === 'upload' && file.available !== false).map(file => file.reference.attachment_id))].sort();
  }

  function capture() {
    // Remember copies immediately, even if a later selection replaces the queued snapshot.
    desired = getDesiredIds();
    desired.forEach(identity => observed.add(identity));
  }

  function releasedIds() {
    const retained = new Set(desired);
    return [...observed].filter(identity => !retained.has(identity));
  }

  async function synchronize() {
    if (unloading) return;
    if (running) {
      await running;
      return synchronize();
    }
    if (!refresh && JSON.stringify(desired) === saved && !releasedIds().length) return;
    running = (async () => {
      while (!unloading && (refresh || JSON.stringify(desired) !== saved || releasedIds().length)) {
        refresh = false;
        const identities = [...desired];
        const released = releasedIds();
        const targetId = draftId ||= crypto.randomUUID();
        const controller = new AbortController();
        activeController = controller;
        let response;
        try {
          response = await fetch(`/api/attachments/drafts/${targetId}`, {
            method: 'PUT', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ attachment_ids: identities, released_attachment_ids: released }),
            signal: AbortSignal.any([controller.signal, AbortSignal.timeout(10000)])
          });
        } catch (error) {
          if (unloading) return;
          // A failed connection can leave a write in flight after a later discard succeeds.
          uncertainUpdate = true;
          throw error;
        } finally {
          if (activeController === controller) activeController = null;
        }
        if (unloading) return;
        if (!response.ok) {
          // Timeouts, disconnects, and server errors may hide an accepted write.
          uncertainUpdate ||= response.status === 408 || response.status === 499 || response.status >= 500;
          throw new Error('Could not retain the attachment selection. Check the connection and try again.');
        }
        if (draftId === targetId) {
          saved = JSON.stringify(identities);
          released.forEach(identity => { if (!desired.includes(identity)) observed.delete(identity); });
        }
      }
      // Release older leases only once the latest selection is durable, including after a retry.
      if (!unloading && superseded.size) {
        for (const [id, copies] of superseded) rememberPendingRelease(id, copies);
        superseded.clear();
        void flushPendingReleases();
      }
    })();
    try { await running; }
    finally { running = null; }
  }

  async function releaseOnPageHide(event) {
    if (event?.persisted || unloading) return;
    unloading = true;
    capture();
    const released = [...observed].sort();
    const hasServerState = saved !== '[]' || running !== null || uncertainUpdate;
    for (const [id, copies] of superseded) rememberPendingRelease(id, copies);
    superseded.clear();
    if (!hasServerState && !released.length) return;
    activeController?.abort();
    draftId ||= crypto.randomUUID();
    rememberPendingRelease(draftId, released);
    try {
      await closeDraft(draftId, released, { keepalive: true });
    } catch { /* Leave the release pending for the next page load or server expiry. */ }
  }

  function flush() {
    capture();
    return synchronize();
  }

  function schedule() {
    // Coalesce synchronous resets and restores before releasing any existing selection.
    queueMicrotask(() => { synchronize().catch(() => { /* Retry on the next change or renewal. */ }); });
  }

  function update() {
    capture();
    schedule();
  }

  function renew() {
    capture();
    refresh ||= desired.length > 0;
    schedule();
    void flushPendingReleases();
  }

  function init() {
    setInterval(renew, 15 * 60 * 1000);
    window.addEventListener('pageshow', renew);
    window.addEventListener('pagehide', releaseOnPageHide);
    window.addEventListener('online', flushPendingReleases);
    document.addEventListener('visibilitychange', () => { if (!document.hidden) renew(); });
    void flushPendingReleases();
    update();
  }

  function adopt(id) {
    if (!id || unloading) return;
    // Other conversations may still need uploads retained by this tab's previous lease.
    if (draftId && draftId !== id) superseded.set(draftId, [...observed]);
    superseded.delete(id);
    draftId = id;
    saved = '[]';
    capture();
    refresh = true;
    schedule();
  }

  return { init, update, flush, adopt };
}
