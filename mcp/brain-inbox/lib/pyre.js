// Translate the Python `re` syntax used in schema/patterns.json and card.json into JS RegExp.
// Python str patterns are Unicode-aware: \d, \w, \s and \b follow Unicode, where plain JS is ASCII.
// We spell those out so a JS scan finds exactly what brainlib.scan_text finds.
const W = '\\p{L}\\p{N}_';
const S = '\\t\\n\\x0b\\x0c\\r\\x1c-\\x1f \\x85\\xa0\\u1680\\u2000-\\u200a\\u2028\\u2029\\u202f\\u205f\\u3000';
const IN_CLASS = { d: '\\p{Nd}', w: W, s: S };
const OUTSIDE = {
  d: '\\p{Nd}',
  D: '\\P{Nd}',
  w: `[${W}]`,
  W: `[^${W}]`,
  s: `[${S}]`,
  S: `[^${S}]`,
  b: `(?:(?<=[${W}])(?![${W}])|(?<![${W}])(?=[${W}]))`,
  B: `(?:(?<=[${W}])(?=[${W}])|(?<![${W}])(?![${W}]))`,
};

export function pyRegex(expr, extraFlags = '') {
  let src = expr;
  let flags = 'u' + extraFlags;
  const m = /^\(\?([a-z]+)\)/.exec(src);
  if (m) {
    for (const f of m[1]) {
      if (f === 'i' || f === 's') flags += f;
      else throw new Error(`unsupported inline flag (?${f}) in ${expr}`);
    }
    src = src.slice(m[0].length);
  }
  let out = '';
  let inClass = false;
  for (let i = 0; i < src.length; i++) {
    const ch = src[i];
    if (ch === '\\') {
      const nx = src[i + 1];
      i++;
      const table = inClass ? IN_CLASS : OUTSIDE;
      if (table[nx]) out += table[nx];
      else if (/[DWSbB]/.test(nx)) throw new Error(`\\${nx} inside a character class is not supported: ${expr}`);
      else out += '\\' + nx;
      continue;
    }
    if (ch === '$' && !inClass) {
      out += '(?=\\n?$)'; // Python's $ also matches just before a final newline
      continue;
    }
    if (ch === '[' && !inClass) inClass = true;
    else if (ch === ']' && inClass) inClass = false;
    out += ch;
  }
  return new RegExp(out, [...new Set(flags)].join(''));
}
