#!/usr/bin/env bash
# tests/harness/legacy-e2e.sh — offline end-to-end of the legacy runner, greenlight.sh unchanged.
#
# Each scenario builds a throwaway world under $TMPDIR: a bare git origin, a clone as REPO_DIR, a
# synthetic prompt and queue, and fail-closed shims for gh and claude (tests/harness/shims). The
# runner runs under `env -i` with a temporary HOME, no tokens, git restricted to file:// and the
# shims first in PATH; "the human" merges by squashing into the bare origin. No network, no
# credentials, no operator files. Usage: bash tests/harness/legacy-e2e.sh  (KEEP=1 keeps the worlds)
# shellcheck disable=SC2016  # single-quoted sh -c bodies expand inside the isolated env, on purpose
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
ROOT="$(cd "$HERE/../.." && pwd -P)"
SHIMS="$HERE/shims"
RUNNER_BASH="/bin/bash"; [[ -x "$RUNNER_BASH" ]] || RUNNER_BASH="$(command -v bash)"   # macOS: bash 3.2
# real tools the runner needs; the shims dir comes first so gh/claude always resolve to the shims
SYS_PATH="/usr/bin:/bin:/usr/sbin:/sbin"
for t in git jq perl; do
  p="$(command -v "$t")" || { echo "harness needs $t" >&2; exit 2; }
  SYS_PATH="$SYS_PATH:$(dirname "$p")"
done
[[ -x "$SHIMS/gh" && -x "$SHIMS/claude" ]] || { echo "shims missing or not executable in $SHIMS" >&2; exit 2; }
# paths are written into an env file the runner sources: allow only plain path characters
safe_path() { [[ "$1" =~ ^[A-Za-z0-9/._-]+$ ]] || { echo "unsafe path for the harness: $1" >&2; exit 2; }; }
safe_path "$ROOT"
echo "# runner shell: $("$RUNNER_BASH" -c 'echo "$BASH_VERSION"') ($RUNNER_BASH)"
set -m   # every background runner gets its own process group, so its children can be signalled too

pass=0; fail=0; RPID=""; WORLDS=(); GENV=()
ok()  { echo "ok   - $1"; pass=$((pass + 1)); }
nok() { echo "FAIL - $1"; fail=$((fail + 1)); }
check() { local d="$1"; shift; if "$@" >/dev/null 2>&1; then ok "$d"; else nok "$d"; fi; }
require() { check "$@"; [[ $fail -eq 0 ]] || { echo "isolation precondition failed — aborting before anything runs" >&2; exit 1; }; }
cleanup() {
  local w
  [[ -n "$RPID" ]] && kill -KILL -- -"$RPID" 2>/dev/null || true
  if [[ "${KEEP:-0}" == "1" || $fail -gt 0 ]]; then
    for w in ${WORLDS[@]+"${WORLDS[@]}"}; do echo "kept: $w"; done
  else
    for w in ${WORLDS[@]+"${WORLDS[@]}"}; do rm -rf "$w"; done
  fi
}
trap cleanup EXIT

# genv <cmd...> — run with nothing from the caller's environment but the harness wiring
genv_vars() {
  GENV=(PATH="$SHIMS:$SYS_PATH" HOME="$W/home" TMPDIR="$W/tmp" LANG=C LC_ALL=C
    GIT_CONFIG_GLOBAL="$W/gitconfig" GIT_CONFIG_NOSYSTEM=1 GIT_ALLOW_PROTOCOL=file
    GIT_TERMINAL_PROMPT=0 GH_CONFIG_DIR="$W/home/.config/gh" GH_PROMPT_DISABLED=1
    GIT_CEILING_DIRECTORIES="$(dirname "$W")"
    SHIM_STATE="$W/shim" SHIM_ORIGIN="$W/origin.git" SHIM_GH="$SHIMS/gh")
}
# from inside the world: no git config of the caller's checkout applies
genv() { (cd "$W" && exec env -i "${GENV[@]}" "$@"); }

new_world() { # new_world <name> — sets W
  W="$(mktemp -d "${TMPDIR:-/tmp}/greenlight-harness-$1.XXXXXX")"
  W="$(cd "$W" && pwd -P)"
  WORLDS+=("$W")
  safe_path "$W"
  genv_vars
  mkdir -p "$W/home" "$W/tmp" "$W/shim/prs" "$W/shim/checks" "$W/prompts" "$W/state" "$W/logs"
  : >"$W/shim/unknown.log"
  printf '[user]\n\tname = greenlight-harness\n\temail = harness@example.invalid\n[init]\n\tdefaultBranch = main\n' >"$W/gitconfig"
  genv git init -q --bare "$W/origin.git"
  genv git clone -q "$W/origin.git" "$W/repo" 2>/dev/null
  echo "synthetic fixture repo" >"$W/repo/README.md"
  genv git -C "$W/repo" add README.md
  genv git -C "$W/repo" commit -q -m "fixture: initial commit"
  genv git -C "$W/repo" push -q -u origin main 2>/dev/null
  printf '[{"name":"lint","status":"completed","conclusion":"success"},{"name":"test","status":"completed","conclusion":"success"}]\n' \
    >"$W/shim/checks/default.json"
  printf 'Synthetic task for the offline harness.\nTASK=SYNTH-1\n' >"$W/prompts/SYNTH-1.md"
  echo "SYNTH-1" >"$W/queue.txt"
  cat >"$W/test.env" <<EOF
REPO_DIR="$W/repo"
BASE_BRANCH=main
PROMPTS_DIR="$W/prompts"
STATE_DIR="$W/state"
LOGS_DIR="$W/logs"
SETTINGS_FILE="$ROOT/examples/claude-settings.example.json"
GH_BIN="$SHIMS/gh"
CLAUDE_BIN="$SHIMS/claude"
CHECKS_MODE=list
REQUIRED_CHECKS="lint,test"
BABYSIT_COMMAND='echo babysit >>"\$SHIM_STATE/babysit-calls.log"; echo DEFERRED_FINDINGS=0'
ORCA_ENABLED=0
POLL_INTERVAL=1
CHECKS_APPEAR_SLEEP_S=1
CHECKS_SETTLE_SLEEP_S=1
TASK_TIMEOUT_S=120
BABYSIT_TIMEOUT_S=60
EOF
}

start_runner() { # start_runner <out-file> — background runner; sets RPID
  # exec: $! must be the runner itself (a backgrounded function would leave a wrapper subshell)
  (cd "$W" && exec env -i "${GENV[@]}" "$RUNNER_BASH" "$ROOT/greenlight.sh" "$W/queue.txt" --env "$W/test.env") >"$1" 2>&1 &
  RPID=$!
}
wait_for() { # wait_for <seconds> <cmd...> — polls until cmd succeeds
  local deadline=$(( $(date +%s) + $1 )); shift
  until "$@" >/dev/null 2>&1; do
    [[ $(date +%s) -lt $deadline ]] || return 1
    sleep 0.2
  done
}
wait_exit() { # wait_exit <pid> → sets RC (bounded: after 60s kills the runner's whole process group)
  local i=0
  while kill -0 "$1" 2>/dev/null; do i=$((i + 1)); [[ $i -lt 300 ]] || kill -KILL -- -"$1" 2>/dev/null || true; sleep 0.2; done
  RC=0; wait "$1" || RC=$?
  [[ "$1" != "$RPID" ]] || RPID=""
}
phase_is() { [[ -f "$W/state/prs.txt" ]] && awk -F'\t' '$1=="SYNTH-1" {p=$3} END {exit p==ph ? 0 : 1}' ph="$1" "$W/state/prs.txt"; }
phases() { awk -F'\t' '$1=="SYNTH-1" {printf "%s ", $3}' "$W/state/prs.txt" 2>/dev/null; }
count() { [[ -f "$1" ]] && wc -l <"$1" | tr -d ' ' || echo 0; }
human_merge() { # human_merge <pr> — squash-merge into the origin, then mark the PR merged
  local f="$W/shim/prs/$1.json" head c
  head="$(jq -r .headRefName "$f")"
  genv git clone -q "$W/origin.git" "$W/human" 2>/dev/null
  genv git -C "$W/human" merge -q --squash "origin/$head" >/dev/null
  genv git -C "$W/human" commit -q -m "squash: PR #$1"
  genv git -C "$W/human" push -q origin main 2>/dev/null
  c="$(genv git -C "$W/human" rev-parse HEAD)"
  jq --arg c "$c" '.state = "MERGED" | .mergeCommit = {oid: $c}' "$f" >"$f.tmp" && mv "$f.tmp" "$f"
  MERGE_SHA="$c"
}

# ---------------------------------------------------------------- 1. isolation and fail-closed shims
echo "# isolation and fail-closed shims"
new_world isolation
require "HOME is the temporary one" genv sh -c '[ "$HOME" = "'"$W/home"'" ]'
require "no token variables reach the runner" genv sh -c '[ -z "${GH_TOKEN:-}${GITHUB_TOKEN:-}${ANTHROPIC_API_KEY:-}${CLAUDE_CODE_OAUTH_TOKEN:-}${OPENAI_API_KEY:-}" ]'
require "gh resolves to the shim" genv sh -c '[ "$(command -v gh)" = "'"$SHIMS/gh"'" ]'
require "claude resolves to the shim" genv sh -c '[ "$(command -v claude)" = "'"$SHIMS/claude"'" ]'
require "git refuses non-file transports" eval '! genv git ls-remote https://github.invalid/x/y.git'
rc=0; genv gh pr merge 1 2>/dev/null || rc=$?
check "gh pr merge is refused (exit 97)" test "$rc" -eq 97
rc=0; genv gh api -X PUT repos/synthetic/fixture/pulls/1/merge 2>/dev/null || rc=$?
check "gh api merge form is refused (exit 97)" test "$rc" -eq 97
rc=0; genv claude -p --dangerously-skip-permissions </dev/null 2>/dev/null || rc=$?
check "claude with an unexpected argv is refused (exit 97)" test "$rc" -eq 97
rc=0; env -i PATH="$SYS_PATH" "$SHIMS/gh" auth status 2>/dev/null || rc=$?
check "gh shim without SHIM_STATE refuses (exit 97)" test "$rc" -eq 97
rc=0; genv gh repo view --json 2>/dev/null || rc=$?
check "gh flag without its value is refused (exit 97)" test "$rc" -eq 97
check "refused calls were logged" test "$(count "$W/shim/unknown.log")" -eq 4

# ---------------------------------------------------------------- 2. full legacy flow
echo "# legacy flow: opened → gated → babysat → (human merge) → merged"
new_world e2e
start_runner "$W/run.out"
if wait_for 60 phase_is babysat && wait_for 20 grep -q 'waiting for MANUAL MERGE' "$W/logs/runner.log"; then
  human_merge 1
fi
wait_exit "$RPID"
check "runner exits 0" test "$RC" -eq 0
check "phases recorded in order" test "$(phases)" = "opened gated babysat merged "
check "task recorded in done.txt" grep -qx SYNTH-1 "$W/state/done.txt"
check "merged phase carries the merge commit" phase_is merged
check "merge commit is on the local base branch" genv git -C "$W/repo" merge-base --is-ancestor "${MERGE_SHA:-x}" main
check "local main equals origin main" test "$(genv git -C "$W/repo" rev-parse main)" = "$(genv git --git-dir="$W/origin.git" rev-parse main)"
check "one task session" test "$(count "$W/shim/claude-calls.log")" -eq 1
check "one babysit" test "$(count "$W/shim/babysit-calls.log")" -eq 1
check "gate validated by name on the sha" grep -q 'CI gate OK: 2/2 required checks success' "$W/logs/runner.log"
check "pidfile removed at exit" test ! -e "$W/state/runner.pid"
check "no call left the shims" test "$(count "$W/shim/unknown.log")" -eq 0
check "working tree clean" test -z "$(genv git -C "$W/repo" status --porcelain)"

# ---------------------------------------------------------------- 3. resume after SIGTERM
echo "# resume: SIGTERM while waiting for the merge, rerun, no repeated work"
new_world resume
start_runner "$W/run1.out"
wait_for 60 phase_is babysat && wait_for 20 grep -q 'waiting for MANUAL MERGE' "$W/logs/runner.log" || true
kill -TERM "$RPID" 2>/dev/null || true
wait_exit "$RPID"
check "first run stops with 130 on SIGTERM" test "$RC" -eq 130
check "pidfile removed by the trap" test ! -e "$W/state/runner.pid"
check "state still at babysat" phase_is babysat
start_runner "$W/run2.out"
# the rerun is waiting again once the handover line appears a second time
if wait_for 60 sh -c '[ "$(grep -c "waiting for MANUAL MERGE" "$1")" -ge 2 ]' _ "$W/logs/runner.log"; then
  human_merge 1
fi
check "rerun resumed from the recorded phase" grep -q 'resuming: PR #1 recorded (phase=babysat' "$W/logs/runner.log"
wait_exit "$RPID"
check "second run exits 0" test "$RC" -eq 0
check "task session not repeated" test "$(count "$W/shim/claude-calls.log")" -eq 1
check "babysit not repeated" test "$(count "$W/shim/babysit-calls.log")" -eq 1
check "single PR created" test "$(cat "$W/shim/next-pr")" -eq 2
check "task recorded in done.txt" grep -qx SYNTH-1 "$W/state/done.txt"
check "no call left the shims" test "$(count "$W/shim/unknown.log")" -eq 0

# ---------------------------------------------------------------- 4. red CI stops the queue
echo "# red CI: a failed required check stops before the handover"
new_world red
printf '[{"name":"lint","status":"completed","conclusion":"success"},{"name":"test","status":"completed","conclusion":"failure"}]\n' \
  >"$W/shim/checks/default.json"
start_runner "$W/run.out"
wait_exit "$RPID"
check "runner exits non-zero" test "$RC" -ne 0
check "failure named at the CI gate" grep -q 'CI red on PR #1' "$W/run.out"
check "state stops at opened" test "$(phases)" = "opened "
check "no babysit, no handover" test "$(count "$W/shim/babysit-calls.log")" -eq 0
check "task not marked done" test ! -s "$W/state/done.txt"
check "no call left the shims" test "$(count "$W/shim/unknown.log")" -eq 0

echo "legacy-e2e: $pass passed, $fail failed"
[[ $fail -eq 0 ]]
