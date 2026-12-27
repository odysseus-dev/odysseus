import test from 'node:test';
import assert from 'node:assert/strict';
import * as suggestions from '../static/js/emailLibrary/domain/search/suggestions.js';

const { _rankSuggestions } = suggestions;
const noDates = { now: () => assert.fail('unexpected clock read') };

test('only the ranker is exported and blank queries return no candidates', () => {
  assert.deepEqual(Object.keys(suggestions), ['_rankSuggestions']);
  for (const query of [undefined, null, '', ' \t ']) {
    assert.deepEqual(_rankSuggestions(query, [], [{ name: 'Ada' }], [{ date: '2026-05-01' }], noDates), []);
  }
});

test('normalized scores sort first, then category and original order break ties', () => {
  const filters = [
    { value: 'early', label: 'First keyword wins', keywords: ['repayment', 'pay'] },
    { value: 'prefix', label: 'Prefix', keywords: ['payment'] },
    { value: 'exact', label: 'Exact', keywords: ['pay'] },
    { value: 'label', label: 'Pay by card', keywords: ['bill'] },
    { value: 'other', label: 'Other', keywords: ['new'] },
  ];
  const contacts = [
    { name: 'Accounts Payable', email: 'a@example.invalid' },
    { name: 'Pay Team', email: 'z@example.invalid' },
    { name: 'Accounts', email: 'PAY@example.invalid' },
    { name: 'Billing', email: 'prepay@example.invalid' },
  ];
  const emails = [
    { uid: 9, subject: 'Please pay', from_address: 'sender@example.invalid' },
    { uid: 8, from_name: 'PAY team' },
    { uid: 7, subject: 'Payment' },
    { uid: 6, from_address: 'pay@example.invalid', snippet: 'pay' },
    { uid: 5, from_name: 'Team Pay' },
  ];
  const ranked = _rankSuggestions('  pAy\t', filters, contacts, emails, noDates, 20);
  assert.deepEqual(ranked.map(s => s.value ?? s.email ?? s.uid), [
    'exact',
    'prefix', 'z@example.invalid', 'PAY@example.invalid', 8, 7,
    'early', 'label', 'a@example.invalid', 'prepay@example.invalid',
    9, 5,
  ]);
  assert.deepEqual(ranked[0], { kind: 'filter', value: 'exact', label: 'Exact' });
  assert.deepEqual(ranked[2], { kind: 'contact', ...contacts[1] });
  assert.deepEqual(ranked[4], {
    kind: 'email', uid: 8, subject: '(no subject)', from_name: 'PAY team', date_label: '',
  });
  assert.equal(ranked[10].from_name, 'sender@example.invalid');
});

test('the first four matching emails exclude a stronger fifth match before sorting', () => {
  const emails = ['irrelevant', 'a note', 'b note', 'other', 'c note', 'd note', 'note first']
    .map((subject, uid) => ({ subject, uid }));
  assert.deepEqual(_rankSuggestions('note', [], [], emails, noDates).map(s => s.uid), [1, 2, 4, 5]);
});

test('date labels read the clock in traversal order even for rows lost to the final limit', () => {
  const date = new Date(2026, 4, 1, 12);
  const emails = ['a note', 'other', 'note first', 'note later', 'note last', 'note fifth']
    .map((subject, uid) => ({ subject, uid, date: date.toISOString() }));
  const years = [2026, 2027, 2026, 2026];
  let reads = 0;
  const clock = { now: () => new Date(years[reads++], 0, 1).getTime() };
  const [first] = _rankSuggestions('note', [], [], emails, clock, 1);
  assert.equal(first.uid, 2);
  assert.equal(first.date_label, date.toLocaleDateString(undefined, {
    month: 'short', day: 'numeric', year: 'numeric', hour: 'numeric', minute: '2-digit',
  }));
  assert.equal(reads, 4);
});

test('the default and explicit limits use slice semantics across the combined results', () => {
  const contacts = Array.from({ length: 11 }, (_, i) => ({ name: 'Ada ' + i }));
  const names = limit => _rankSuggestions('ada', [], contacts, [], noDates, limit).map(s => s.name);
  assert.deepEqual(names(), contacts.slice(0, 10).map(c => c.name));
  assert.deepEqual(names(0), []);
  assert.deepEqual(names(2), ['Ada 0', 'Ada 1']);
  assert.deepEqual(names(-2), contacts.slice(0, -2).map(c => c.name));
});

test('ranking preserves supplied duplicates and leaves frozen candidates untouched', () => {
  const filter = Object.freeze({ value: 'team', label: 'Team', keywords: Object.freeze(['team']) });
  const contact = Object.freeze({ name: 'Team', email: 'team@example.invalid' });
  const email = Object.freeze({ uid: 1, subject: 'Team' });
  const filters = Object.freeze([filter]);
  const contacts = Object.freeze([contact, contact]);
  const emails = Object.freeze([email, email]);
  const rank = () => _rankSuggestions('team', filters, contacts, emails, noDates);
  const result = rank();
  assert.deepEqual(result.map(s => s.kind), ['filter', 'contact', 'contact', 'email', 'email']);
  assert.deepEqual(rank(), result);
});
