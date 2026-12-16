// POST /mcp (rewritten here by vercel.json): the MCP endpoint.
import { config } from '../lib/config.js';
import { readRequest, send, serverError } from '../lib/http.js';
import { handleMcp } from '../lib/mcp.js';

export default async function handler(req, res) {
  try {
    send(res, await handleMcp(await readRequest(req), config()));
  } catch (e) {
    serverError(res, e);
  }
}
