#!/usr/bin/env bash
# sync.sh v2: keeps this machine's brain copy in step with GitHub. Never touches main directly.
#   sync.sh pull     pull main and inbox (rebase), write .brain-state.json
#   sync.sh push     check + gitleaks staged files, commit on a branch, push (lead: asks first;
#                    intern / cloud: own branch only), then open or update the PR
#   sync.sh status   one warning line for session start (stale copy, unpushed work, failed push)
# Run inside a brain (or pass --brain DIR). Exits non-zero on every failure and records it,
# so the next session start warns first (plan 3.3, 8.3).
# Env: BRAIN_ROLE (lead-dev|founder|senior-dev|intern|cloud|design|marketing|ops; default: git config brain.role)
#      BRAIN_PERSON (branch prefix; default: git config brain.person, else user name slug)
#      BRAIN_TOPIC (branch topic for push; default: sync-YYYYMMDD-HHMM)
#      BRAIN_YES=1  (the human already said yes in chat; skips the prompt for the lead)
#      BRAIN_NO_PR=1 (skip gh pr create; used by tests), BRAIN_REMOTE (default origin)
set -u
TOOLS="$(cd "$(dirname "$0")/.." && pwd)"
BRAIN=""
if [ "${1:-}" = "--brain" ]; then BRAIN="$2"; shift 2; fi
CMD="${1:-}"
[ -n "$BRAIN" ] || BRAIN="$(git rev-parse --show-toplevel 2>/dev/null || pwd)"
cd "$BRAIN" || { echo "brain: no folder $BRAIN" >&2; exit 2; }
[ -f schema/brain.manifest.yaml ] || { echo "brain: $BRAIN is not a brain (no schema/brain.manifest.yaml)" >&2; exit 2; }
STATE=".brain-state.json"
REMOTE="${BRAIN_REMOTE:-origin}"
PY="$(command -v python3 || true)"
[ -n "$PY" ] || { echo "brain: python3 is needed" >&2; exit 2; }

# keep local files out of git without editing a tracked .gitignore
if [ -d .git ] && ! grep -qx "$STATE" .git/info/exclude 2>/dev/null; then
  mkdir -p .git/info && printf '%s\n.envrc\n.brain-tools/\n' "$STATE" >> .git/info/exclude
fi

state() {  # state key=value ... (values: true/false/ints/strings)
  "$PY" - "$STATE" "$@" <<'EOF'
import json, sys, datetime, os
path, pairs = sys.argv[1], sys.argv[2:]
try:
    data = json.load(open(path))
except Exception:
    data = {}
for p in pairs:
    k, v = p.split("=", 1)
    if v in ("true", "false"):
        v = v == "true"
    elif v.lstrip("-").isdigit():
        v = int(v)
    elif v == "null":
        v = None
    data[k] = v
data["updated_at"] = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
tmp = path + ".tmp"
json.dump(data, open(tmp, "w"), indent=2)
os.replace(tmp, path)
EOF
}
now() { date -u +%Y-%m-%dT%H:%M:%SZ; }
fail() { state "last_error=$1" "$2=false"; echo "brain: $1" >&2; exit 1; }

role() { echo "${BRAIN_ROLE:-$(git config brain.role || echo intern)}"; }
person() {
  local p="${BRAIN_PERSON:-$(git config brain.person || git config user.name || echo someone)}"
  echo "$p" | tr '[:upper:]' '[:lower:]' | sed -E 's/[^a-z0-9]+/-/g; s/^-|-$//g'
}
has_remote() { git remote get-url "$REMOTE" >/dev/null 2>&1; }
pending_cards() { find inbox -maxdepth 1 -name '20*.md' 2>/dev/null | wc -l | tr -d ' '; }
unpushed() {
  if has_remote; then git log --branches --not --remotes="$REMOTE" --oneline 2>/dev/null | wc -l | tr -d ' '
  else git log --branches --oneline 2>/dev/null | wc -l | tr -d ' '; fi
}

do_pull() {
  has_remote || fail "no remote '$REMOTE'; nothing to pull" last_pull_ok
  git fetch -q "$REMOTE" main inbox 2>/dev/null || git fetch -q "$REMOTE" main || fail "fetch failed (offline?)" last_pull_ok
  local cur; cur="$(git rev-parse --abbrev-ref HEAD)"
  if [ "$cur" = "main" ]; then
    git pull -q --rebase --autostash "$REMOTE" main || fail "pull of main failed: settle the conflict by hand (git status)" last_pull_ok
  else
    # on a work branch: update local main without switching, then tell the person
    git fetch -q "$REMOTE" main:main 2>/dev/null || true
    behind=$(git rev-list --count "HEAD..$REMOTE/main" 2>/dev/null || echo 0)
    [ "$behind" = 0 ] || echo "brain: your branch '$cur' is $behind commit(s) behind main; rebase when ready (git rebase $REMOTE/main)"
  fi
  state last_pull_ok=true "last_pull_at=$(now)" "unpushed_commits=$(unpushed)" "pending_cards=$(pending_cards)" last_error=null
  echo "brain: pulled ($(git rev-parse --short "$REMOTE/main"))"
}

scan_staged() {
  if command -v gitleaks >/dev/null 2>&1; then
    gitleaks git --staged --no-banner --redact -c "$TOOLS/schema/gitleaks.toml" . >/dev/null 2>&1 \
      || gitleaks protect --staged --no-banner --redact -c "$TOOLS/schema/gitleaks.toml" >/dev/null 2>&1 \
      || return 1
  else
    echo "brain: gitleaks not installed; using check.py's secret scan only (install: brew install gitleaks)" >&2
  fi
  return 0
}

do_push() {
  local r p cur branch topic
  r="$(role)"; p="$(person)"; cur="$(git rev-parse --abbrev-ref HEAD)"
  own_branch() { case "$1" in brain/"$p"/*|claude/*|codex/*|cloud/*) return 0 ;; *) return 1 ;; esac; }
  if [ "$r" = intern ] || [ "$r" = cloud ]; then
    case "$cur" in main|inbox) ;; *) own_branch "$cur" || fail "you may push only your own branch (brain/$p/...); this is '$cur'" last_push_ok ;; esac
  fi
  git add -A
  if ! git diff --cached --quiet; then
    scan_staged || { git reset -q; fail "gitleaks found a secret in the changes; nothing committed" last_push_ok; }
    "$PY" "$TOOLS/bin/check.py" --root . --quiet >/dev/null 2>&1 || {
      git reset -q
      "$PY" "$TOOLS/bin/check.py" --root . --no-write | tail -20 >&2
      fail "check.py fails; nothing committed. Fix the errors above and run again" last_push_ok
    }
    git add -A  # check.py may have regenerated index files
    if [ "$cur" = "main" ] || [ "$cur" = "inbox" ]; then
      topic="${BRAIN_TOPIC:-sync-$(date +%Y%m%d-%H%M)}"
      branch="brain/$p/$topic"
      git switch -q -c "$branch" || fail "could not make branch $branch" last_push_ok
      cur="$branch"
    fi
    git -c commit.gpgsign="$(git config commit.gpgsign || echo false)" commit -q -m "brain: ${BRAIN_TOPIC:-session notes} ($p)" \
      || fail "commit failed" last_push_ok
  fi
  [ "$cur" = "main" ] && fail "refusing to push main: agents never push to main" last_push_ok
  [ "$cur" = "inbox" ] && fail "refusing to push inbox: only the bot writes there" last_push_ok
  local ahead
  if has_remote && git rev-parse -q --verify "$REMOTE/$cur" >/dev/null; then ahead=$(git rev-list --count "$REMOTE/$cur..HEAD")
  else ahead=$(git rev-list --count "main..HEAD" 2>/dev/null || echo 1); fi
  if [ "$ahead" = 0 ]; then
    state last_push_ok=true "unpushed_commits=$(unpushed)" "pending_cards=$(pending_cards)" last_error=null
    echo "brain: nothing to push"; return 0
  fi
  has_remote || fail "no remote '$REMOTE'; committed on $cur but not pushed" last_push_ok

  case "$r" in
    intern|cloud)
      own_branch "$cur" || fail "you may push only your own branch (brain/$p/...); this is '$cur'" last_push_ok ;;
    *)
      if [ "${BRAIN_YES:-}" != "1" ]; then
        if { : </dev/tty; } 2>/dev/null; then
          printf "brain: push branch '%s' (%s commit(s)) to %s and open a PR? [y/N] " "$cur" "$ahead" "$REMOTE" > /dev/tty
          read -r ans < /dev/tty || ans=""
        else ans=""; fi
        case "$ans" in y|Y|yes|YES) ;; *)
          state last_push_ok=false "unpushed_commits=$(unpushed)" "last_error=push waiting for a yes ($cur)" "pending_cards=$(pending_cards)"
          echo "brain: committed on '$cur', not pushed (needs your yes). Run again and answer y, or BRAIN_YES=1 after saying yes in chat."
          return 3 ;;
        esac
      fi ;;
  esac
  git push -q -u "$REMOTE" "$cur" || fail "push of $cur failed (offline, or the remote moved: pull and retry)" last_push_ok
  if [ "${BRAIN_NO_PR:-}" != "1" ] && command -v gh >/dev/null 2>&1; then
    if gh pr view "$cur" --json url -q .url >/dev/null 2>&1; then
      echo "brain: PR updated: $(gh pr view "$cur" --json url -q .url)"
    else
      gh pr create --fill --base main --head "$cur" >/dev/null 2>&1 \
        && echo "brain: PR opened: $(gh pr view "$cur" --json url -q .url)" \
        || { state last_push_ok=true "last_error=pushed $cur but could not open the PR"; echo "brain: pushed, but could not open the PR (gh pr create --fill)" >&2; exit 1; }
    fi
  fi
  state last_push_ok=true "last_push_at=$(now)" "unpushed_commits=$(unpushed)" "pending_cards=$(pending_cards)" last_error=null
  echo "brain: pushed $cur"
}

do_status() {
  "$PY" - "$STATE" "$(unpushed)" "$(pending_cards)" <<'EOF'
import json, sys, datetime
path, unp, cards = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
try:
    s = json.load(open(path))
except Exception:
    s = {}
warn = []
last = s.get("last_pull_at")
if not last:
    warn.append("this brain copy was never pulled by sync.sh")
else:
    age = datetime.datetime.now(datetime.timezone.utc) - datetime.datetime.strptime(last, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)
    if age.total_seconds() > 86400:
        warn.append(f"this brain copy is {age.days} day(s) old" if age.days else "this brain copy is over 24 hours old")
if s.get("last_pull_ok") is False:
    warn.append("the last pull failed")
if s.get("last_push_ok") is False:
    warn.append("the last push did not happen: " + str(s.get("last_error") or "unknown"))
if unp:
    warn.append(f"{unp} unpushed commit(s)")
if cards:
    warn.append(f"{cards} card(s) waiting in inbox/")
print("BRAIN WARNING: " + "; ".join(warn) if warn else "brain: up to date")
sys.exit(1 if warn else 0)
EOF
}

case "$CMD" in
  pull) do_pull ;;
  push) do_push ;;
  status) do_status ;;
  *) echo "usage: sync.sh [--brain DIR] pull|push|status" >&2; exit 2 ;;
esac
