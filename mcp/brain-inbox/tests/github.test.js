// GitHub App JWT, installation tokens, and the inbox-only write guard.
import assert from 'node:assert/strict';
import { createVerify } from 'node:crypto';
import { test } from 'node:test';
import { assertInboxTarget, appJwt, ensureInboxBranch, installationToken, putInboxFile, splitRepo } from '../lib/github.js';
import { mockGitHub, testKeys } from './helpers.js';

test('appJwt: RS256 header, iss/iat/exp claims, signature verifies with the public key', () => {
  const { privateKey, publicKey } = testKeys();
  const now = Date.UTC(2026, 11, 16, 5, 2, 0);
  const jwt = appJwt('12345', privateKey, now);
  const [h, p, s] = jwt.split('.');
  assert.deepEqual(JSON.parse(Buffer.from(h, 'base64url')), { alg: 'RS256', typ: 'JWT' });
  const claims = JSON.parse(Buffer.from(p, 'base64url'));
  assert.equal(claims.iss, '12345');
  assert.equal(claims.iat, now / 1000 - 60);
  assert.ok(claims.exp - now / 1000 <= 600, 'GitHub rejects JWTs over 10 minutes');
  const v = createVerify('RSA-SHA256');
  v.update(`${h}.${p}`);
  assert.ok(v.verify(publicKey, Buffer.from(s, 'base64url')));
});

test('installationToken: per-owner installation, narrowed to one repo and the asked permissions', async (t) => {
  const { calls } = mockGitHub(t);
  const tok = await installationToken({ appId: '1', privateKey: testKeys().privateKey, installations: { acme: 99 } }, 'acme', 'onelocal-brain', { contents: 'write' });
  assert.equal(tok, 'test-installation-token');
  assert.equal(calls[0].path, '/app/installations/99/access_tokens');
  assert.deepEqual(calls[0].body, { repositories: ['onelocal-brain'], permissions: { contents: 'write' } });
  assert.match(calls[0].headers.Authorization, /^Bearer ey/);
  await assert.rejects(installationToken({ appId: '1', privateKey: testKeys().privateKey, installations: {} }, 'other', 'r', {}), /no GitHub App installation/);
});

test('guard: only branch inbox and only a new .md directly under inbox/', () => {
  assert.doesNotThrow(() => assertInboxTarget('inbox', 'inbox/2026-12-16T0502Z_brain-inbox_01ABC.md'));
  for (const [branch, path] of [
    ['main', 'inbox/a.md'], ['bot/confirm-lead-dev', 'inbox/a.md'], ['inbox ', 'inbox/a.md'],
    ['inbox', 'decisions/a.md'], ['inbox', 'inbox/../decisions/a.md'], ['inbox', 'inbox/sub/a.md'],
    ['inbox', 'inbox/a.txt'], ['inbox', '/inbox/a.md'], ['inbox', 'inbox/.md'], ['inbox', undefined],
  ]) assert.throws(() => assertInboxTarget(branch, path), /refused/, `${branch} ${path}`);
});

test('splitRepo: owner/repo, or owner/repo:<dir> for a brain in a sub-folder; anything else refused', () => {
  assert.deepEqual(splitRepo('acme/onelocal-brain'), { owner: 'acme', name: 'onelocal-brain', dir: '' });
  assert.deepEqual(splitRepo('acme/ContechOS:brain'), { owner: 'acme', name: 'ContechOS', dir: 'brain' });
  assert.deepEqual(splitRepo('acme/app:docs/brain'), { owner: 'acme', name: 'app', dir: 'docs/brain' });
  for (const bad of ['acme/app:', 'acme/app:../x', 'acme/app:./b', 'acme/app:/brain', 'acme/app:brain/', 'acme/app:a//b', 'acme/app:.git', 'app:brain', undefined]) {
    assert.throws(() => splitRepo(bad), /bad repo name/, String(bad));
  }
});

test('guard with a sub-folder: only <dir>/inbox/*.md on branch inbox', () => {
  assert.doesNotThrow(() => assertInboxTarget('inbox', 'brain/inbox/2026-12-16T0502Z_brain-inbox_01ABC.md', 'brain'));
  for (const path of ['inbox/a.md', 'brain/decisions/a.md', 'brain/inbox/../a.md', 'brain/inbox/sub/a.md', 'other/inbox/a.md', 'brainx/inbox/a.md']) {
    assert.throws(() => assertInboxTarget('inbox', path, 'brain'), /refused/, path);
  }
  assert.throws(() => assertInboxTarget('inbox', '../inbox/a.md', '..'), /refused/);
  assert.throws(() => assertInboxTarget('main', 'brain/inbox/a.md', 'brain'), /refused/);
});

test('putInboxFile refuses a bad target before any network call', async (t) => {
  const { calls } = mockGitHub(t);
  await assert.rejects(putInboxFile('t', 'o', 'r', { branch: 'main', path: 'inbox/a.md', content: 'x', message: 'm' }), /refused/);
  await assert.rejects(putInboxFile('t', 'o', 'r', { branch: 'inbox', path: 'AGENTS.md', content: 'x', message: 'm' }), /refused/);
  assert.equal(calls.length, 0);
});

test('ensureInboxBranch: creates refs/heads/inbox from main only when missing', async (t) => {
  const gh = mockGitHub(t);
  assert.equal(await ensureInboxBranch('t', 'o', 'r'), true);
  const made = gh.calls.find((c) => c.method === 'POST');
  assert.deepEqual(made.body, { ref: 'refs/heads/inbox', sha: 'mainsha' });
  gh.calls.length = 0;
  assert.equal(await ensureInboxBranch('t', 'o', 'r'), false);
  assert.ok(!gh.calls.some((c) => c.method !== 'GET'), 'no write when the branch exists');
});
