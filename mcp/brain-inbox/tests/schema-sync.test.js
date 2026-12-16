// lib/schema/ must be an exact copy of brain-tools/schema (run `npm run sync-schema` after a change there).
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';

for (const name of ['card.json', 'patterns.json']) {
  test(`lib/schema/${name} matches brain-tools/schema/${name}`, () => {
    const shared = readFileSync(new URL(`../../../schema/${name}`, import.meta.url), 'utf8');
    const copy = readFileSync(new URL(`../lib/schema/${name}`, import.meta.url), 'utf8');
    assert.equal(copy, shared, `lib/schema/${name} is out of date: run npm run sync-schema`);
  });
}
