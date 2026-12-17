# brain-tools

Shared tools and the template for every Proviyaa brain (plan v2, D-ORG-002/003). Python 3.10+ stdlib only
(evals also needs `anthropic`); the propose MCP is Node 22 with no dependencies. Version: `VERSION` (tagged).

## What is here

| Path | What |
|---|---|
| `template/` | the brain template (`new-brain.sh <slug> <PREFIX> "<Name>" <dir>`) |
| `schema/` | contract v1, card schema and template, lanes, lane spec v2 (`lane-spec-v2.md`, `lane-summary-template.md`), tags, PII patterns, ontology, hooks, never-do, setup |
| `bin/check.py` | the brain check (frontmatter, rules, links, cards, PII, golden questions); CI in every brain |
| `bin/sync.sh` | person-side `pull` / `push` / `status` (branch + PR; never pushes main or inbox) |
| `bin/brain-sync.py` | git → Cognee, per section, ledger, held commits skipped, reconcile |
| `bin/sessions-sync.py` | cards, standups, lessons → `-sessions` datasets with retention |
| `bin/audit.py`, `bin/decision-scan.py` | runner jobs: who changed what; cards → deciders and confirm PRs |
| `bin/evals.py` | golden questions (recall@k, traps, permission probes, same-model grader) |
| `bin/lint.py`, `bin/health.py`, `bin/access-diff.py` | weekly lint, `BRAIN-HEALTH.md`, access vs `access-matrix.yaml` |
| `bin/db-map.py` | database map from migrations (structure only, never rows); splits above the size cap |
| `bin/render-digest.py` | the generated digest inside a code repo's `AGENTS.md` (`--access all` for public repos) |
| `bin/brain-setup.py`, `bin/brain-doctor.py`, `bin/brain-hook.py`, `bin/render-hooks.py` | one setup per Mac, its checker, the hooks and never-do guards |
| `bin/cognee-admin-setup.py` | admin-only: datasets, ontology, agent keys straight into runner secrets, grants |
| `bin/brain-upgrade.py`, `migrations/` | template upgrades by version |
| `bin/rebuild-proof.py`, `bin/codeowners.py`, `bin/brain-query.py`, `bin/new-brain.sh` | rebuild proof, CODEOWNERS from the matrix, search, new brain |
| `mcp/brain-inbox/` | `propose_decision` MCP for Vercel (GitHub sign-in; writes cards to `inbox` only) |

## A brain in a sub-folder of a code repo

A brain is usually the root of its own repo. It can also live in a sub-folder of a code repo (ContechOS: `brain/`).
Root brains behave exactly as before; for a sub-folder brain:

| Tool | How it knows | What changes |
|---|---|---|
| `check.py`, `lint.py`, `brain-sync.py`, `render-digest.py` | by itself: point `--root` / `--brain` at the folder (`<repo>/brain`) | git paths read brain-relative (`--base` raw check, `--since` questions, sync's last-change headers); sync exports only that folder; the digest hint defaults to `brain` and names the last commit that changed the brain, not HEAD; lint `--repo NAME=PATH` source paths are from the repo root even if PATH is a sub-folder |
| `audit.py`, `decision-scan.py` | `subdir: brain` on the repo's entry in the runner's `repos.yaml` | audit checks only commits touching `brain/`, runs check.py and gitleaks on that folder's tree; the scan reads `brain/inbox/`, `brain/decisions/`... and commits there on `bot/confirm-*` |
| `mcp/brain-inbox` | `BRAIN_REPOS` value `owner/repo:brain` | cards go to `brain/inbox/` on the `inbox` branch; `decisions/open.md` is read from `brain/` |

## Tests

```bash
python3 -m unittest discover -s tests
cd mcp/brain-inbox && npm test
```

Secrets are never printed by any tool; keys are read from env or `~/.cognee/.env` only.
