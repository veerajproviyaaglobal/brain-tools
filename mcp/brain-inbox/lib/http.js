// Node / Vercel request and response glue. Vercel may have parsed the body already (req.body).
const MAX_BODY = 256 * 1024;

function parseBody(text, type) {
  if (!text) return undefined;
  if (type.includes('application/x-www-form-urlencoded')) return Object.fromEntries(new URLSearchParams(text));
  return JSON.parse(text);
}

async function readStream(req) {
  let size = 0;
  const chunks = [];
  for await (const c of req) {
    size += c.length;
    if (size > MAX_BODY) throw new Error('body too large');
    chunks.push(c);
  }
  return Buffer.concat(chunks).toString('utf8');
}

export async function readRequest(req) {
  const url = new URL(req.url || '/', 'http://localhost');
  const query = { ...Object.fromEntries(url.searchParams), ...(req.query && typeof req.query === 'object' ? req.query : {}) };
  for (const [k, v] of Object.entries(query)) if (Array.isArray(v)) query[k] = v[0];
  const headers = {};
  for (const [k, v] of Object.entries(req.headers || {})) headers[k.toLowerCase()] = Array.isArray(v) ? v[0] : v;
  const type = headers['content-type'] || '';
  let body;
  let parseError = false;
  try {
    if (req.body !== undefined && req.body !== null && !(typeof req.body === 'string' || Buffer.isBuffer(req.body))) body = req.body;
    else if (typeof req.body === 'string' || Buffer.isBuffer(req.body)) body = parseBody(String(req.body), type);
    else if (req.method === 'POST') body = parseBody(await readStream(req), type);
  } catch {
    parseError = true;
  }
  return { method: req.method, path: url.pathname, query, headers, body, parseError };
}

export function send(res, { status, headers = {}, body }) {
  res.statusCode = status;
  for (const [k, v] of Object.entries(headers)) res.setHeader(k, v);
  if (body === null || body === undefined) return res.end();
  res.setHeader('Content-Type', 'application/json');
  res.end(JSON.stringify(body));
}

export function serverError(res, e) {
  console.error(`brain-inbox: ${e.message}`);
  send(res, { status: 500, body: { error: 'server_error', error_description: e.message } });
}
