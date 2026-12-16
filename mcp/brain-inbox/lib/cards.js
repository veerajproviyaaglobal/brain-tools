// Port of brain-tools/lib/cards.py: validate(), route(), dedupe_key(). Same inputs, same outcome.
// The only difference on purpose: scan errors name the pattern but never echo any of the matched text.
import { readFileSync } from 'node:fs';
import { basename } from 'node:path';
import { pyRegex } from './pyre.js';
import { scanText } from './scan.js';

export const SPEC = JSON.parse(readFileSync(new URL('./schema/card.json', import.meta.url), 'utf8'));
const FILENAME = pyRegex(SPEC.filename);
const DECIDED_AT = pyRegex('^\\d{4}-\\d{2}-\\d{2}T\\d{2}:\\d{2}(:\\d{2})?Z$');
const REF_ID = pyRegex('^[A-Z]{1,5}(-[A-Z0-9]+)+$');
const BRAND = pyRegex(SPEC.brand_terms);

// Python's repr() and str() for the values a card can hold, so messages match cards.py word for word.
export function pyRepr(v) {
  if (v === null || v === undefined) return 'None';
  if (v === true) return 'True';
  if (v === false) return 'False';
  if (Array.isArray(v)) return '[' + v.map(pyRepr).join(', ') + ']';
  if (typeof v === 'number') return String(v);
  if (typeof v === 'object') return '{' + Object.entries(v).map(([k, x]) => `${pyRepr(k)}: ${pyRepr(x)}`).join(', ') + '}';
  const s = String(v);
  const q = s.includes("'") && !s.includes('"') ? '"' : "'";
  let out = '';
  for (const ch of s) {
    const c = ch.codePointAt(0);
    if (ch === '\\') out += '\\\\';
    else if (ch === q) out += '\\' + q;
    else if (ch === '\n') out += '\\n';
    else if (ch === '\r') out += '\\r';
    else if (ch === '\t') out += '\\t';
    else if (c < 0x20 || c === 0x7f) out += '\\x' + c.toString(16).padStart(2, '0');
    else out += ch;
  }
  return q + out + q;
}
export const pyStr = (v) => (typeof v === 'string' ? v : pyRepr(v));
const get = (f, k, dflt = undefined) => (Object.hasOwn(f, k) ? f[k] : dflt);
const isBlank = (v) => v === undefined || v === null || v === '' || (Array.isArray(v) && v.length === 0);
const truthy = (v) => !(isBlank(v) || v === false || v === 0 || (v && typeof v === 'object' && !Array.isArray(v) && Object.keys(v).length === 0));
const cpLen = (s) => [...s].length;

/**
 * Validate card fields like cards.validate(). Returns { fields, errors, notes, ok };
 * `fields` is a copy with kind / proposed_by / decider / brand_wide forced where the plan requires it.
 */
export function validate(path, inFields, { lanes = null, project = null, restrictedRepo = false, externalIds = null } = {}) {
  const f = { ...inFields };
  const errors = [];
  const notes = [];
  const name = basename(path);
  if (!FILENAME.test(name)) errors.push(`file name must look like 2026-12-16T0502Z_<tool>_<ULID>.md (got ${name})`);
  for (const req of SPEC.required) if (isBlank(f[req])) errors.push(`missing field: ${req}`);
  if (!(f.id === undefined || f.id === null || f.id === 'new')) errors.push("id must be 'new': the bot assigns D-<P>-NNN at merge");
  if (SPEC.rejected_scopes.includes(f.scope)) {
    errors.push("scope: asset is a one-off piece of work, not a decision: note it in that job's notes, no card");
  }
  for (const [key, allowed] of Object.entries(SPEC.enums)) {
    const v = f[key];
    if (!(v === undefined || v === null || v === '') && !allowed.includes(v)) errors.push(`${key}: ${pyRepr(v)} is not one of ${pyRepr(allowed)}`);
  }
  for (const [key, limit] of Object.entries(SPEC.max_field_chars)) {
    if (typeof f[key] === 'string' && cpLen(f[key]) > limit) errors.push(`${key} is longer than ${limit} characters`);
  }
  if (!DECIDED_AT.test(pyStr(get(f, 'decided_at', '')))) errors.push('decided_at must be UTC ISO-8601, e.g. 2026-12-16T05:02:00Z');
  const proj = f.project;
  if (project && !(proj === undefined || proj === null || proj === project) && !restrictedRepo && f.scope !== 'company') {
    errors.push(`project ${pyRepr(proj)} does not match this brain (${project})`);
  }
  if (f.access === 'leads' && !restrictedRepo) errors.push('access: leads cards go to restricted-brain/inbox/, never a normal brain');
  const sup = truthy(f.supersedes) ? f.supersedes : [];
  for (const ref of typeof sup === 'string' ? [...sup] : sup) {
    if (!REF_ID.test(pyStr(ref))) errors.push(`supersedes: ${pyRepr(ref)} is not a decision, rule or page ID (D-OL-042, REF-3, CX-BRAND)`);
  }
  const lanesMap = (lanes && lanes.lanes) || {};
  const haveLanes = Object.keys(lanesMap).length > 0;
  if (haveLanes && truthy(f.lane) && !Object.hasOwn(lanesMap, f.lane)) errors.push(`lane ${pyRepr(f.lane)} is not in schema/lanes.yaml`);
  const text = Object.values(f).filter((v) => v !== undefined && v !== null).map(pyStr).join('\n');
  for (const h of scanText(text)) {
    errors.push(`${h.kind} pattern '${h.name}' found: cards never hold secrets, personal data or instructions to agents`);
  }
  // authority: only the lane's decider makes a decision; everyone else proposes (plan 7.5)
  const proposer = pyStr(get(f, 'proposed_by', ''));
  let deciderRole = haveLanes ? ((typeof f.lane === 'string' && Object.hasOwn(lanesMap, f.lane) ? lanesMap[f.lane] : {}).decider ?? null) : null;
  const sub = f.sublane;
  if (truthy(sub) && haveLanes) {
    const subs = (lanes && lanes.sublanes && typeof lanes.sublanes === 'object') ? lanes.sublanes : {};
    const key = Object.hasOwn(subs, sub) ? sub : `${pyStr(f.lane ?? null)}.${pyStr(sub)}`;
    if (Object.hasOwn(subs, key)) {
      deciderRole = (subs[key] && subs[key].decider) || deciderRole;
    } else {
      errors.push(`sublane ${pyRepr(sub)} is not in schema/lanes.yaml`);
    }
  }
  const proposerRole = proposer.split('@')[0];
  const isExternal = proposer.startsWith('external:') || (externalIds || []).includes(proposerRole);
  if (isExternal) {
    if (f.kind !== 'proposal') notes.push('external proposer: kind forced to proposal');
    f.kind = 'proposal';
    if (!proposer.startsWith('external:')) f.proposed_by = 'external:' + proposer;
  } else if (deciderRole && f.decider !== deciderRole) {
    notes.push(`decider should be ${deciderRole} for lane ${pyStr(f.lane ?? null)}: routed there`);
    f.decider = deciderRole;
  }
  if (!isExternal && deciderRole && proposerRole !== deciderRole && f.kind === 'decision') {
    notes.push(`${proposerRole || 'unknown'} is not the ${pyStr(f.lane ?? null)} decider: kind set to proposal`);
    f.kind = 'proposal';
  }
  if (BRAND.test(`${pyStr(get(f, 'title', ''))} ${pyStr(get(f, 'decision', ''))}`)) {
    if (!truthy(f.supersedes)) errors.push('brand-wide card (logo, palette, fonts, tone) must name what it replaces in supersedes:');
    f.brand_wide = true;
  }
  return { fields: f, errors, notes, ok: errors.length === 0 };
}

export function dedupeKey(fields) {
  const words = pyStr(get(fields, 'title', '')).toLowerCase().match(/[a-z0-9]+/g) || [];
  const stop = new Set(['the', 'a', 'an', 'to', 'of', 'for', 'and', 'in', 'on', 'we', 'use', 'is', 'be', 'with']);
  const lane = pyStr(get(fields, 'lane', ''));
  return `${lane}:` + words.filter((w) => !stop.has(w)).sort().join('-').slice(0, 120);
}

/** Which repo the card belongs to: 'restricted', 'org' or 'project'. */
export function route(fields) {
  if (fields.access === 'leads') return 'restricted';
  if (fields.scope === 'company') return 'org';
  return 'project';
}
