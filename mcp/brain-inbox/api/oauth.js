// OAuth and metadata endpoints. vercel.json rewrites each public path here with ?route=<name>.
import { config } from '../lib/config.js';
import { readRequest, send, serverError } from '../lib/http.js';
import { authorizationServerMetadata, authorize, callback, protectedResourceMetadata, register, token } from '../lib/oauth.js';

const ROUTES = {
  'protected-resource': (r, c) => protectedResourceMetadata(c),
  'authorization-server': (r, c) => authorizationServerMetadata(c),
  register,
  authorize,
  callback,
  token,
};

function routeOf(req) {
  if (req.query.route) return req.query.route;
  if (req.path.startsWith('/.well-known/oauth-protected-resource')) return 'protected-resource';
  if (req.path.startsWith('/.well-known/oauth-authorization-server') || req.path.startsWith('/.well-known/openid-configuration')) return 'authorization-server';
  return req.path.replace(/^\/+|\/+$/g, '');
}

export default async function handler(req, res) {
  try {
    const r = await readRequest(req);
    const fn = ROUTES[routeOf(r)];
    if (!fn) return send(res, { status: 404, body: { error: 'not_found' } });
    if (r.parseError) return send(res, { status: 400, body: { error: 'invalid_request', error_description: 'body is not valid JSON or form data' } });
    send(res, await fn(r, config()));
  } catch (e) {
    serverError(res, e);
  }
}
