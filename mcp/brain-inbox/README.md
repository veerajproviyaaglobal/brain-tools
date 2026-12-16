# brain-inbox: the `propose_decision` MCP server

A small remote MCP server (plan v2, section 9.3) that lets chat apps (claude.ai, Claude Desktop, ChatGPT) save
**decision cards** into a brain repo **without** writing to Cognee and without anyone pushing as an agent.

- **Tools:** `propose_decision(card)` and `list_open_decisions(project)`.
- **What a card does:** the server validates it exactly like `brain-tools/lib/cards.py` (same `card.json` and
  `patterns.json`), routes it, and commits **one new file** `inbox/<YYYY-MM-DDTHHMMZ>_brain-inbox_<ULID>.md` to the
  bot-owned **`inbox` branch** of the right brain repo (under `<dir>/` for a brain in a sub-folder). The morning "Decisions to confirm" PR picks it up.
- **Who sent it:** GitHub sign-in (OAuth). `proposed_by` is set from the login, never from the input:
  `<role>@gh:<login>` for team members, `external:<login>` for outsiders.
- **Stateless:** no database. Client registrations, sign-in state, codes and tokens are sealed with AES-256-GCM
  under `TOKEN_SECRET` (encrypted and tamper-proof, purpose-bound, with expiry).
- **Zero runtime dependencies.** Node 22, ESM.

## Rules the code enforces

| Rule | Where |
|---|---|
| Writes only to branch `inbox`, only new `inbox/*.md` files (`<dir>/inbox/*.md` for a sub-folder brain), never overwrites (no `sha` sent) | `lib/github.js` `assertInboxTarget`, `putInboxFile` |
| The only ref it can create is `refs/heads/inbox` (from `main`, when missing) | `lib/github.js` `ensureInboxBranch` |
| `scope: asset` rejected; secrets, PII and agent-aimed text rejected by **pattern name only** (no excerpt) | `lib/cards.js` (port of `cards.py`), `lib/scan.js` |
| `access: leads` → `restricted` repo; `scope: company` → `org` repo; else the card's `project` repo | `lib/cards.js` `route` |
| Not the lane's decider → `kind: proposal`; external login → `kind: proposal`, `proposed_by: external:<login>` | `lib/cards.js` |
| Logo, brand colours, fonts, tone → must name `supersedes`; marked `brand_wide: true` | `lib/cards.js` |
| No lanes configured for the target repo → refused (fails closed) | `lib/tools.js` |
| Anyone not in `ALLOWED_LOGINS` / `EXTERNAL_LOGINS` is refused at sign-in **and** on every call | `lib/config.js` `identify` |
| External logins cannot read (`list_open_decisions` refused); nobody can read `restricted` | `lib/tools.js` |
| Installation tokens are narrowed to the one repo and `contents: write` (or `read`) per call | `lib/github.js` |

## Files

```
api/mcp.js            POST /mcp: the MCP endpoint (Streamable HTTP, plain JSON, no SSE)
api/oauth.js          well-known metadata, /register, /authorize, /callback, /token
lib/                  cards.js (cards.py port), scan.js, pyre.js (Python regex → JS), github.js, oauth.js,
                      tokens.js, tools.js, mcp.js, render.js, ulid.js, config.js, http.js
lib/schema/           copies of brain-tools/schema/card.json and patterns.json (npm run sync-schema)
scripts/              sync-schema.mjs, gen-config.mjs (+ yamlmini.mjs)
tests/                node --test; fixtures/cards.json shared with cards.py (parity.py)
vercel.json           rewrites for /mcp, /.well-known/*, /register, /authorize, /callback, /token
```

## Tests

```
cd brain-tools/mcp/brain-inbox
npm test            # node --test, no network (fetch is mocked), needs python3 for the parity tests
```

The parity test runs every fixture in `tests/fixtures/cards.json` through both `lib/cards.js` and
`brain-tools/lib/cards.py` and requires identical errors, notes, fields, route and dedupe key. It also feeds the
card files the JS server writes back through `cards.parse_card()` + `validate()`, which must accept them unchanged.
`tests/schema-sync.test.js` fails if `lib/schema/` drifts from `brain-tools/schema/`: run `npm run sync-schema`.

## Environment variables (Vercel → Project → Settings → Environment Variables)

| Name | What | Example shape (never paste real values into git) |
|---|---|---|
| `PUBLIC_BASE_URL` | The deployment's public https URL, no trailing slash | `https://brain-inbox.vercel.app` |
| `TOKEN_SECRET` | Random, at least 32 characters. Rotating it signs everyone out | `openssl rand -base64 48` |
| `GH_OAUTH_CLIENT_ID` / `GH_OAUTH_CLIENT_SECRET` | The GitHub **OAuth App** (sign-in only) | from GitHub |
| `GH_APP_ID` | The GitHub **App** (the bot that commits) | `123456` |
| `GH_APP_PRIVATE_KEY` | The App's private key PEM. Multi-line paste is fine; `\n`-escaped one-liners also work | `-----BEGIN ...` |
| `GH_APP_INSTALLATIONS` | JSON: repo owner → installation id | `{"proviyaaretailtech":111,"veerajproviyaaglobal":222}` |
| `BRAIN_REPOS` | JSON: key → `owner/repo`, or `owner/repo:<dir>` when the brain lives in a sub-folder of a code repo (cards then go to `<dir>/inbox/`, `open.md` is read from `<dir>/decisions/`). Keys `org` and `restricted` are special | `{"onelocal":"proviyaaretailtech/onelocal-brain","contechos":"veerajproviyaaglobal/ContechOS:brain","pramana":"veerajproviyaaglobal/pramana-brain","org":"veerajproviyaaglobal/org-brain","restricted":"veerajproviyaaglobal/restricted-brain"}` |
| `ALLOWED_LOGINS` | JSON: GitHub login → role (team) | `{"veerajproviyaaglobal":"lead-dev","<founder-login>":"founder","<intern-login>":"intern"}` |
| `EXTERNAL_LOGINS` | JSON list: outsiders who may only propose | `["<designer-login>"]` |
| `LANE_DECIDERS` | JSON: brain key → lane → decider role (from each brain's `schema/lanes.yaml`) | generated, see below |
| `ALLOWED_REDIRECT_HOSTS` | Optional JSON list of chat-app callback hosts | default `["claude.ai","claude.com","chatgpt.com","chat.openai.com","localhost","127.0.0.1"]` |

Generate the three people/lanes values from git so they never drift:

```
node scripts/gen-config.mjs --access ../../../org-brain/schema/access-matrix.yaml \
  --brain onelocal=<path to onelocal-brain> --brain contechos=<path> --brain pramana=<path> \
  --brain org=../../../org-brain --brain restricted=../../../restricted-brain
```

It prints `ALLOWED_LOGINS=…`, `EXTERNAL_LOGINS=…`, `LANE_DECIDERS=…` lines to paste into Vercel. It reads a
`people:` mapping in `access-matrix.yaml` (`login: role` or `login: { role: … }`; role `external` counts as
external), an optional top-level `external:` list, and each `lanes.yaml`'s `lanes:` and `external:` entries.
`access-matrix.yaml` does not exist yet (Phase 0.2): when it is written, keep a `people:` block in that shape or
adjust `peopleFrom()` in `scripts/gen-config.mjs`. **Offboarding:** remove the login, regenerate, update the env var,
redeploy: the next call from that person is refused (every call re-checks the list).

## What the lead clicks to deploy (Claude does not deploy)

1. **GitHub App (the bot that commits)**: GitHub → Settings → Developer settings → GitHub Apps → New.
   - Name `proviyaa-brain-bot` (or similar). Webhook: **off**. Homepage: the Vercel URL.
   - Repository permissions: **Contents: Read and write**, **Pull requests: Read-only**, Metadata: Read (automatic).
     Nothing else. No account permissions.
   - Create, then **Generate a private key** (downloads a `.pem`). Note the **App ID**.
   - **Install** it on each account that owns brain repos (`proviyaaretailtech`, `veerajproviyaaglobal`) with
     **"Only select repositories"**: the brain repos and `restricted-brain` only, never code repos (a code repo
     whose brain is a sub-folder, `owner/repo:brain` in `BRAIN_REPOS`, counts as a brain repo here).
     The installation id is the number at the end of the installation's settings URL.
2. **GitHub OAuth App (sign-in only)**: Developer settings → OAuth Apps → New.
   - Homepage URL: the Vercel URL. **Authorization callback URL: `<PUBLIC_BASE_URL>/callback`**.
   - Copy the Client ID, generate a Client secret.
3. **Vercel**: Add New → Project → import the repo that holds `brain-tools`, **Root Directory:
   `brain-tools/mcp/brain-inbox`**, Framework preset: Other, no build command. Add every env var above
   (Production). Deploy. If the URL changed, update `PUBLIC_BASE_URL` and the OAuth App callback, then redeploy.
4. **Check**: `curl -i <PUBLIC_BASE_URL>/mcp -X POST` must answer **401** with a `WWW-Authenticate: Bearer
   resource_metadata="…"` header, and `<PUBLIC_BASE_URL>/.well-known/oauth-protected-resource` must return JSON.

## Adding it as a connector

- **claude.ai** (and Desktop, which uses the same account): Settings → Connectors → **Add custom connector** →
  URL `<PUBLIC_BASE_URL>/mcp` → Add → Connect → sign in with GitHub. Leave the OAuth client fields empty (the server
  supports dynamic registration).
- **ChatGPT**: Settings → Apps & Connectors → Advanced → developer mode on → **Create** connector → URL
  `<PUBLIC_BASE_URL>/mcp`, authentication **OAuth** → sign in with GitHub.

**Confirmations stay on.** In Claude, do **not** set `propose_decision` to "always allow" in shared accounts or
projects; ChatGPT confirms each write action on its own. One click per card is cheap and keeps a person in the loop.

## Limits (by design or for later)

- Stateless tokens cannot be revoked one by one: an auth code is single-use only in spirit (it lives 120 s and is
  PKCE-bound), an access token lives 1 h, a refresh token 30 days. Removing a login from the env lists cuts that
  person off on their next call; rotating `TOKEN_SECRET` signs everyone out.
- No SSE stream and no server-initiated messages: every answer is plain JSON (`GET /mcp` returns 405).
- No CORS headers: chat apps call from their servers. Browser-based tools such as MCP Inspector need a proxy.
- The audit job (plan 9.3) still has to flag any bot commit outside `inbox` and `bot/*`: GitHub cannot pin an App
  to one branch, so the guard lives in this code plus that audit.
