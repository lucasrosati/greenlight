#!/usr/bin/env bash
# tests/ci/check-no-persisted-credentials.test.sh — the CI credential check against synthetic repos:
# clean passes; scoped, unscoped, included (include.path, includeIf) and global extraheader fail
# without printing the value; a malformed config and a missing repository fail instead of passing. No network, temporary HOME.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd -P)"
CHECK="$ROOT/scripts/check-no-persisted-credentials.sh"
T="$(cd "$(mktemp -d "${TMPDIR:-/tmp}/greenlight-credcheck.XXXXXX")" && pwd -P)"   # realpath: includeIf gitdir: compares real paths
trap 'rm -rf "$T"' EXIT
export HOME="$T/home" GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL="$T/gitconfig"
mkdir -p "$HOME"; : >"$GIT_CONFIG_GLOBAL"
SECRET="c3ludGhldGljLXZhbHVl"   # synthetic, must never appear in the output
pass=0; fail=0
expect() { # expect <name> <want-rc> <repo>
  local rc=0 out; out="$(bash "$CHECK" "$3" 2>&1)" || rc=$?
  if [[ "$rc" -eq "$2" && "$out" != *"$SECRET"* ]]; then echo "ok   - $1 (rc=$rc)"; pass=$((pass + 1))
  else echo "FAIL - $1 (rc=$rc, want $2): $out"; fail=$((fail + 1)); fi
}
repo() { git init -q "$T/$1"; echo "$T/$1"; }
r="$(repo clean)";    expect "clean checkout passes" 0 "$r"
r="$(repo scoped)";   git -C "$r" config --local http.https://github.com/.extraheader "AUTHORIZATION: basic $SECRET"
                      expect "scoped http.<url>.extraheader fails, value not printed" 1 "$r"
r="$(repo unscoped)"; git -C "$r" config --local http.extraHeader "AUTHORIZATION: basic $SECRET"
                      expect "unscoped http.extraHeader fails, value not printed" 1 "$r"
r="$(repo other)";    git -C "$r" config --local http.postBuffer 524288000
                      expect "unrelated http.* key passes" 0 "$r"
r="$(repo broken)";   printf '[broken\n' >"$r/.git/config"
                      expect "malformed .git/config fails (not passed by negation)" 1 "$r"
mkdir -p "$T/not-a-repo"; expect "directory without a repository fails" 1 "$T/not-a-repo"
r="$(repo included)"; printf '[http]\n\textraheader = AUTHORIZATION: basic %s\n' "$SECRET" >"$T/included.cfg"
                      git -C "$r" config --local include.path "$T/included.cfg"
                      expect "header loaded through include.path fails, value not printed" 1 "$r"
r="$(repo includeif)"; git -C "$r" config --local "includeIf.gitdir:$T/includeif/.path" "$T/included.cfg"
                      expect "header loaded through includeIf fails, value not printed" 1 "$r"
r="$(repo global)";   git config --global http.https://github.com/.extraheader "AUTHORIZATION: basic $SECRET"
                      expect "header in the global config fails, value not printed" 1 "$r"
                      git config --global --unset http.https://github.com/.extraheader
echo "credcheck: $pass passed, $fail failed"
[[ $fail -eq 0 ]]
