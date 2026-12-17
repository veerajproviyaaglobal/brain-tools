---
id: new
kind: decision            # decision if you are the lane's decider in schema/lanes.yaml; otherwise proposal
title: ""                 # one line
decider: lead-dev         # a ROLE: founder | lead-dev | senior-dev | design | marketing | ops
proposed_by: ""           # person (role) + device or session, e.g. lead-dev@mac-1 (role@device; the role keeps it from reading as an e-mail)
lane: development         # from schema/lanes.yaml
access: team              # all | team | leads  (leads = money, contracts, personal detail: goes to restricted-brain)
project: ""               # project slug, e.g. onelocal
scope: project            # project | company. A one-off piece (one post, one banner) is NOT a card: note it in the job's notes
supersedes: []            # decision IDs this replaces, e.g. [D-OL-019]
affects: []               # rule IDs, page IDs, components, e.g. [REF-3, OL-STATE]
tool: claude-code         # claude-code | codex | claude-ai | chatgpt | cursor | gemini | other
session: ""               # session or transcript link, if any
decided_at: ""            # UTC ISO-8601, e.g. 2026-12-16T05:02:00Z
# optional (P6.7): valid_from / valid_to: ISO date, valid_to >= valid_from; superseded_by: an existing decision ID;
# confirmed: true | false. check.py warns when valid_to has passed and nothing supersedes the card.
---
## Decision
What was decided, in one or two sentences.

## Why
The reason.

## Rejected
Options considered and not chosen, one line each.
