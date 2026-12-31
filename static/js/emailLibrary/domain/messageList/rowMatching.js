// Local matching of loaded Email Library rows against search pills.
//
// The caller combines pills with AND and owns the row snapshots; this module
// only decides whether one row matches one pill. Text matching searches the
// same date label the search suggestions display, so that label is defined
// here once and the suggestion list imports it. Callers supply the clock,
// which is read at the same points the inline code read `new Date()`.

export function _formatEmailSuggestionDate(em, clock) {
  let d = null;
  if (em && em.date) {
    const parsed = new Date(em.date);
    if (Number.isFinite(parsed.getTime())) d = parsed;
  }
  if (!d && em && em.date_epoch) {
    const parsed = new Date(Number(em.date_epoch) * 1000);
    if (Number.isFinite(parsed.getTime())) d = parsed;
  }
  if (!d) return '';
  const now = new Date(clock.now());
  const opts = d.getFullYear() === now.getFullYear()
    ? { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' }
    : { month: 'short', day: 'numeric', year: 'numeric', hour: 'numeric', minute: '2-digit' };
  return d.toLocaleDateString(undefined, opts);
}

export function _emailMatchesPill(em, pill, clock) {
  if (!pill) return false;
  if (pill.type === 'contact') {
    const target = (pill.email || '').toLowerCase();
    if (!target) return false;
    if (String(em.from_address || '').toLowerCase() === target) return true;
    if (String(em.to || '').toLowerCase().includes(target)) return true;
    if (String(em.cc || '').toLowerCase().includes(target)) return true;
    return false;
  }
  if (pill.type === 'filter') {
    // Filter pills delegate to the server-side filter (state._libFilter)
    // or the has-attachments toggle. The list is already pre-filtered by
    // those when this runs, so the pill is effectively always-true here
    // — it lives in the pill bar purely as a visible affordance.
    return true;
  }
  // text pill — broad local-match
  const q = (pill.text || '').toLowerCase();
  if (!q) return true;
  return _matchesQuery(em, q, clock);
}

export function _matchesQuery(em, q, clock) {
  const needle = q.toLowerCase();
  const dateNeedle = _formatEmailSuggestionDate(em, clock).toLowerCase();
  const dateOnlyNeedle = dateNeedle.replace(/\s+\d{1,2}:\d{2}\s*(am|pm)?$/i, '');
  const rawDate = String(em.date || em.date_display || '').toLowerCase();
  return (
    String(em.subject || '').toLowerCase().includes(needle) ||
    String(em.from_name || '').toLowerCase().includes(needle) ||
    String(em.from_address || '').toLowerCase().includes(needle) ||
    String(em.to || '').toLowerCase().includes(needle) ||
    String(em.cc || '').toLowerCase().includes(needle) ||
    String(em.snippet || em.preview || '').toLowerCase().includes(needle) ||
    dateNeedle.includes(needle) ||
    dateOnlyNeedle.includes(needle) ||
    rawDate.includes(needle)
  );
}
