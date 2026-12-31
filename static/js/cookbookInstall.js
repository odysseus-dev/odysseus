const INSTALL_KEY = 'cookbook-install-id';
const TASKS_KEY = 'cookbook-tasks';

export const knownInstallId = (storage = localStorage) => storage.getItem(INSTALL_KEY) || '';

/**
 * Forget what this browser kept for another install at the same address, so
 * models of a removed install do not show up as running in a new one.
 * Returns true when something was forgotten.
 */
export function adoptInstall(installId, storage = localStorage) {
  if (!installId) return false;
  const known = knownInstallId(storage);
  if (known === installId) return false;
  const keys = known
    ? Array.from({ length: storage.length }, (_, i) => storage.key(i)).filter(key => /^cookbook[-_]/.test(key || ''))
    : [TASKS_KEY];
  keys.forEach(key => storage.removeItem(key));
  storage.setItem(INSTALL_KEY, installId);
  return true;
}

/** A stopped server's log still ends with its "ready" line, so the log only counts while it lives. */
export function serveIsReady(liveStatus, logLooksReady) {
  return liveStatus === 'ready' || (!['stopped', 'error', 'completed'].includes(liveStatus) && logLooksReady);
}
