#!/usr/bin/env bash
# new-brain.sh <slug> <PREFIX> "<Name>" [target-dir]   (plan 17, K2)
# Makes a brain from the template, locally. It never creates a GitHub repo or pushes:
# it prints the exact commands for that, because creating a repo needs the lead's yes.
set -euo pipefail
here="$(cd "$(dirname "$0")/.." && pwd)"
slug="${1:?slug, e.g. pramana}"; prefix="${2:?PREFIX, e.g. PR}"; name="${3:?Name, e.g. 'Pramana AI'}"
target="${4:-$PWD/${slug}-brain}"
[[ "$slug" =~ ^[a-z][a-z0-9-]+$ ]] || { echo "slug must be lowercase letters, digits, dashes"; exit 2; }
[[ "$prefix" =~ ^[A-Z]{2,5}$ ]] || { echo "PREFIX must be 2-5 capital letters"; exit 2; }
[ -e "$target" ] && { echo "$target already exists: refusing to overwrite"; exit 2; }
mkdir -p "$target"
cp -R "$here/template/." "$target/"
ym="$(date -u +%Y-%m)"; day="$(TZ=Asia/Kolkata date +%Y-%m-%d)"
mv "$target/log/{{YYYY-MM}}.md" "$target/log/${ym}.md"
python3 - "$target" "$slug" "$prefix" "$name" "$ym" "$day" <<'PY'
import sys, pathlib
root, slug, prefix, name, ym, day = sys.argv[1:]
for p in pathlib.Path(root).rglob("*"):
    if p.is_file() and p.suffix in (".md", ".yaml", ".yml", ".json"):
        t = p.read_text()
        n = t.replace("{{SLUG}}", slug).replace("{{PREFIX}}", prefix).replace("{{NAME}}", name).replace("{{YYYY-MM}}", ym).replace("{{DATE}}", day)
        if n != t:
            p.write_text(n)
PY
cd "$target"
git init -q -b main
matrix="${BRAIN_ACCESS_MATRIX:-$here/../org-brain/access-matrix.yaml}"
[ -f "$matrix" ] && python3 "$here/bin/codeowners.py" --root . --matrix "$matrix" >/dev/null
python3 "$here/bin/check.py" --root . --quiet
git add -A && git -c commit.gpgsign=false commit -q -m "Brain created from template v$(cat "$here/VERSION")"
git branch inbox
cat <<MSG

Brain ready at $target (local only, branches main + inbox).
Next steps that need the lead (plan 17):
  K2  gh repo create <account>/${slug}-brain --private --source . --push   (needs the lead's typed yes)
  K2  add the repo to brain-runner/repos.yaml (sync + audit lists)
  K9  create datasets ${slug}-brain and ${slug}-sessions in the Cognee web UI (admin), UUIDs into org-brain datasets.json
  K11 grants per access-matrix.yaml; paste the brain's sync key into brain-runner secrets (never printed)
  K13 cloud environments and chat connectors
MSG
