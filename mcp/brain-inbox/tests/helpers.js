// Test helpers: fixtures, env, fake Vercel req/res, and a fake GitHub behind global fetch. No network.
import { generateKeyPairSync } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { seal } from '../lib/tokens.js';

const PLACEHOLDERS = {
  '@@AWS@@': 'AKIA' + 'IOSFODNN7EXAMPLE',
  '@@GHP@@': 'ghp_' + 'Tq7'.repeat(12),
  '@@PWD@@': 'pass' + 'word=' + 'hunter2' + 'hunter2',
};

export function expand(v) {
  if (typeof v === 'string') {
    const rep = /^@@REPEAT:(.+):(\d+)@@$/.exec(v);
    if (rep) return rep[1].repeat(Number(rep[2]));
    return v.replace(/@@[A-Z]+@@/g, (m) => PLACEHOLDERS[m] ?? m);
  }
  if (Array.isArray(v)) return v.map(expand);
  if (v && typeof v === 'object') return Object.fromEntries(Object.entries(v).map(([k, x]) => [k, expand(x)]));
  return v;
}

/** Cases with fields merged over the base and placeholders expanded, ready for JS or Python. */
export function loadCases() {
  const fx = JSON.parse(readFileSync(new URL('./fixtures/cards.json', import.meta.url), 'utf8'));
  return fx.cases.map((c) => {
    const fields = { ...fx.base };
    for (const [k, v] of Object.entries(expand(c.fields))) {
      if (v === '@@DELETE@@') delete fields[k];
      else fields[k] = v;
    }
    const ctx = c.ctx || {};
    return {
      name: c.name,
      path: ctx.path || fx.path,
      fields,
      ctx: {
        lanes: 'lanes' in ctx ? ctx.lanes : fx.lanes,
        project: 'project' in ctx ? ctx.project : 'onelocal',
        restricted: Boolean(ctx.restricted),
        external_ids: ctx.external_ids || [],
      },
      expect: expand(c.expect),
    };
  });
}

export const TEST_SECRET = 'test-secret-'.padEnd(48, 'x');
export const BASE = 'https://brain-inbox.example.com';
let keyPair;
export function testKeys() {
  keyPair ||= generateKeyPairSync('rsa', { modulusLength: 2048, publicKeyEncoding: { type: 'spki', format: 'pem' }, privateKeyEncoding: { type: 'pkcs8', format: 'pem' } });
  return keyPair;
}

const LANES = { product: 'founder', development: 'lead-dev', design: 'lead-dev', marketing: 'founder' };
export function setEnv() {
  Object.assign(process.env, {
    PUBLIC_BASE_URL: BASE + '/',
    TOKEN_SECRET: TEST_SECRET,
    GH_OAUTH_CLIENT_ID: 'Iv1.testclient',
    GH_OAUTH_CLIENT_SECRET: 'test-client-secret',
    GH_APP_ID: '12345',
    GH_APP_PRIVATE_KEY: testKeys().privateKey.replace(/\n/g, '\\n'), // as pasted into Vercel on one line
    GH_APP_INSTALLATIONS: JSON.stringify({ proviyaaretailtech: 111, veerajproviyaaglobal: 222 }),
    BRAIN_REPOS: JSON.stringify({
      onelocal: 'proviyaaretailtech/onelocal-brain', contechos: 'veerajproviyaaglobal/contechos-brain',
      org: 'veerajproviyaaglobal/org-brain', restricted: 'veerajproviyaaglobal/restricted-brain',
    }),
    LANE_DECIDERS: JSON.stringify({ onelocal: LANES, contechos: LANES, org: LANES, restricted: LANES }),
    ALLOWED_LOGINS: JSON.stringify({ leadlogin: 'lead-dev', internlogin: 'intern', founderlogin: 'founder' }),
    EXTERNAL_LOGINS: JSON.stringify(['designer1']),
  });
  delete process.env.ALLOWED_REDIRECT_HOSTS;
}

export const accessToken = (login, nowMs = Date.now(), ttl = 3600) =>
  seal(TEST_SECRET, 'access', { sub: login, cid: 'c', aud: `${BASE}/mcp` }, ttl, nowMs);

export function fakeReq({ method = 'POST', url = '/mcp', headers = {}, body } = {}) {
  return { method, url, headers, body };
}

export function fakeRes() {
  const res = { statusCode: 0, headers: {}, raw: '' };
  res.setHeader = (k, v) => { res.headers[k.toLowerCase()] = v; };
  res.end = (s) => { res.raw = s || ''; res.body = s ? JSON.parse(s) : null; };
  return res;
}

const jsonRes = (status, body) => new Response(body === null ? null : JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } });

/** A fake GitHub. `state.inboxExists` controls the branch; every call is recorded in `calls`. */
export function mockGitHub(t, { inboxExists = false, login = 'leadlogin', openMd = null } = {}) {
  const calls = [];
  const state = { inboxExists };
  t.mock.method(globalThis, 'fetch', async (url, init = {}) => {
    const u = new URL(url);
    const method = init.method || 'GET';
    const body = init.body ? JSON.parse(init.body) : undefined;
    calls.push({ method, host: u.host, path: u.pathname, body, headers: init.headers || {} });
    const p = u.pathname;
    if (u.host === 'github.com' && p === '/login/oauth/access_token') return jsonRes(200, { access_token: 'test-user-token', token_type: 'bearer' });
    if (p === '/user') return jsonRes(200, { login });
    if (p.startsWith('/applications/')) return jsonRes(204, null);
    if (/^\/app\/installations\/\d+\/access_tokens$/.test(p)) return jsonRes(201, { token: 'test-installation-token' });
    if (p.endsWith('/git/ref/heads/inbox')) return state.inboxExists ? jsonRes(200, { object: { sha: 'inb' } }) : jsonRes(404, { message: 'Not Found' });
    if (p.endsWith('/git/ref/heads/main')) return jsonRes(200, { object: { sha: 'mainsha' } });
    if (p.endsWith('/git/refs') && method === 'POST') { state.inboxExists = true; return jsonRes(201, { ref: body.ref }); }
    if (/\/contents\/(?:[\w.-]+\/)*inbox\//.test(p) && method === 'PUT') return jsonRes(201, { commit: { sha: 'c0ffee' }, content: { html_url: 'https://github.com/x' } });
    if (/\/contents\/(?:[\w.-]+\/)*decisions\/open\.md$/.test(p)) {
      return openMd === null ? jsonRes(404, { message: 'Not Found' }) : jsonRes(200, { content: Buffer.from(openMd).toString('base64') });
    }
    return jsonRes(500, { message: `unexpected ${method} ${p}` });
  });
  return { calls, state };
}
