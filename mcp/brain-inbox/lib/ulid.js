// ULID: 48-bit time + 80 random bits, Crockford base32, 26 characters. Sorts by time.
import { randomBytes } from 'node:crypto';

const ALPHABET = '0123456789ABCDEFGHJKMNPQRSTVWXYZ';

export function ulid(now = Date.now()) {
  let t = BigInt(now);
  let time = '';
  for (let i = 0; i < 10; i++) {
    time = ALPHABET[Number(t % 32n)] + time;
    t /= 32n;
  }
  let r = BigInt('0x' + randomBytes(10).toString('hex'));
  let rand = '';
  for (let i = 0; i < 16; i++) {
    rand = ALPHABET[Number(r % 32n)] + rand;
    r /= 32n;
  }
  return time + rand;
}
