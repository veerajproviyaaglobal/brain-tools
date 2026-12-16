// OAuth 2.1 for chat clients (MCP authorization spec): protected-resource and authorization-server
// metadata, dynamic client registration, /authorize → GitHub sign-in → /callback → /token.
// Each handler takes { method, query, body, headers } and returns { status, headers, body }.
import { identify } from './config.js';
import { open, randomVerifier, s256, seal } from './tokens.js';

export const SCOPE = 'brain.propose';
const ACCESS_TTL = 3600;
const REFRESH_TTL = 30 * 24 * 3600;
const CODE_TTL = 120;
const STATE_TTL = 600;
const NO_STORE = { 'Cache-Control': 'no-store' };

const json = (status, body, headers = {}) => ({ status, headers: { ...NO_STORE, ...headers }, body });
const oauthError = (status, error, description) => json(status, { error, error_description: description });
const redirect = (url) => ({ status: 302, headers: { Location: url, ...NO_STORE }, body: null });

function withParams(base, params) {
  const u = new URL(base);
  for (const [k, v] of Object.entries(params)) if (v !== undefined && v !== null && v !== '') u.searchParams.set(k, v);
  return u.toString();
}

export const resourceUrl = (cfg) => `${cfg.baseUrl()}/mcp`;
export const metadataUrl = (cfg) => `${cfg.baseUrl()}/.well-known/oauth-protected-resource`;
const sameResource = (a, b) => String(a).replace(/\/+$/, '') === String(b).replace(/\/+$/, '');

export function protectedResourceMetadata(cfg) {
  return json(200, {
    resource: resourceUrl(cfg),
    authorization_servers: [cfg.baseUrl()],
    bearer_methods_supported: ['header'],
    scopes_supported: [SCOPE],
    resource_name: 'Proviyaa brain inbox',
  }, { 'Cache-Control': 'public, max-age=300' });
}

export function authorizationServerMetadata(cfg) {
  const base = cfg.baseUrl();
  return json(200, {
    issuer: base,
    authorization_endpoint: `${base}/authorize`,
    token_endpoint: `${base}/token`,
    registration_endpoint: `${base}/register`,
    response_types_supported: ['code'],
    grant_types_supported: ['authorization_code', 'refresh_token'],
    code_challenge_methods_supported: ['S256'],
    token_endpoint_auth_methods_supported: ['none'],
    scopes_supported: [SCOPE],
  }, { 'Cache-Control': 'public, max-age=300' });
}

function redirectAllowed(uri, hosts) {
  let u;
  try {
    u = new URL(uri);
  } catch {
    return false;
  }
  const loopback = u.hostname === 'localhost' || u.hostname === '127.0.0.1';
  if (u.protocol !== 'https:' && !(u.protocol === 'http:' && loopback)) return false;
  if (u.hash) return false;
  return hosts.some((h) => u.hostname === h || u.hostname.endsWith('.' + h));
}

/** RFC 7591 dynamic registration. The client_id itself carries the registration (sealed). */
export function register(req, cfg, nowMs = Date.now()) {
  if (req.method !== 'POST') return oauthError(405, 'invalid_request', 'use POST');
  const b = req.body || {};
  const uris = b.redirect_uris;
  if (!Array.isArray(uris) || uris.length === 0 || uris.length > 10 || !uris.every((x) => typeof x === 'string')) {
    return oauthError(400, 'invalid_redirect_uri', 'redirect_uris must be a list of URLs');
  }
  const hosts = cfg.redirectHosts();
  const bad = uris.find((x) => !redirectAllowed(x, hosts));
  if (bad) return oauthError(400, 'invalid_redirect_uri', `redirect URI host is not allowed: ${bad}`);
  const name = typeof b.client_name === 'string' ? b.client_name.slice(0, 100) : 'mcp-client';
  const clientId = seal(cfg.tokenSecret(), 'client', { ru: uris, n: name }, 0, nowMs);
  return json(201, {
    client_id: clientId,
    client_id_issued_at: Math.floor(nowMs / 1000),
    client_name: name,
    redirect_uris: uris,
    grant_types: ['authorization_code', 'refresh_token'],
    response_types: ['code'],
    token_endpoint_auth_method: 'none',
    scope: SCOPE,
  });
}

/** Check the chat client's request, then send the person to GitHub to sign in. */
export function authorize(req, cfg, nowMs = Date.now()) {
  const q = req.query;
  const secret = cfg.tokenSecret();
  const client = open(secret, 'client', q.client_id, nowMs);
  if (!client) return oauthError(400, 'invalid_client', 'unknown client_id: register the connector again');
  const ru = q.redirect_uri || (client.ru.length === 1 ? client.ru[0] : null);
  if (!ru || !client.ru.includes(ru)) return oauthError(400, 'invalid_request', 'redirect_uri does not match the registration');
  const fail = (error, description) => redirect(withParams(ru, { error, error_description: description, state: q.state }));
  if (q.response_type !== 'code') return fail('unsupported_response_type', 'only response_type=code');
  if (!q.code_challenge || q.code_challenge_method !== 'S256') return fail('invalid_request', 'PKCE with S256 is required');
  if (q.resource && !sameResource(q.resource, resourceUrl(cfg))) return fail('invalid_target', 'unknown resource');
  const gv = randomVerifier(); // our own PKCE with GitHub; the verifier travels only inside the sealed state
  const state = seal(secret, 'ghstate', { cid: q.client_id, ru, cc: q.code_challenge, cs: q.state || '', gv }, STATE_TTL, nowMs);
  const gh = cfg.ghOAuth();
  return redirect(withParams('https://github.com/login/oauth/authorize', {
    client_id: gh.clientId,
    redirect_uri: `${cfg.baseUrl()}/callback`,
    state,
    code_challenge: s256(gv),
    code_challenge_method: 'S256',
    allow_signup: 'false',
  }));
}

/** GitHub sends the person back here: learn their login, then hand the chat client a short code. */
export async function callback(req, cfg, nowMs = Date.now()) {
  const q = req.query;
  const secret = cfg.tokenSecret();
  const st = open(secret, 'ghstate', q.state, nowMs);
  if (!st) return oauthError(400, 'invalid_request', 'sign-in link expired or invalid: start again from your chat app');
  const back = (params) => redirect(withParams(st.ru, { ...params, state: st.cs }));
  if (q.error || !q.code) return back({ error: 'access_denied', error_description: 'GitHub sign-in was cancelled' });
  const gh = cfg.ghOAuth();
  const tr = await fetch('https://github.com/login/oauth/access_token', {
    method: 'POST',
    headers: { Accept: 'application/json', 'Content-Type': 'application/json', 'User-Agent': 'proviyaa-brain-inbox' },
    body: JSON.stringify({ client_id: gh.clientId, client_secret: gh.clientSecret, code: q.code,
      redirect_uri: `${cfg.baseUrl()}/callback`, code_verifier: st.gv }),
  });
  const tok = await tr.json().catch(() => ({}));
  if (!tr.ok || !tok.access_token) return back({ error: 'access_denied', error_description: 'GitHub sign-in failed' });
  const ur = await fetch('https://api.github.com/user', {
    headers: { Accept: 'application/vnd.github+json', Authorization: `Bearer ${tok.access_token}`, 'User-Agent': 'proviyaa-brain-inbox' },
  });
  const user = await ur.json().catch(() => ({}));
  // We only needed the login: drop GitHub's token right away (best effort).
  await fetch(`https://api.github.com/applications/${encodeURIComponent(gh.clientId)}/token`, {
    method: 'DELETE',
    headers: { Accept: 'application/vnd.github+json', 'User-Agent': 'proviyaa-brain-inbox', 'Content-Type': 'application/json',
      Authorization: 'Basic ' + Buffer.from(`${gh.clientId}:${gh.clientSecret}`).toString('base64') },
    body: JSON.stringify({ access_token: tok.access_token }),
  }).catch(() => {});
  if (!ur.ok || !user.login) return back({ error: 'access_denied', error_description: 'could not read the GitHub account' });
  if (!identify(user.login, cfg)) {
    return back({ error: 'access_denied', error_description: 'this GitHub account is not on the brain-inbox list: ask the lead dev' });
  }
  const code = seal(secret, 'code', { sub: user.login, cid: st.cid, ru: st.ru, cc: st.cc }, CODE_TTL, nowMs);
  return back({ code });
}

function issue(cfg, sub, cid, nowMs) {
  const secret = cfg.tokenSecret();
  return json(200, {
    access_token: seal(secret, 'access', { sub, cid, aud: resourceUrl(cfg) }, ACCESS_TTL, nowMs),
    token_type: 'Bearer',
    expires_in: ACCESS_TTL,
    refresh_token: seal(secret, 'refresh', { sub, cid }, REFRESH_TTL, nowMs),
    scope: SCOPE,
  });
}

export function token(req, cfg, nowMs = Date.now()) {
  if (req.method !== 'POST') return oauthError(405, 'invalid_request', 'use POST');
  const b = req.body || {};
  const secret = cfg.tokenSecret();
  if (b.grant_type === 'authorization_code') {
    const c = open(secret, 'code', b.code, nowMs);
    if (!c) return oauthError(400, 'invalid_grant', 'code is invalid or expired');
    if (b.client_id !== c.cid) return oauthError(400, 'invalid_grant', 'code was issued to another client');
    if (b.redirect_uri !== c.ru) return oauthError(400, 'invalid_grant', 'redirect_uri does not match');
    if (typeof b.code_verifier !== 'string' || s256(b.code_verifier) !== c.cc) return oauthError(400, 'invalid_grant', 'PKCE check failed');
    if (!identify(c.sub, cfg)) return oauthError(400, 'invalid_grant', 'account is no longer allowed');
    return issue(cfg, c.sub, c.cid, nowMs);
  }
  if (b.grant_type === 'refresh_token') {
    const r = open(secret, 'refresh', b.refresh_token, nowMs);
    if (!r) return oauthError(400, 'invalid_grant', 'refresh token is invalid or expired');
    if (b.client_id && b.client_id !== r.cid) return oauthError(400, 'invalid_grant', 'refresh token was issued to another client');
    if (!identify(r.sub, cfg)) return oauthError(400, 'invalid_grant', 'account is no longer allowed');
    return issue(cfg, r.sub, r.cid, nowMs);
  }
  return oauthError(400, 'unsupported_grant_type', 'use authorization_code or refresh_token');
}

/** The caller's identity from `Authorization: Bearer`, or null. Re-checks the allow-list on every call. */
export function authenticate(headers, cfg, nowMs = Date.now()) {
  const m = /^Bearer\s+(\S+)$/i.exec(headers.authorization || '');
  if (!m) return { identity: null, hadToken: false };
  const t = open(cfg.tokenSecret(), 'access', m[1], nowMs);
  if (!t || !sameResource(t.aud, resourceUrl(cfg))) return { identity: null, hadToken: true };
  return { identity: identify(t.sub, cfg), hadToken: true };
}

export function unauthorized(cfg, hadToken) {
  const err = hadToken ? ', error="invalid_token"' : '';
  return json(401, { error: hadToken ? 'invalid_token' : 'unauthorized', error_description: 'sign in with GitHub to use brain-inbox' }, {
    'WWW-Authenticate': `Bearer resource_metadata="${metadataUrl(cfg)}"${err}`,
  });
}
