# brain-tools

Shared tools and the template for every Proviyaa brain (plan v2, D-ORG-002/003). Python 3.10+ stdlib only
(evals also needs `anthropic`); the propose MCP is Node 22 with no dependencies. Version: `VERSION` (tagged).

## What is here

| Path | What |
|---|---|
| `template/` | the brain template (`new-brain.sh <slug> <PREFIX> "<Name>" <dir>`) |
| `schema/` | contract v1, card schema and template, lanes, tags, PII patterns, ontology, hooks, never-do, setup |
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

## Tests

```bash
python3 -m unittest discover -s tests
cd mcp/brain-inbox && npm test
```

Secrets are never printed by any tool; keys are read from env or `~/.cognee/.env` only.
