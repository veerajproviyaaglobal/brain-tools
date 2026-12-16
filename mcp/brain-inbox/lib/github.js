// GitHub App auth and the only two write calls this server makes: create the `inbox` branch and
// add one new file under inbox/ (or <dir>/inbox/ for a brain in a sub-folder of its repo). Both are pinned in
// code (plan 9.3): GitHub cannot limit an App to a branch.
import { createSign } from 'node:crypto';

const API = 'https://api.github.com';
export const INBOX_BRANCH = 'inbox';
const INBOX_PATH = /^inbox\/[0-9A-Za-z][0-9A-Za-z_.-]*\.md$/;
// A brain sub-folder: plain segments, none starting with a dot (so never `.` or `..`).
const DIR = /^[A-Za-z0-9_-][A-Za-z0-9._-]*(?:\/[A-Za-z0-9_-][A-Za-z0-9._-]*)*$/;

export class GitHubError extends Error {
  constructor(status, what) {
    super(`GitHub ${what} failed (HTTP ${status})`);
    this.status = status;
  }
}

const b64url = (buf) => Buffer.from(buf).toString('base64url');

/** App JWT (RS256), valid 9 minutes, backdated 60 s for clock drift, as GitHub recommends. */
export function appJwt(appId, privateKeyPem, nowMs = Date.now()) {
  const now = Math.floor(nowMs / 1000);
  const header = b64url(JSON.stringify({ alg: 'RS256', typ: 'JWT' }));
  const payload = b64url(JSON.stringify({ iat: now - 60, exp: now + 540, iss: String(appId) }));
  const signer = createSign('RSA-SHA256');
  signer.update(`${header}.${payload}`);
  return `${header}.${payload}.${b64url(signer.sign(privateKeyPem))}`;
}

async function call(method, path, auth, what, body) {
  const res = await fetch(API + path, {
    method,
    headers: {
      Accept: 'application/vnd.github+json',
      Authorization: auth,
      'X-GitHub-Api-Version': '2022-11-28',
      'User-Agent': 'proviyaa-brain-inbox',
      ...(body ? { 'Content-Type': 'application/json' } : {}),
    },
    body: body ? JSON.stringify(body) : undefined,
  });
  const data = res.status === 204 ? null : await res.json().catch(() => null);
  return { status: res.status, ok: res.ok, data, what };
}

/**
 * "owner/name" → { owner, name, dir: '' }, only for repos listed in BRAIN_REPOS.
 * "owner/name:brain" → dir 'brain': the brain lives in that sub-folder of a code repo (ContechOS).
 */
export function splitRepo(full) {
  const m = /^([A-Za-z0-9-]+)\/([A-Za-z0-9._-]+)(?::(.+))?$/.exec(full || '');
  if (!m || (m[3] !== undefined && !DIR.test(m[3]))) throw new Error(`bad repo name in BRAIN_REPOS: ${full}`);
  return { owner: m[1], name: m[2], dir: m[3] || '' };
}

/** A brain-relative path as a repo path. */
export const inDir = (dir, path) => (dir ? `${dir}/${path}` : path);

/** A short-lived installation token narrowed to one repo and the permissions this call needs. */
export async function installationToken(app, owner, repo, permissions) {
  const id = app.installations[owner];
  if (!id) throw new Error(`no GitHub App installation listed for ${owner} in GH_APP_INSTALLATIONS`);
  const r = await call('POST', `/app/installations/${encodeURIComponent(id)}/access_tokens`,
    `Bearer ${appJwt(app.appId, app.privateKey)}`, 'installation token', { repositories: [repo], permissions });
  if (!r.ok || !r.data?.token) throw new GitHubError(r.status, r.what);
  return r.data.token;
}

/** Throws unless the write goes to the inbox branch and one .md file directly under <dir>/inbox/. */
export function assertInboxTarget(branch, path, dir = '') {
  if (branch !== INBOX_BRANCH) throw new Error(`refused: this server writes only to the ${INBOX_BRANCH} branch (got ${branch})`);
  const prefix = dir ? `${dir}/` : '';
  if (typeof path !== 'string' || path.includes('..') || (dir && !DIR.test(dir)) || !path.startsWith(prefix)
    || !INBOX_PATH.test(path.slice(prefix.length))) {
    throw new Error(`refused: this server writes only new ${prefix}inbox/*.md files (got ${path})`);
  }
}

/** Create refs/heads/inbox from main if it does not exist yet. */
export async function ensureInboxBranch(token, owner, repo) {
  const auth = `token ${token}`;
  const base = `/repos/${owner}/${repo}/git`;
  const have = await call('GET', `${base}/ref/heads/${INBOX_BRANCH}`, auth, 'read inbox branch');
  if (have.ok) return false;
  if (have.status !== 404) throw new GitHubError(have.status, have.what);
  const main = await call('GET', `${base}/ref/heads/main`, auth, 'read main branch');
  if (!main.ok) throw new GitHubError(main.status, main.what);
  const made = await call('POST', `${base}/refs`, auth, 'create inbox branch', { ref: `refs/heads/${INBOX_BRANCH}`, sha: main.data.object.sha });
  if (!made.ok && made.status !== 422) throw new GitHubError(made.status, made.what); // 422: created meanwhile
  return true;
}

/** Add one NEW file on the inbox branch (no sha is sent, so an existing file is never overwritten). */
export async function putInboxFile(token, owner, repo, { branch, path, content, message, dir = '' }) {
  assertInboxTarget(branch, path, dir);
  const r = await call('PUT', `/repos/${owner}/${repo}/contents/${path}`, `token ${token}`, 'write card', {
    message,
    content: Buffer.from(content, 'utf8').toString('base64'),
    branch,
  });
  if (!r.ok) throw new GitHubError(r.status, r.what);
  return { commit: r.data?.commit?.sha || null, url: r.data?.content?.html_url || null };
}

/** Read a text file from the default branch; null when it does not exist. */
export async function readFile(token, owner, repo, path) {
  const r = await call('GET', `/repos/${owner}/${repo}/contents/${path}`, `token ${token}`, 'read file');
  if (r.status === 404) return null;
  if (!r.ok) throw new GitHubError(r.status, r.what);
  return Buffer.from(r.data.content || '', 'base64').toString('utf8');
}
