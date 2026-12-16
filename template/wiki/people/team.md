---
id: {{PREFIX}}-TEAM
title: Team, roles and decision rights
project: {{SLUG}}
lane: people
sublane: null
doc_type: team
areas: []
access: team
owner: founder
status: draft
audience: internal
last_reviewed: null
review_every_days: 30
links_to: []
source: null
source_sha: null
ingest: true
---
# Team, roles and decision rights

Roles, owners and who decides what (roles, not names; no personal data).
Lane owners and deciders are in `schema/lanes.yaml`.
The deputy approver is the senior dev for development and ops lanes.

## Roles

| Role | Owns | Decides |
|---|---|---|
| founder | Product, Business, Legal, People | Product, Business, Legal, People lanes |
| lead-dev | Development, Ops, Research | Development, Ops, Research, Design lanes |
| senior-dev | Deputy approver | Development and Ops when the lead dev is away |

## Live-system rule

Any one of the lead dev, the founder or the senior dev approves a live-database change; the brain records who approved each one (D-ORG-009).
