#!/usr/bin/env bash
# tests/harness/legacy-e2e.sh — offline end-to-end of the legacy runner, greenlight.sh unchanged.
#
# Scenarios: isolation and fail-closed shims, the full legacy flow with a simulated human merge,
# resume after SIGTERM, and a red CI stop. No network, no credentials, no operator files.
# Usage: bash tests/harness/legacy-e2e.sh  (KEEP=1 keeps the worlds)
# shellcheck disable=SC2016  # single-quoted sh -c bodies expand inside the isolated env, on purpose
set -euo pipefail
# shellcheck source=tests/harness/lib.sh
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)/lib.sh"

# ---------------------------------------------------------------- 1. isolation and fail-closed shims
echo "# isolation and fail-closed shims"
new_world isolation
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

summary legacy-e2e
