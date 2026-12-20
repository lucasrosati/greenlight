#!/usr/bin/env bash
# scripts/check-no-persisted-credentials.sh [repo-dir] — fail-closed proof that a checkout keeps no
# credential in its git config (actions/checkout stores the job token as http.<url>.extraheader
# unless persist-credentials: false). git config --get-regexp exits 1 when nothing matches, 0 when
# something does, and anything else on error: only rc 1 passes. Only key names are printed, never values.
set -uo pipefail
dir="${1:-.}"
rc=0
names="$(git -C "$dir" config --local --name-only --get-regexp '^http\.(.*\.)?extraheader$')" || rc=$?
case "$rc" in
  1) echo "no persisted credentials" ;;
  0) echo "::error::persisted credential header(s): $(printf '%s' "$names" | tr '\n' ' ')"; exit 1 ;;
  *) echo "::error::git config failed (rc=$rc): cannot prove the absence of credentials"; exit 1 ;;
esac
