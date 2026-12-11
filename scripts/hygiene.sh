#!/usr/bin/env bash
# Public-hygiene scan: tracked files and full git history (patches and messages).
# Exit 1 on any match. Deliberate matches go in scripts/hygiene.allow (one ERE per line,
# matched against the "path:line:text" output of grep).
#
# Usage: bash scripts/hygiene.sh
#   CHM_HYGIENE_PRIVATE    path to an untracked file of extra patterns (default: .hygiene-private
#                          in the repo root, which is gitignored). One "name|ERE" per line;
#                          blank lines and lines starting with # are ignored.
#   HYGIENE_AUTHOR_EMAIL   an extra email tolerated in commit metadata (the emails of the
#                          history's own authors and `git config user.email` are tolerated already).
#   scripts/hygiene.allow  optional allow-list: extended regular expressions, one per line, matched
#                          against "path:line:text". No comments or blank lines: every line is a pattern.
set -u
cd "$(dirname "$0")/.."
ALLOW="scripts/hygiene.allow"

# Generic patterns only. Private patterns (hostnames, project names, ...) load from an
# UNTRACKED file: $CHM_HYGIENE_PRIVATE, else .hygiene-private in the repo root. One
# "name|ERE" per line; blank lines and lines starting with # are ignored. The patterns
# below are written so that this file does not match them itself: it is scanned too.
PATTERNS=(
  'tailnet-ip|(^|[^0-9.])100\.(6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7])\.[0-9]{1,3}\.[0-9]{1,3}([^0-9]|$)'
  'home-path|/Users/[[:alpha:]]|/home/[[:alpha:]]'
  'tailscale-name|\.ts\.net'
  'session-url|claude\.ai/code/session'
  'private-key|-----BEGIN [A-Z ]*PRIVATE KEY'
  'token|ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9]{20,}|xox[baprs]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16}'
  'email|[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}'
)
GENERIC_COUNT=${#PATTERNS[@]}

PRIVATE="${CHM_HYGIENE_PRIVATE:-.hygiene-private}"
if [ -f "$PRIVATE" ]; then
  while IFS= read -r line; do
    case "$line" in ''|'#'*) continue ;; esac
    PATTERNS+=("$line")
  done < "$PRIVATE"
  echo "hygiene: generic patterns plus $(( ${#PATTERNS[@]} - GENERIC_COUNT )) private pattern(s) from $PRIVATE"
else
  echo "hygiene: only the generic patterns ran (no private file at $PRIVATE)"
fi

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

# 1. tracked tree (every file, this script included)
git ls-files -z | xargs -0 grep -InH '' 2>/dev/null | scan tree

# 2. history: every added/removed line and every commit message
{ git log --all --format='COMMIT %H%n%an <%ae>%n%B' ;
  git log --all -p --format= ; } | scan history

[ -e "$tmp.fail" ] && fail=1
if [ "$fail" -eq 0 ]; then echo "hygiene: clean (tree + history)"; fi
exit "$fail"
