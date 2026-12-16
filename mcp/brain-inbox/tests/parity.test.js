// Parity: the same fixtures through cards.py (Python) and cards.js must give the same errors, notes,
// fields, route and dedupe key. Cards written by the JS server must also read back clean in cards.py.
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { test } from 'node:test';
import { fileURLToPath } from 'node:url';
import { dedupeKey, route, validate } from '../lib/cards.js';
import { renderCard } from '../lib/render.js';
import { loadCases } from './helpers.js';

const py = spawnSync('python3', ['--version']);
const skip = py.status === 0 ? false : 'python3 not found: parity with cards.py not checked';

const runJs = (c) => {
  const r = validate(c.path, c.fields, { lanes: c.ctx.lanes, project: c.ctx.project, restrictedRepo: c.ctx.restricted, externalIds: c.ctx.external_ids });
  return { errors: r.errors, notes: r.notes, fields: r.fields, route: route(r.fields), dedupe_key: dedupeKey(r.fields), ok: r.ok };
};

test('cards.js matches cards.py on every fixture, and JS-written cards parse clean in Python', { skip }, () => {
  const cases = loadCases();
  const js = Object.fromEntries(cases.map((c) => [c.name, runJs(c)]));
  const BODY = ['decision', 'why', 'rejected'];
  const oneLine = (c) => Object.entries(c.fields).every(([k, v]) => BODY.includes(k) || typeof v !== 'string' || !/[\r\n]/.test(v));
  const rendered = cases.filter((c) => js[c.name].ok && oneLine(c)).map((c) => ({ name: c.name, path: c.path, ctx: c.ctx, text: renderCard(js[c.name].fields) }));
  const input = JSON.stringify({ cases: cases.map(({ name, path, fields, ctx }) => ({ name, path, fields, ctx })), rendered });
  const r = spawnSync('python3', ['-I', fileURLToPath(new URL('./parity.py', import.meta.url))], { input, encoding: 'utf8' });
  assert.equal(r.status, 0, r.stderr);
  const out = JSON.parse(r.stdout);
  let compared = 0;
  for (const c of cases) {
    const { ok, ...mine } = js[c.name];
    assert.deepEqual(mine, out.cases[c.name], `fixture ${c.name} differs between JS and Python`);
    compared++;
  }
  for (const rc of rendered) {
    const back = out.rendered[rc.name];
    assert.deepEqual(back.parse_errors, [], `${rc.name}: Python could not parse the card file`);
    assert.deepEqual(back.errors, [], `${rc.name}: Python rejected the JS-written card: ${back.errors.join(' | ')}`);
    const want = { ...js[rc.name].fields };
    if (want.session === '') delete want.session;
    assert.deepEqual(back.fields, want, `${rc.name}: fields changed on the round trip`);
  }
  assert.ok(compared === cases.length && rendered.length >= 10, `compared ${compared} fixtures, ${rendered.length} round trips`);
});
