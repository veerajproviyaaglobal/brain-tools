// scripts/gen-config.mjs: env values from access-matrix.yaml + lanes.yaml; YAML reader matches yamlmini.py.
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import { fileURLToPath } from 'node:url';
import { buildEnv } from '../scripts/gen-config.mjs';
import { loadYaml } from '../scripts/yamlmini.mjs';

const lanesText = readFileSync(new URL('../../../schema/lanes.default.yaml', import.meta.url), 'utf8');

test('buildEnv: logins → roles, externals from both files, lane → decider per brain', () => {
  const matrix = loadYaml([
    'version: 1',
    'people:',
    '  veerajproviyaaglobal: { role: lead-dev, repos: [onelocal-brain] }  # lead',
    '  founder-login: founder',
    '  agency-x: { role: external }',
    'external:',
    '  - freelancer1',
  ].join('\n'));
  const lanes = loadYaml(lanesText.replace('external: []', 'external:\n  - login: designer1\n    name: Outsourced designer'));
  const env = buildEnv(matrix, { onelocal: lanes, org: loadYaml(lanesText) });
  assert.deepEqual(env.ALLOWED_LOGINS, { veerajproviyaaglobal: 'lead-dev', 'founder-login': 'founder' });
  assert.deepEqual(env.EXTERNAL_LOGINS, ['agency-x', 'designer1', 'freelancer1']);
  assert.equal(env.LANE_DECIDERS.onelocal.design, 'lead-dev');
  assert.equal(env.LANE_DECIDERS.org.marketing, 'founder');
});

test('yamlmini.mjs reads lanes.default.yaml exactly like brain-tools/lib/yamlmini.py', (t) => {
  const lib = fileURLToPath(new URL('../../../lib', import.meta.url));
  const py = spawnSync('python3', ['-c', 'import json,sys; sys.path.insert(0, sys.argv[1]); import yamlmini; print(json.dumps(yamlmini.load(sys.stdin.read())))', lib], { input: lanesText, encoding: 'utf8' });
  if (py.status !== 0 && py.error) return t.skip('python3 not found');
  assert.equal(py.status, 0, py.stderr);
  assert.deepEqual(loadYaml(lanesText), JSON.parse(py.stdout));
});
