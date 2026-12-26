// Rank the supplied candidates in their original order. The coordinator owns
// the filter catalogue, icons, contact cache and choice of email snapshot.
import { _formatEmailSuggestionDate } from '../messageList/rowMatching.js';

function _scoreSuggestion(s, needle) {
  // Crude relevance: startsWith on name or email wins big; substring is fine.
  const n = (s.name || '').toLowerCase();
  const e = (s.email || '').toLowerCase();
  if (n.startsWith(needle) || e.startsWith(needle)) return 3;
  if (n.includes(needle) || e.includes(needle)) return 2;
  return 0;
}

function _scoreFilterOption(opt, needle) {
  for (const kw of opt.keywords) {
    if (kw === needle) return 4;
    if (kw.startsWith(needle)) return 3;
    if (kw.includes(needle)) return 2;
  }
  if (opt.label.toLowerCase().includes(needle)) return 2;
  return 0;
}

export function _rankSuggestions(needle, filterOptions, contacts, emails, clock, limit = 10) {
  const n = String(needle || '').trim().toLowerCase();
  if (!n) return [];
  const filterMatches = filterOptions
    .map(opt => ({ s: { kind: 'filter', value: opt.value, label: opt.label }, score: _scoreFilterOption(opt, n) }))
    .filter(x => x.score > 0);
  const contactMatches = contacts
    .map(s => ({ s: { kind: 'contact', ...s }, score: _scoreSuggestion(s, n) }))
    .filter(x => x.score > 0);
  // Label the first four matches in traversal order, even if the final limit
  // drops some of them. Each valid date reads the supplied clock here.
  const emailMatches = [];
  for (const em of emails) {
    const subj = String(em.subject || '').toLowerCase();
    const fromN = String(em.from_name || '').toLowerCase();
    let score = 0;
    if (subj.startsWith(n) || fromN.startsWith(n)) score = 3;
    else if (subj.includes(n) || fromN.includes(n)) score = 1;
    if (score > 0) {
      emailMatches.push({
        s: {
          kind: 'email',
          uid: em.uid,
          subject: em.subject || '(no subject)',
          from_name: em.from_name || em.from_address || '',
          date_label: _formatEmailSuggestionDate(em, clock),
        },
        score,
      });
    }
    if (emailMatches.length >= 4) break;
  }
  // Stable sorting preserves filter, contact, then email order on ties.
  return filterMatches.concat(contactMatches).concat(emailMatches)
    .sort((a, b) => b.score - a.score)
    .slice(0, limit)
    .map(x => x.s);
}
