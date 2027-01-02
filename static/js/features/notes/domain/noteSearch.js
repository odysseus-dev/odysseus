/** Note search matching for the panel. Substring per word, so partial typing still finds notes (as before); a plural query word also matches its singular in the note. Searched fields: title, content, tag (label) and task text. */

/** Lower-case words of a search box value; blank gives none. */
export function searchWords(query) {
  return String(query ?? '').toLowerCase().split(/\s+/).filter(Boolean);
}

/** Singular form of one lower-case word, by the same rule as src/tools/notes.py (_search_tokens). */
export function singularForm(word) {
  if (word.length > 4 && word.endsWith('ies')) return `${word.slice(0, -3)}y`;
  if (word.length > 3 && word.endsWith('s') && !word.endsWith('ss')) return word.slice(0, -1);
  return word;
}

/** Every word must occur in the note, in any order and not necessarily in the same field. */
export function noteMatchesSearch(note, rawQuery) {
  const words = searchWords(rawQuery);
  if (words.length === 0) return true;
  const fields = [note.title, note.content, note.label];
  if (Array.isArray(note.items)) for (const item of note.items) fields.push(item?.text);
  const haystack = fields.map(field => String(field ?? '').toLowerCase()).join('\n');
  return words.every(word => haystack.includes(word) || haystack.includes(singularForm(word)));
}
