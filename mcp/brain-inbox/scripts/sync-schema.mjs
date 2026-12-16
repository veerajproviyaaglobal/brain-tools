// Copy the shared schemas into lib/schema/ (Vercel deploys only this folder, so it needs its own copy).
// tests/schema-sync.test.js fails when the copies drift from brain-tools/schema.
import { copyFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';

const here = (p) => fileURLToPath(new URL(p, import.meta.url));
for (const name of ['card.json', 'patterns.json']) {
  copyFileSync(here(`../../../schema/${name}`), here(`../lib/schema/${name}`));
  console.log(`synced lib/schema/${name}`);
}
