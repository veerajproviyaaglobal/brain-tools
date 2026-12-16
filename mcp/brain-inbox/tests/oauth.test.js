// OAuth for chat clients: metadata, registration, GitHub round trip, token exchange, failures.
import assert from 'node:assert/strict';
import { test } from 'node:test';
import handler from '../api/oauth.js';
import { config } from '../lib/config.js';
import { authenticate, authorize, callback, register, token } from '../lib/oauth.js';
import { s256 } from '../lib/tokens.js';
import { BASE, fakeReq, fakeRes, mockGitHub, setEnv } from './helpers.js';

setEnv();
const cfg = config();
const REDIRECT = 'https://claude.ai/api/mcp/auth_callback';
const VERIFIER = 'client-verifier-'.padEnd(50, 'v');

async function signIn(t, { login = 'leadlogin', nowMs = Date.now() } = {}) {
  const reg = register({ method: 'POST', body: { redirect_uris: [REDIRECT], client_name: 'Claude' } }, cfg, nowMs);
  assert.equal(reg.status, 201);
  const clientId = reg.body.client_id;
  const auth = authorize({ query: { response_type: 'code', client_id: clientId, redirect_uri: REDIRECT, code_challenge: s256(VERIFIER),
    code_challenge_method: 'S256', state: 'client-state', resource: `${BASE}/mcp` } }, cfg, nowMs);
  assert.equal(auth.status, 302);
  const gh = new URL(auth.headers.Location);
  assert.equal(gh.origin + gh.pathname, 'https://github.com/login/oauth/authorize');
  assert.equal(gh.searchParams.get('redirect_uri'), `${BASE}/callback`);
  assert.equal(gh.searchParams.get('code_challenge_method'), 'S256');
  const mock = mockGitHub(t, { login });
  const cb = await callback({ query: { code: 'gh-code', state: gh.searchParams.get('state') } }, cfg, nowMs);
  assert.equal(cb.status, 302);
  return { clientId, back: new URL(cb.headers.Location), mock };
}

test('metadata endpoints through the Vercel handler', async () => {
  for (const [url, key] of [['/.well-known/oauth-protected-resource', 'resource'], ['/api/oauth?route=authorization-server', 'issuer'],
    ['/.well-known/oauth-protected-resource/mcp', 'resource']]) {
    const res = fakeRes();
    await handler(fakeReq({ method: 'GET', url }), res);
    assert.equal(res.statusCode, 200, url);
    assert.ok(res.body[key], url);
  }
  const res = fakeRes();
  await handler(fakeReq({ method: 'GET', url: '/.well-known/oauth-authorization-server' }), res);
  assert.deepEqual(res.body.code_challenge_methods_supported, ['S256']);
  assert.equal(res.body.registration_endpoint, `${BASE}/register`);
});

test('register refuses redirect hosts that are not chat apps', () => {
  for (const uri of ['https://evil.example.net/cb', 'http://claude.ai/cb', 'javascript:alert(1)', 'https://claude.ai.evil.net/cb']) {
    assert.equal(register({ method: 'POST', body: { redirect_uris: [uri] } }, cfg).status, 400, uri);
  }
  assert.equal(register({ method: 'POST', body: { redirect_uris: ['https://chatgpt.com/connector_platform_oauth_redirect'] } }, cfg).status, 201);
  assert.equal(register({ method: 'POST', body: { redirect_uris: ['http://localhost:6274/oauth/callback'] } }, cfg).status, 201);
});

test('happy path: register → authorize → GitHub → callback → token → authenticated as the login', async (t) => {
  const { clientId, back, mock } = await signIn(t);
  assert.equal(back.origin + back.pathname, REDIRECT);
  assert.equal(back.searchParams.get('state'), 'client-state');
  const exchange = mock.calls.find((c) => c.path === '/login/oauth/access_token');
  assert.ok(exchange.body.code_verifier, 'our own PKCE verifier goes to GitHub');
  assert.ok(mock.calls.some((c) => c.method === 'DELETE' && c.path.startsWith('/applications/')), 'GitHub token dropped after reading the login');
  const tok = token({ method: 'POST', body: { grant_type: 'authorization_code', code: back.searchParams.get('code'), client_id: clientId,
    redirect_uri: REDIRECT, code_verifier: VERIFIER } }, cfg);
  assert.equal(tok.status, 200, JSON.stringify(tok.body));
  assert.equal(tok.body.token_type, 'Bearer');
  assert.equal(tok.headers['Cache-Control'], 'no-store');
  const who = authenticate({ authorization: `Bearer ${tok.body.access_token}` }, cfg);
  assert.deepEqual(who.identity, { login: 'leadlogin', role: 'lead-dev', external: false });
  const ref = token({ method: 'POST', body: { grant_type: 'refresh_token', refresh_token: tok.body.refresh_token, client_id: clientId } }, cfg);
  assert.equal(ref.status, 200);
  assert.equal(authenticate({ authorization: `Bearer ${tok.body.refresh_token}` }, cfg).identity, null, 'a refresh token is not an access token');
});

test('the token endpoint also takes form-encoded bodies through the Vercel handler', async (t) => {
  const { clientId, back } = await signIn(t);
  const res = fakeRes();
  const form = new URLSearchParams({ grant_type: 'authorization_code', code: back.searchParams.get('code'), client_id: clientId, redirect_uri: REDIRECT, code_verifier: VERIFIER });
  await handler(fakeReq({ url: '/token', headers: { 'content-type': 'application/x-www-form-urlencoded' }, body: form.toString() }), res);
  assert.equal(res.statusCode, 200, res.raw);
  assert.ok(res.body.access_token);
});

test('bad state: forged or tampered GitHub state is refused without calling GitHub', async (t) => {
  const mock = mockGitHub(t);
  const r = await callback({ query: { code: 'x', state: 'not-a-real-state-'.padEnd(60, 'z') } }, cfg);
  assert.equal(r.status, 400);
  assert.equal(mock.calls.length, 0);
});

test('expired code, wrong PKCE verifier, wrong client are all invalid_grant', async (t) => {
  const t0 = Date.now();
  const { clientId, back } = await signIn(t, { nowMs: t0 });
  const code = back.searchParams.get('code');
  const base = { grant_type: 'authorization_code', code, client_id: clientId, redirect_uri: REDIRECT, code_verifier: VERIFIER };
  assert.equal(token({ method: 'POST', body: base }, cfg, t0 + 121_000).body.error, 'invalid_grant', 'expired code');
  assert.equal(token({ method: 'POST', body: { ...base, code_verifier: 'wrong'.padEnd(50, 'w') } }, cfg, t0).body.error, 'invalid_grant');
  assert.equal(token({ method: 'POST', body: { ...base, client_id: 'someone-else' } }, cfg, t0).body.error, 'invalid_grant');
  assert.equal(token({ method: 'POST', body: { ...base, redirect_uri: 'https://claude.ai/other' } }, cfg, t0).body.error, 'invalid_grant');
});

test('a GitHub account not on either list is sent back with access_denied and no code', async (t) => {
  const { back } = await signIn(t, { login: 'stranger' });
  assert.equal(back.searchParams.get('error'), 'access_denied');
  assert.equal(back.searchParams.get('code'), null);
});

test('authorize without PKCE S256 is refused back to the client', () => {
  const reg = register({ method: 'POST', body: { redirect_uris: [REDIRECT] } }, cfg);
  const r = authorize({ query: { response_type: 'code', client_id: reg.body.client_id, redirect_uri: REDIRECT, state: 's' } }, cfg);
  assert.equal(new URL(r.headers.Location).searchParams.get('error'), 'invalid_request');
  const bad = authorize({ query: { response_type: 'code', client_id: reg.body.client_id, redirect_uri: 'https://claude.ai/elsewhere', code_challenge: 'x', code_challenge_method: 'S256' } }, cfg);
  assert.equal(bad.status, 400, 'an unregistered redirect_uri gets an error page, never a redirect');
});
