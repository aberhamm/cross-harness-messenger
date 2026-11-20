#!/usr/bin/env bash
# Public-hygiene scan: tracked files and full git history (patches and messages).
# Exit 1 on any match. Deliberate matches go in scripts/hygiene.allow (one ERE per line,
# matched against the "path:line:text" output of grep).
set -u
cd "$(dirname "$0")/.."
SELF="scripts/hygiene.sh"
ALLOW="scripts/hygiene.allow"

# name|ERE
PATTERNS=(
  'tailnet-ip|(^|[^0-9.])100\.[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}([^0-9]|$)'
  'home-path|/Users/[A-Za-z]|/home/[A-Za-z]'
  'tailscale-name|\.ts\.net'
  'session-url|claude\.ai/code/session_'
  'email|[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}'
)

fail=0
tmp="$(mktemp)"; trap 'rm -f "$tmp" "$tmp.f" "$tmp.a" "$tmp.fail"' EXIT

# Commit metadata is public: tolerate the emails of the commits' own authors and
# committers (and HYGIENE_AUTHOR_EMAIL / git config user.email when set). CI has no
# git identity, so the history supplies them. Any other email still fails.
{ git log --all --format='%ae%n%ce' 2>/dev/null
  printf '%s\n' "${HYGIENE_AUTHOR_EMAIL:-}" "$(git config user.email 2>/dev/null || true)"; } |
  grep -v '^$' | sort -u > "$tmp.a" || true

filter() {  # drop the author emails, the allow-list, and nothing else
  if [ -s "$tmp.a" ]; then grep -vFf "$tmp.a" || true; else cat; fi |
    { if [ -f "$ALLOW" ]; then grep -vEf "$ALLOW" || true; else cat; fi; }
}

scan() {  # $1=label, reads candidate lines on stdin
  local label="$1" name re
  cat > "$tmp.f"
  for entry in "${PATTERNS[@]}"; do
    name="${entry%%|*}"; re="${entry#*|}"
    grep -E -e "$re" "$tmp.f" | filter > "$tmp" || true
    if [ -s "$tmp" ]; then
      echo "HYGIENE FAIL [$label] $name:"; head -20 "$tmp"; : > "$tmp.fail"  # scan runs in a pipeline subshell: a file, not a variable
    fi
  done
}

# 1. tracked tree (skip this script and the allow file)
git ls-files -z | grep -zv -e "^$SELF$" -e "^scripts/hygiene.allow$" |
  xargs -0 grep -InH '' 2>/dev/null | scan tree

# 2. history: every added/removed line and every commit message
{ git log --all --format='COMMIT %H%n%an <%ae>%n%B' ;
  git log --all -p --format= -- . ":(exclude)$SELF" ":(exclude)scripts/hygiene.allow" ; } | scan history

[ -e "$tmp.fail" ] && fail=1
if [ "$fail" -eq 0 ]; then echo "hygiene: clean (tree + history)"; fi
exit "$fail"
