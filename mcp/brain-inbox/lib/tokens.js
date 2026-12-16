// Stateless tokens: client registrations, GitHub sign-in state, auth codes, access and refresh tokens.
// Each is sealed with AES-256-GCM (encrypted and tamper-proof) under a key derived from TOKEN_SECRET,
// with its purpose bound in, so a code can never be replayed as an access token. No database.
import { createCipheriv, createDecipheriv, createHash, randomBytes } from 'node:crypto';

const keyFor = (secret) => createHash('sha256').update('brain-inbox/v1/' + secret).digest();

export function seal(secret, purpose, payload, ttlSeconds, nowMs = Date.now()) {
  const body = { ...payload, p: purpose };
  if (ttlSeconds) body.exp = Math.floor(nowMs / 1000) + ttlSeconds;
  const iv = randomBytes(12);
  const c = createCipheriv('aes-256-gcm', keyFor(secret), iv);
  c.setAAD(Buffer.from(purpose));
  const ct = Buffer.concat([c.update(JSON.stringify(body), 'utf8'), c.final()]);
  return Buffer.concat([iv, c.getAuthTag(), ct]).toString('base64url');
}

/** The payload, or null if the token is forged, for another purpose, or expired. */
export function open(secret, purpose, token, nowMs = Date.now()) {
  if (typeof token !== 'string' || token.length < 40 || token.length > 8192) return null;
  try {
    const buf = Buffer.from(token, 'base64url');
    const d = createDecipheriv('aes-256-gcm', keyFor(secret), buf.subarray(0, 12));
    d.setAAD(Buffer.from(purpose));
    d.setAuthTag(buf.subarray(12, 28));
    const body = JSON.parse(Buffer.concat([d.update(buf.subarray(28)), d.final()]).toString('utf8'));
    if (body.p !== purpose) return null;
    if (body.exp !== undefined && Math.floor(nowMs / 1000) >= body.exp) return null;
    return body;
  } catch {
    return null;
  }
}

export const s256 = (verifier) => createHash('sha256').update(verifier).digest('base64url');
export const randomVerifier = () => randomBytes(32).toString('base64url');
