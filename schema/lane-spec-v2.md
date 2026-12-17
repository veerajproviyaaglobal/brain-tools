# Lane spec v2: one shape for every lane, in every brain

**What a lane is.** A lane is a kind of knowledge (product, development, ops, ...): what lives where, who owns it, who
decides, who may read it. **A lane is not a pipeline.** Factories, reports, digests, people and any later tool are
*consumers*: they read lanes and write back through cards and PRs. Lanes stay neutral so a new consumer needs no change
to them (lead dev, 17 Dec 2026: lane is not factory; lanes serve any consumer).

**Why one shape.** Any consumer reads any lane the same way: the summary first, then the ID index, then the one page it
needs. Small reads beat big reads (plan v2 §1.5, §12).

## 1. The shape

Every lane folder (`path:` in `schema/lanes.yaml`, ending in `/`) holds:

| Piece | What | Written by |
|---|---|---|
| `summary.md` | The lane in **1 to 3 lines** (text before the first `##`), then `## What lives here` (the pages and folders, one line each) and `## Consumers` (who reads this lane and for what). Links the brain's `glossary.md`. `doc_type: summary` | the lane owner |
| facts | **One fact, one home.** The lane's canonical pages sit at the lane root (for example `state.md`, `system.md`) or in `facts/`. Other pages point to a fact by ID, never restate it | the lane owner |
| `procedures/` | "How we do X here": conventions and runbooks for this lane. `doc_type: procedure` | anyone, owner reviews |
| `areas/` | One-page overviews, one per app or area (what it is, where it lives, where its facts are); `areas:` in the frontmatter names the area. Any `doc_type` that fits (`system` for an app) | the lane owner |
| `ids.md` | Every ID in the lane (pages, rules, decisions and their old references) → `file#anchor`. **Generated** by `check.py`; never edited by hand | `check.py` |
| glossary | Words live once, in `wiki/glossary.md`; lane pages link to it | — |

`facts/`, `procedures/` and `areas/` appear when the lane has such pages; an empty folder is not needed. A lane may keep a
folder under another name when its path is fixed by the plan (plan v2 §6.2): set `dirs:` on its line in `lanes.yaml`,
for example One Local's Development lane keeps its per-app overviews in `system/`:

```yaml
development: { owner: lead-dev, decider: lead-dev, access: team, path: wiki/development/,
               consumers: [factories, agents, people], dirs: { areas: system/ } }
```

**Size.** A hand-written page stays under about **300 lines**; past that it splits (plan v2 §6.4). Generated pages
(`source:` set in the frontmatter, such as the database maps) are exempt.

## 2. The lane line (manifest)

Each lane in `schema/lanes.yaml` names `owner`, `decider`, `access` (as in v1) and, new in v2, `consumers`: a list of
who reads the lane (for example `factories`, `agents`, `reports`, `digests`, `people`, `evals`). The list is open: a new
consumer is added to the line, the lane itself does not change.

## 3. Opting in

A brain without `lane_spec` stays on v1: `check.py` reports v2 shape gaps as **warnings** (one line per lane) and never
fails on them. A brain opts in in `schema/brain.manifest.yaml`:

```yaml
lane_spec:
  version: 2
  enforce: [development]   # lanes whose shape gaps are errors; "all" for every lane
```

With `version: 2`, `check.py` also **generates `ids.md`** in every lane folder (and, with `--no-write`, fails when one
is out of date). Lanes not in `enforce` still get warnings, so a brain moves lane by lane.

## 4. What `check.py` checks (per lane)

1. `summary.md` exists, has `doc_type: summary`, 1 to 3 summary lines, `## What lives here`, `## Consumers`, and a
   link to `glossary.md`.
2. `ids.md` exists and is current (v2 brains; generated).
3. The lane line has `consumers`.
4. Pages in `procedures/` are `doc_type: procedure`.
5. Hand-written pages in the lane folder are under 300 lines.

## 5. Reading order for any consumer

`AGENTS.md` → `index.md` → `wiki/<lane>/summary.md` → `wiki/<lane>/ids.md` (when you hold an ID) → the one page →
`rg` → Cognee. This is the Brain Contract read order with the lane summary added; it costs a consumer about 200 tokens
before the page it needs.
