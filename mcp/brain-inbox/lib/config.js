// Settings come only from environment variables (Vercel's encrypted env store). Errors name the
// variable, never its value.
export class ConfigError extends Error {}

const DEFAULT_REDIRECT_HOSTS = ['claude.ai', 'claude.com', 'chatgpt.com', 'chat.openai.com', 'localhost', '127.0.0.1'];

function raw(env, name) {
  const v = env[name];
  if (v === undefined || v === '') throw new ConfigError(`server setting ${name} is not set`);
  return v;
}

function json(env, name, fallback) {
  if ((env[name] === undefined || env[name] === '') && fallback !== undefined) return fallback;
  try {
    return JSON.parse(raw(env, name));
  } catch (e) {
    if (e instanceof ConfigError) throw e;
    throw new ConfigError(`server setting ${name} is not valid JSON`);
  }
}

export function config(env = process.env) {
  return {
    baseUrl: () => raw(env, 'PUBLIC_BASE_URL').replace(/\/+$/, ''),
    tokenSecret: () => {
      const s = raw(env, 'TOKEN_SECRET');
      if (s.length < 32) throw new ConfigError('server setting TOKEN_SECRET must be at least 32 characters');
      return s;
    },
    ghOAuth: () => ({ clientId: raw(env, 'GH_OAUTH_CLIENT_ID'), clientSecret: raw(env, 'GH_OAUTH_CLIENT_SECRET') }),
    ghApp: () => ({
      appId: raw(env, 'GH_APP_ID'),
      privateKey: raw(env, 'GH_APP_PRIVATE_KEY').replace(/\\n/g, '\n'),
      installations: json(env, 'GH_APP_INSTALLATIONS'),
    }),
    brainRepos: () => json(env, 'BRAIN_REPOS'),
    laneDeciders: () => json(env, 'LANE_DECIDERS'),
    allowedLogins: () => json(env, 'ALLOWED_LOGINS'),
    externalLogins: () => json(env, 'EXTERNAL_LOGINS', []),
    redirectHosts: () => json(env, 'ALLOWED_REDIRECT_HOSTS', DEFAULT_REDIRECT_HOSTS),
  };
}

/**
 * Who is this GitHub login? Team members carry a role; external people may only propose.
 * Logins are case-insensitive on GitHub. An account on both lists is treated as external.
 */
export function identify(login, cfg) {
  if (!login || typeof login !== 'string') return null;
  const low = login.toLowerCase();
  if (cfg.externalLogins().some((x) => String(x).toLowerCase() === low)) return { login, role: null, external: true };
  const team = Object.entries(cfg.allowedLogins()).find(([k]) => k.toLowerCase() === low);
  if (team) return { login, role: String(team[1]), external: false };
  return null;
}
