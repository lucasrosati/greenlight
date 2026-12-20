#!/usr/bin/env bash
# scripts/find-python.sh — print the first Python >= 3.11 on PATH (the core's floor, ADR-0002), or
# fail. Same order as bin/greenlight; used by CI, where python3 may be an older system interpreter.
set -uo pipefail
for c in python3 python3.14 python3.13 python3.12 python3.11; do
  p="$(command -v "$c" 2>/dev/null)" || continue
  if "$p" -I -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' >/dev/null 2>&1; then
    echo "$p"; exit 0
  fi
done
echo "no Python >= 3.11 on PATH" >&2
exit 1
