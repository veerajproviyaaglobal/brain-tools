# Template migrations

One file per template version: `v<MAJOR>_<MINOR>.py` exposing `apply(root: pathlib.Path) -> list[str]`
(returns one line per change made). `brain-upgrade` runs every migration newer than a brain's
`template_version`, in order, then sets `template_version` and runs `check.py`.

Rules: additive only (a new folder, a new field with a default); idempotent; never touch `raw/` or `decisions/`
content; a breaking change is a new major version with a written plan (plan 4.6).
v1.0 is the base: no migration file.
