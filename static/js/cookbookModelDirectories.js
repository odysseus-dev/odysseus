// Directory chips contain remove glyphs, and displayed Unix roots can lose the leading slash.
export function normalizeCookbookModelDir(value) {
  let dir = String(value || '').replace(/[\u2715\u2716]/g, '').trim();
  // Windows "Copy as path" adds quotes.
  dir = dir.replace(/^(["'])(.*)\1$/, '$2').trim();
  if (/^[A-Za-z]:/.test(dir)) dir = dir.replace(/[\\/]+$/, '').replace(/^[A-Za-z]:$/, '$&\\');
  else dir = dir.replace(/(.)\/+$/, '$1');
  return /^(home|mnt|media|data|opt|srv|var)\//.test(dir) ? `/${dir}` : dir;
}
