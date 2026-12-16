// Build the env values ALLOWED_LOGINS, EXTERNAL_LOGINS and LANE_DECIDERS from the brains' own files,
// so Vercel's settings never drift from git. Prints KEY=VALUE lines to paste into Vercel (no secrets here).
//
//   node scripts/gen-config.mjs --access ../org-brain/schema/access-matrix.yaml \
//     --brain onelocal=../onelocal-brain --brain org=../org-brain --brain restricted=../restricted-brain
//
// access-matrix.yaml: the script reads a `people:` (or `github:` → `people:`) mapping of GitHub login →
// role, written either `login: lead-dev` or `login: { role: lead-dev, ... }`, plus an optional
// `external:` list. Each brain's schema/lanes.yaml gives lanes → decider and its `external:` list.
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { pathToFileURL } from 'node:url';
import { loadYaml } from './yamlmini.mjs';

export function peopleFrom(matrix) {
  const people = matrix?.people ?? matrix?.github?.people ?? {};
  const out = {};
  for (const [login, v] of Object.entries(people)) {
    const role = typeof v === 'string' ? v : v?.role;
    if (role === 'external') continue;
    if (role) out[login] = role;
  }
  return out;
}

const loginOf = (x) => (typeof x === 'string' ? x : x?.login || x?.github || null);

export function externalsFrom(matrix, lanesFiles) {
  const set = new Set();
  const people = matrix?.people ?? matrix?.github?.people ?? {};
  for (const [login, v] of Object.entries(people)) if (v === 'external' || v?.role === 'external') set.add(login);
  for (const x of matrix?.external || []) if (loginOf(x)) set.add(loginOf(x));
  for (const lanes of lanesFiles) for (const x of lanes?.external || []) if (loginOf(x)) set.add(loginOf(x));
  return [...set].sort();
}

export function decidersFrom(lanes) {
  return Object.fromEntries([...Object.entries(lanes?.lanes || {}), ...Object.entries(lanes?.sublanes || {})]
    .map(([lane, v]) => [lane, v?.decider]).filter(([, d]) => d));
}

export function buildEnv(matrix, brains) {
  const laneDeciders = {};
  for (const [key, lanes] of Object.entries(brains)) laneDeciders[key] = decidersFrom(lanes);
  return {
    ALLOWED_LOGINS: peopleFrom(matrix),
    EXTERNAL_LOGINS: externalsFrom(matrix, Object.values(brains)),
    LANE_DECIDERS: laneDeciders,
  };
}

function main(argv) {
  let access = null;
  const brains = {};
  for (let i = 0; i < argv.length; i++) {
    if (argv[i] === '--access') access = argv[++i];
    else if (argv[i] === '--brain') {
      const [key, dir] = argv[++i].split('=');
      brains[key] = loadYaml(readFileSync(join(dir, 'schema', 'lanes.yaml'), 'utf8'));
    } else throw new Error(`unknown argument: ${argv[i]}`);
  }
  if (!access || !Object.keys(brains).length) {
    console.error('usage: gen-config.mjs --access <access-matrix.yaml> --brain <key>=<brain folder> [--brain ...]');
    process.exit(2);
  }
  const env = buildEnv(loadYaml(readFileSync(access, 'utf8')), brains);
  for (const [k, v] of Object.entries(env)) console.log(`${k}=${JSON.stringify(v)}`);
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) main(process.argv.slice(2));
