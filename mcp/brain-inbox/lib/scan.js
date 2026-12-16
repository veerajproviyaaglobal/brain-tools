// Port of brainlib.scan_text (patterns.json). Hits carry kind, name and line only:
// unlike the Python excerpt, nothing of the matched text is ever returned.
import { readFileSync } from 'node:fs';
import { pyRegex } from './pyre.js';

const P = JSON.parse(readFileSync(new URL('./schema/patterns.json', import.meta.url), 'utf8'));
const compileGroup = (g) => Object.entries(g).map(([name, expr]) => [name, pyRegex(expr, 'g')]);
const GROUPS = { pii: compileGroup(P.pii), secret: compileGroup(P.secret), injection: compileGroup(P.injection) };
const PII_ALLOW = P.pii_allow.map((e) => pyRegex(e));
const DATE_NEAR = pyRegex('\\d{4}-\\d{2}-\\d{2}');
const PLACEHOLDER = pyRegex('(?i)(<|\\$\\{|example|placeholder|xxxx|\\*\\*\\*|redacted|your[_-])');

// Python slices by code point; step over surrogate pairs so the window matches text[start-3:end+3].
function cpStep(text, idx, n, dir) {
  let i = idx;
  for (let k = 0; k < n; k++) {
    if (dir < 0) {
      if (i <= 0) break;
      i -= 1;
      if (i > 0 && /[\uDC00-\uDFFF]/.test(text[i]) && /[\uD800-\uDBFF]/.test(text[i - 1])) i -= 1;
    } else {
      if (i >= text.length) break;
      i += /[\uD800-\uDBFF]/.test(text[i]) && /[\uDC00-\uDFFF]/.test(text[i + 1] || '') ? 2 : 1;
    }
  }
  return i;
}

export function scanText(text, kinds = ['pii', 'secret', 'injection']) {
  const hits = [];
  for (const kind of kinds) {
    for (const [name, rx] of GROUPS[kind]) {
      rx.lastIndex = 0;
      for (const m of text.matchAll(rx)) {
        const frag = m[0];
        const start = m.index;
        const end = start + frag.length;
        if (kind === 'pii' && PII_ALLOW.some((a) => a.test(frag))) continue;
        if (kind === 'pii' && name === 'aadhaar_like' && DATE_NEAR.test(text.slice(cpStep(text, start, 3, -1), cpStep(text, end, 3, 1)))) continue;
        if (kind === 'secret' && name === 'password_assignment' && PLACEHOLDER.test(frag)) continue;
        const line = text.slice(0, start).split('\n').length;
        hits.push({ kind, name, line });
      }
    }
  }
  return hits;
}
