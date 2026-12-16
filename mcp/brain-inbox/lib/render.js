// Write a card file in the shape of schema/card-template.md: frontmatter + ## Decision / ## Why / ## Rejected.
// Strings are single-quoted YAML (valid YAML, and read back exactly by brain-tools/lib/yamlmini.py).
const ORDER = ['id', 'kind', 'title', 'decider', 'proposed_by', 'lane', 'sublane', 'access', 'project', 'scope',
  'supersedes', 'affects', 'tool', 'session', 'decided_at', 'brand_wide'];
const PLAIN = new Set(['id', 'kind', 'decider', 'lane', 'sublane', 'access', 'scope', 'tool']);

function q(s) {
  if (/[\r\n]/.test(String(s))) throw new Error('a frontmatter value must be one line');
  return `'${String(s).replace(/'/g, "''")}'`;
}

function scalar(key, v) {
  if (v === true || v === false) return String(v);
  if (Array.isArray(v)) return '[' + v.map(q).join(', ') + ']';
  if (PLAIN.has(key) && /^[a-z][a-z-]*$/.test(String(v))) return String(v);
  return q(v);
}

export function renderCard(fields) {
  const lines = ['---'];
  for (const key of ORDER) {
    const v = fields[key];
    if (v === undefined || v === null) continue;
    if (key === 'session' && v === '') continue;
    lines.push(`${key}: ${scalar(key, v)}`);
  }
  lines.push('---', '## Decision', fields.decision, '', '## Why', fields.why, '');
  if (fields.rejected) lines.push('## Rejected', fields.rejected, '');
  return lines.join('\n');
}

/** The UTC stamp used in card file names: 2026-12-16T0502Z. */
export function fileStamp(d) {
  return d.toISOString().slice(0, 16).replace(':', '') + 'Z';
}

export function isoSeconds(d) {
  return d.toISOString().slice(0, 19) + 'Z';
}
