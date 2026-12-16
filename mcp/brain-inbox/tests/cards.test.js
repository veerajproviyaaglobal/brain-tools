// lib/cards.js on the shared fixtures, plus the Python-regex translation it rests on.
import assert from 'node:assert/strict';
import { test } from 'node:test';
import { route, validate } from '../lib/cards.js';
import { pyRegex } from '../lib/pyre.js';
import { loadCases } from './helpers.js';

for (const c of loadCases()) {
  test(`card fixture: ${c.name}`, () => {
    const r = validate(c.path, c.fields, { lanes: c.ctx.lanes, project: c.ctx.project, restrictedRepo: c.ctx.restricted, externalIds: c.ctx.external_ids });
    const e = c.expect;
    assert.equal(r.ok, e.ok, `errors: ${r.errors.join(' | ')}`);
    for (const want of e.errors || []) assert.ok(r.errors.some((x) => x.includes(want)), `missing error "${want}" in ${r.errors.join(' | ')}`);
    if (e.kind) assert.equal(r.fields.kind, e.kind);
    if (e.proposed_by) assert.equal(r.fields.proposed_by, e.proposed_by);
    if (e.decider) assert.equal(r.fields.decider, e.decider);
    if (e.brand_wide !== undefined) assert.equal(Boolean(r.fields.brand_wide), e.brand_wide);
    if (e.route) assert.equal(route(r.fields), e.route);
    if (e.secret) assert.ok(!r.errors.join('\n').includes(e.secret.slice(0, 6)), 'error text must not echo the secret');
    assert.ok(!r.errors.join('\n').includes('…'), 'no masked excerpts either');
  });
}

test('pyRegex: Unicode \\d \\w \\b like Python, $ before a final newline, inline flags', () => {
  assert.ok(pyRegex('^\\d+$').test('१२३'));
  assert.ok(pyRegex('^\\w+$').test('éa_1'));
  assert.ok(!pyRegex('\\bAKIA').test('éAKIA'));
  assert.ok(pyRegex('\\bAKIA').test('-AKIA'));
  assert.ok(pyRegex('^ab$').test('ab\n'));
  assert.ok(!pyRegex('^ab$').test('ab\n\n'));
  assert.ok(pyRegex('(?i)hello').test('HELLO'));
  assert.ok(pyRegex('(?is)a.b').test('a\nb'));
  assert.ok(!pyRegex('^\\s$').test('﻿'), 'Python \\s does not match U+FEFF');
  assert.ok(pyRegex('^\\s$').test('\x1c'), 'Python \\s matches U+001C');
  assert.throws(() => pyRegex('(?x)a'));
});
