---
id: {{PREFIX}}-BRAIN-OPS
title: Brain operations runbook
project: {{SLUG}}
lane: ops
sublane: null
doc_type: procedure
areas: []
access: team
owner: lead-dev
status: draft
audience: internal
last_reviewed: null
review_every_days: 90
links_to: []
source: null
source_sha: null
ingest: true
---
# Brain operations runbook

What to do when the brain or Cognee misbehaves.
The company version is `org-brain` `wiki/procedures/brain-ops.md` (ORG-BRAIN-OPS).
This page holds only what is special to this project.

## Cognee is down

Agents answer from `index.md` and `rg`, and say "memory unavailable, answering from files". Cards still go to git. The daily reconcile catches up.

## Wrong fact recalled

Fix the page in git, never in Cognee. Open a `brain-conflict` issue and add a golden question so it cannot return.

## Project specifics

None yet.
