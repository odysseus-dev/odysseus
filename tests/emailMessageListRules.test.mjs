import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import { fileURLToPath } from 'node:url';
import { parse } from 'acorn';
import {
  _dateGroupEmailsWithPinned, _emailDateBucketLabel, _emailTimelineGapThreshold,
} from '../static/js/emailLibrary/domain/messageList/dateSections.js';
import {
  _emailMatchesPill, _formatEmailSuggestionDate, _matchesQuery,
} from '../static/js/emailLibrary/domain/messageList/rowMatching.js';

const read = (rel) => fs.readFileSync(fileURLToPath(new URL(rel, import.meta.url)), 'utf8');

// Local calendar rules depend on the runtime timezone, so each case pins one.
function inTimezone(timeZone, fn) {
  const previous = process.env.TZ;
  process.env.TZ = timeZone;
  try {
    return fn();
  } finally {
    if (previous === undefined) delete process.env.TZ;
    else process.env.TZ = previous;
  }
}

// A clock that counts reads; `times` lets a test advance it between reads.
function countingClock(...times) {
  const clock = {
    reads: 0,
    now() {
      const value = times[Math.min(clock.reads, times.length - 1)];
      clock.reads += 1;
      return value;
    },
  };
  return clock;
}

const local = (y, m, d, h = 12, min = 0, s = 0) => new Date(y, m - 1, d, h, min, s);
const monthDay = (d, withYear) => d.toLocaleDateString([], withYear
  ? { month: 'long', day: 'numeric', year: 'numeric' }
  : { month: 'long', day: 'numeric' });
const weekday = (d) => d.toLocaleDateString([], { weekday: 'long' });

test('section labels keep their day buckets, captions and year handling', () => {
  inTimezone('UTC', () => {
    const clock = { now: () => local(2026, 3, 10, 0, 30).getTime() };
    const label = (d) => _emailDateBucketLabel(d.toISOString(), clock);
    const daysBefore = (n) => local(2026, 3, 10 - n);
    assert.equal(label(local(2026, 3, 10, 0, 0, 0)), 'Today');
    assert.equal(label(local(2026, 3, 9, 23, 59, 59)), 'Yesterday');
    for (const n of [2, 6]) assert.equal(label(daysBefore(n)), weekday(daysBefore(n)), `${n} days`);
    for (const n of [7, 29]) assert.equal(label(daysBefore(n)), monthDay(daysBefore(n), false), `${n} days`);
    const buckets = [[30, '30 days ago'], [59, '30 days ago'], [60, '60 days ago'], [179, '150 days ago'],
      [180, '6 months ago'], [364, '6 months ago'], [365, '1 year ago'], [729, '1 year ago'], [730, '2 years ago']];
    for (const [n, caption] of buckets) assert.equal(label(daysBefore(n)), caption, `${n} days`);
    // A future date (clock skew) falls through to the plain month-day label.
    assert.equal(label(local(2026, 3, 11)), monthDay(local(2026, 3, 11), false));
    // Accepts the same value shapes as before: Date objects and epoch numbers.
    assert.equal(_emailDateBucketLabel(local(2026, 3, 10, 0, 5), clock), 'Today');
    assert.equal(_emailDateBucketLabel(local(2026, 3, 9).getTime(), clock), 'Yesterday');

    const january = { now: () => local(2026, 1, 5).getTime() };
    const lastYear = local(2025, 12, 28);
    assert.equal(_emailDateBucketLabel(lastYear.toISOString(), january), monthDay(lastYear, true));
  });
});

test('missing or invalid dates are Older and never read the clock', () => {
  const clock = countingClock(Date.UTC(2026, 2, 10));
  for (const value of [undefined, null, '', 0, 'not a date', NaN]) {
    assert.equal(_emailDateBucketLabel(value, clock), 'Older', String(value));
  }
  assert.equal(clock.reads, 0);
});

test('the clock is read once per labelled row, when that row is labelled', () => {
  inTimezone('UTC', () => {
    const value = local(2026, 3, 9, 23, 0).toISOString();
    // The inline code called `new Date()` on every label, so a render that
    // crosses midnight labels later rows against the new day. Keep that.
    const clock = countingClock(local(2026, 3, 9, 23, 59, 59).getTime(), local(2026, 3, 10, 0, 0, 1).getTime());
    assert.equal(_emailDateBucketLabel(value, clock), 'Today');
    assert.equal(_emailDateBucketLabel(value, clock), 'Yesterday');
    assert.equal(clock.reads, 2);

    const grouping = countingClock(local(2026, 3, 10).getTime());
    const rows = [{ date: value }, { date: 'bad' }, { date: local(2026, 3, 8).toISOString() }, {}];
    _dateGroupEmailsWithPinned(rows, 'recent', grouping);
    assert.equal(grouping.reads, 2, 'one read per row with a valid date');
  });
});

test('calendar days follow the runtime timezone, across DST changes', () => {
  const instant = new Date(Date.UTC(2026, 2, 9, 20, 0));
  const now = Date.UTC(2026, 2, 10, 2, 0);
  const clock = { now: () => now };
  assert.equal(inTimezone('Pacific/Kiritimati', () => _emailDateBucketLabel(instant.toISOString(), clock)), 'Today');
  assert.equal(inTimezone('Pacific/Honolulu', () => _emailDateBucketLabel(instant.toISOString(), clock)), 'Today');
  assert.equal(inTimezone('UTC', () => _emailDateBucketLabel(instant.toISOString(), clock)), 'Yesterday');

  inTimezone('America/New_York', () => {
    // 2026-03-08 has 23 hours, 2026-11-01 has 25.
    const spring = { now: () => local(2026, 3, 9, 0, 10).getTime() };
    assert.equal(_emailDateBucketLabel(local(2026, 3, 8, 0, 5).toISOString(), spring), 'Yesterday');
    assert.equal(_emailDateBucketLabel(local(2026, 3, 7, 23, 0).toISOString(), spring), weekday(local(2026, 3, 7)));
    const autumn = { now: () => local(2026, 11, 2, 0, 10).getTime() };
    assert.equal(_emailDateBucketLabel(local(2026, 11, 1, 0, 5).toISOString(), autumn), 'Yesterday');
    assert.equal(_emailDateBucketLabel(local(2026, 10, 31, 23, 55).toISOString(), autumn), weekday(local(2026, 10, 31)));
  });
});

test('the timeline gap threshold is 2.5 times the median gap, never below 90 days', () => {
  const day = 86400000;
  const at = (days) => ({ date: new Date(Date.UTC(2026, 0, 1) - days * day).toISOString() });
  assert.equal(_emailTimelineGapThreshold([]), 90);
  assert.equal(_emailTimelineGapThreshold([at(0)]), 90);
  assert.equal(_emailTimelineGapThreshold([at(0), at(0), { date: 'bad' }, {}]), 90, 'zero and invalid gaps are ignored');
  assert.equal(_emailTimelineGapThreshold([at(0), at(1), at(2), at(400)]), 90, 'dense list keeps the floor');
  assert.equal(_emailTimelineGapThreshold([at(0), at(40), at(80), at(200)]), 100, 'odd count: median 40');
  assert.equal(_emailTimelineGapThreshold([at(0), at(40), at(140), at(200), at(500)]), 200, 'even count: median of 60 and 100');
  assert.equal(_emailTimelineGapThreshold([at(100), at(0), at(160)]), 325, 'gaps are absolute: median of 100 and 160');
});

test('favorites float only inside their own date section, in stable order', () => {
  inTimezone('UTC', () => {
    const clock = { now: () => local(2026, 3, 10, 18).getTime() };
    const row = (id, d, extra = {}) => ({ id, date: d.toISOString(), is_read: true, ...extra });
    const rows = [
      row('t1', local(2026, 3, 10, 9)), row('t2', local(2026, 3, 10, 8), { is_flagged: true }),
      row('t3', local(2026, 3, 10, 7)), row('t4', local(2026, 3, 10, 6), { is_flagged: true }),
      row('y1', local(2026, 3, 9, 9)), row('y2', local(2026, 3, 9, 8), { is_flagged: true, is_read: false }),
      row('o1', local(2026, 1, 1)), row('o2', local(2026, 1, 1), { is_read: false }),
    ];
    const snapshot = JSON.stringify(rows);
    const ids = (list) => list.map(r => r.id).join(',');
    assert.equal(ids(_dateGroupEmailsWithPinned(rows, 'recent', clock)), 't2,t4,t1,t3,y2,y1,o1,o2');
    assert.equal(ids(_dateGroupEmailsWithPinned(rows, undefined, clock)), 't2,t4,t1,t3,y2,y1,o1,o2', 'recent is the default');
    assert.equal(ids(_dateGroupEmailsWithPinned(rows, 'favorites', clock)), 't2,t4,t1,t3,y2,y1,o1,o2');
    assert.equal(ids(_dateGroupEmailsWithPinned(rows, 'unread', clock)), 't1,t2,t3,t4,y2,y1,o2,o1');
    assert.equal(JSON.stringify(rows), snapshot, 'the input list is not reordered');
    // Sections are runs of equal labels; a later run of the same label stays separate.
    const split = [row('a', local(2026, 3, 10, 9)), row('b', local(2026, 3, 9, 9)), row('c', local(2026, 3, 10, 8), { is_flagged: true })];
    assert.equal(ids(_dateGroupEmailsWithPinned(split, 'recent', clock)), 'a,b,c');
    assert.deepEqual(_dateGroupEmailsWithPinned([], 'recent', clock), []);
  });
});

test('contact pills match the sender exactly and recipients by substring', () => {
  const pill = { type: 'contact', email: 'Al@Example.com' };
  const clock = countingClock(0);
  assert.equal(_emailMatchesPill({ from_address: 'al@example.com' }, pill, clock), true);
  assert.equal(_emailMatchesPill({ from_address: 'sal@example.com' }, pill, clock), false);
  assert.equal(_emailMatchesPill({ to: 'Al <al@example.com>' }, pill, clock), true);
  assert.equal(_emailMatchesPill({ cc: 'x@example.com, AL@EXAMPLE.COM' }, pill, clock), true);
  // Current behavior, kept by this extraction: recipient fields match by
  // substring. Exact recipient matching overlaps #6910 and is deferred.
  assert.equal(_emailMatchesPill({ to: 'Sal <sal@example.com>' }, pill, clock), true);
  assert.equal(_emailMatchesPill({ cc: 'al@example.com.evil' }, pill, clock), true);
  assert.equal(_emailMatchesPill({ to: 'bob@example.com' }, pill, clock), false);
  assert.equal(_emailMatchesPill({ from_address: 'al@example.com' }, { type: 'contact', email: '' }, clock), false);
  assert.equal(_emailMatchesPill({}, pill, clock), false);
  assert.equal(clock.reads, 0, 'contact matching never reads the clock');
});

test('filter pills always match, empty text matches all, and a missing pill matches none', () => {
  const clock = countingClock(0);
  assert.equal(_emailMatchesPill({ subject: 'x' }, { type: 'filter', value: 'filter:unread' }, clock), true);
  assert.equal(_emailMatchesPill({}, { type: 'text', text: '' }, clock), true);
  assert.equal(_emailMatchesPill({}, { type: 'text' }, clock), true);
  assert.equal(_emailMatchesPill({ subject: 'x' }, null, clock), false);
  assert.equal(_emailMatchesPill({ subject: 'x' }, undefined, clock), false);
  assert.equal(clock.reads, 0);
});

test('text pills search subject, people, preview and the displayed date label', () => {
  inTimezone('UTC', () => {
    const clock = { now: () => local(2026, 6, 1).getTime() };
    const pill = (text) => ({ type: 'text', text });
    const em = {
      subject: 'Quarterly Invoice', from_name: 'Ada Lovelace', from_address: 'ada@example.invalid',
      to: 'team@example.invalid', cc: 'audit@example.invalid', snippet: 'Payment due Friday',
      date: local(2026, 3, 3, 15, 5).toISOString(),
    };
    for (const text of ['invoice', 'LOVELACE', 'ada@', 'team@', 'audit', 'due fri']) {
      assert.equal(_emailMatchesPill(em, pill(text), clock), true, text);
    }
    assert.equal(_emailMatchesPill({ preview: 'Preview text only' }, pill('preview'), clock), true, 'preview fallback');
    const shown = _formatEmailSuggestionDate(em, clock).toLowerCase();
    assert.equal(_matchesQuery(em, shown, clock), true, 'full displayed label');
    const dateOnly = shown.replace(/\s+\d{1,2}:\d{2}\s*(am|pm)?$/i, '');
    assert.equal(_matchesQuery(em, dateOnly, clock), true, 'label without the time');
    assert.equal(_matchesQuery({ date_display: 'Earlier this week' }, 'this week', clock), true, 'raw display date');
    assert.equal(_matchesQuery(em, 'nothing like this', clock), false);
    assert.equal(_matchesQuery({}, 'x', clock), false);
  });
});

test('the shared date label prefers the date, falls back to epoch, and adds the year only for other years', () => {
  inTimezone('UTC', () => {
    const clock = countingClock(local(2026, 6, 1).getTime());
    const sameYear = local(2026, 3, 3, 15, 5);
    const otherYear = local(2025, 12, 31, 9, 0);
    const opts = (withYear) => (withYear
      ? { month: 'short', day: 'numeric', year: 'numeric', hour: 'numeric', minute: '2-digit' }
      : { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' });
    assert.equal(_formatEmailSuggestionDate({ date: sameYear.toISOString() }, clock), sameYear.toLocaleDateString(undefined, opts(false)));
    assert.equal(_formatEmailSuggestionDate({ date: otherYear.toISOString() }, clock), otherYear.toLocaleDateString(undefined, opts(true)));
    const epoch = Math.floor(sameYear.getTime() / 1000);
    assert.equal(_formatEmailSuggestionDate({ date: 'garbage', date_epoch: epoch }, clock), sameYear.toLocaleDateString(undefined, opts(false)));
    assert.equal(_formatEmailSuggestionDate({ date_epoch: String(epoch) }, clock), sameYear.toLocaleDateString(undefined, opts(false)));
    assert.equal(clock.reads, 4);
    for (const em of [null, undefined, {}, { date: 'garbage' }, { date_epoch: 'x' }]) {
      assert.equal(_formatEmailSuggestionDate(em, clock), '', JSON.stringify(em));
    }
    assert.equal(clock.reads, 4, 'no date, no clock read');
  });
});

test('the Email Library binds the extracted rules without redefining them', () => {
  const entry = read('../static/js/emailLibrary/index.js');
  const ast = parse(entry, { ecmaVersion: 'latest', sourceType: 'module' });
  const imported = new Map();
  for (const node of ast.body.filter(n => n.type === 'ImportDeclaration')) {
    for (const spec of node.specifiers) imported.set(spec.local.name, [node.source.value, spec.imported?.name]);
  }
  const moved = {
    './domain/messageList/dateSections.js': ['_dateGroupEmailsWithPinned', '_emailDateBucketLabel', '_emailTimelineGapThreshold'],
    './domain/messageList/rowMatching.js': ['_emailMatchesPill'],
    './domain/search/suggestions.js': ['_rankSuggestions'],
  };
  const declared = new Set(ast.body.flatMap(n => {
    const decl = n.type === 'ExportNamedDeclaration' ? n.declaration : n;
    return decl?.type === 'FunctionDeclaration' ? [decl.id.name] : [];
  }));
  for (const [specifier, names] of Object.entries(moved)) {
    for (const name of names) {
      assert.deepEqual(imported.get(name), [specifier, name], name);
      assert.equal(declared.has(name), false, `${name} must not be redefined`);
    }
  }

  // Every call passes the entry module's clock in the position the rule reads it.
  const clockArg = { _emailDateBucketLabel: 1, _dateGroupEmailsWithPinned: 2, _emailMatchesPill: 2, _rankSuggestions: 4, _formatEmailSuggestionDate: 1 };
  const calls = {};
  const identifiers = new Set();
  const visit = (node) => {
    if (!node || typeof node.type !== 'string') return;
    if (node.type === 'Identifier') identifiers.add(node.name);
    if (node.type === 'CallExpression' && node.callee.type === 'Identifier' && node.callee.name in clockArg) {
      const name = node.callee.name;
      calls[name] = (calls[name] || 0) + 1;
      const arg = node.arguments[clockArg[name]];
      const expected = name === '_formatEmailSuggestionDate' ? 'clock' : '_emailClock';
      assert.equal(arg?.type === 'Identifier' && arg.name, expected, `${name} call passes ${expected}`);
    }
    for (const value of Object.values(node)) {
      if (Array.isArray(value)) value.forEach(visit);
      else if (value && typeof value.type === 'string') visit(value);
    }
  };
  visit(ast);
  assert.equal(identifiers.has('_formatEmailSuggestionDate'), false);
  assert.match(entry, /const _emailClock = \{ now: \(\) => Date\.now\(\) \};/);

  // The ranker forwards the same injected clock to the shared date formatter.
  const suggestions = parse(read('../static/js/emailLibrary/domain/search/suggestions.js'),
    { ecmaVersion: 'latest', sourceType: 'module' });
  const matching = suggestions.body.find(n => n.type === 'ImportDeclaration' && n.source.value === '../messageList/rowMatching.js');
  assert.ok(matching?.specifiers.some(s => s.imported?.name === '_formatEmailSuggestionDate' && s.local.name === s.imported.name));
  const ranker = suggestions.body.find(n => n.type === 'ExportNamedDeclaration' && n.declaration?.id.name === '_rankSuggestions');
  assert.equal(ranker.declaration.params[clockArg._rankSuggestions].name, 'clock');
  visit(suggestions);
  assert.equal(identifiers.has('_matchesQuery'), false, '_matchesQuery is reached only through _emailMatchesPill');
  assert.deepEqual(calls, { _rankSuggestions: 1, _formatEmailSuggestionDate: 1, _emailMatchesPill: 1, _dateGroupEmailsWithPinned: 1, _emailDateBucketLabel: 1 });

  const exportsOf = (rel) => parse(read(rel), { ecmaVersion: 'latest', sourceType: 'module' }).body
    .filter(n => n.type === 'ExportNamedDeclaration').map(n => n.declaration.id.name).sort();
  assert.deepEqual(exportsOf('../static/js/emailLibrary/domain/messageList/dateSections.js'),
    ['_dateGroupEmailsWithPinned', '_emailDateBucketLabel', '_emailTimelineGapThreshold']);
  assert.deepEqual(exportsOf('../static/js/emailLibrary/domain/messageList/rowMatching.js'),
    ['_emailMatchesPill', '_formatEmailSuggestionDate', '_matchesQuery']);
});
