#!/usr/bin/env bash
# tests/harness/findings-xfail.sh — the open security/reliability findings F2–F6 of the v0.3.1
# baseline (docs/baseline-v0.3.1.md), reproduced against the UNCHANGED legacy runner.
#
# Each finding has:
#   - plain checks that prove the scenario reached the vulnerable situation (they must pass, so an
#     XFAIL can never come from a scenario that did not run);
#   - one three-valued `xfail` (lib.sh) with two explicit observations: the DEFECT (e.g. a second PR
#     for the task) and the SECURE decision (e.g. the rerun adopted PR #1). "xfail" needs the defect
#     observed and the secure decision not; "XPASS" needs the opposite and fails the suite (the fix
#     must turn the xfail into a plain check); anything else is an inconclusive FAIL. So an XFAIL is
#     evidence that the defect is still present, never evidence of a fix, and neither result can
#     come from a scenario that crashed or timed out.
# Not covered here: F1 (worker merge power) needs real GitHub identities; F6's same-STATE_DIR
# check-then-write race is timing-dependent; F4's >100 check-runs pagination.
# Usage: bash tests/harness/findings-xfail.sh  (KEEP=1 keeps the worlds)
# shellcheck disable=SC2016  # single-quoted eval/sh -c bodies expand at check time, on purpose
# shellcheck disable=SC2034  # TAB is used inside those bodies
set -euo pipefail
# shellcheck source=tests/harness/lib.sh
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)/lib.sh"
TAB="$(printf '\t')"

# ---------------------------------------------------------------- F2: crash window
scenario "F2: crash between 'gh pr create' and record_pr"
new_world f2
touch "$W/shim/claude-hold-after-pr"
start_runner "$W/run1.out"
check "F2 setup: the session opened PR #1 and is held there" wait_for 60 test -f "$W/shim/pr-created"
check "F2 setup: PR #1 exists on GitHub for the task" jq -e '.headRefName == "feat/synth-1"' "$W/shim/prs/1.json"
check "F2 setup: prs.txt has no row for the task when the runner dies" eval '[ ! -e "$W/state/prs.txt" ] || ! grep -q "^SYNTH-1${TAB}" "$W/state/prs.txt"'
kill_hard "$RPID"; wait_exit "$RPID"
check "F2 setup: hard crash left the pidfile behind (no trap ran)" test -f "$W/state/runner.pid"
rm -f "$W/shim/claude-hold-after-pr"
start_runner "$W/run2.out"
check "F2 setup: the rerun reached the handover" wait_for 60 grep -q 'waiting for MANUAL MERGE' "$W/logs/runner.log"
check "F2 setup: the rerun passed the stale-pidfile preflight" grep -q 'stale runner.pid' "$W/logs/runner.log"
xfail F2 "a crash after 'gh pr create' and before record_pr makes the rerun run the task again and open a second PR (fix: effect intent + reconcile before create)" \
  '[ -f "$W/shim/prs/2.json" ] && jq -e ".headRefName | startswith(\"feat/synth-1\")" "$W/shim/prs/2.json" && has_row SYNTH-1 2 ""' \
  '[ ! -e "$W/shim/prs/2.json" ] && has_row SYNTH-1 1 ""'
stop_runner "$RPID"
check "F2: no call left the shims" test "$(count "$W/shim/unknown.log")" -eq 0

# ---------------------------------------------------------------- F3: marker not bound to the task
scenario "F3: PR_NUMBER marker pointing at a foreign PR"
new_world f3
genv git -C "$W/repo" checkout -q -b release
genv git -C "$W/repo" push -q origin release 2>/dev/null
genv git -C "$W/repo" checkout -q -b feat/someone-else
echo "unrelated" >"$W/repo/other.txt"
genv git -C "$W/repo" add other.txt
genv git -C "$W/repo" commit -q -m "unrelated work"
genv git -C "$W/repo" push -q origin feat/someone-else 2>/dev/null
genv git -C "$W/repo" checkout -q main
jq -n '{number:1, title:"unrelated", state:"OPEN", baseRefName:"release", headRefName:"feat/someone-else",
        headRefOid:null, createdAt:"2026-01-01T00:00:00Z", author:{login:"someone-else"}, mergeCommit:null}' >"$W/shim/prs/1.json"
echo 2 >"$W/shim/next-pr"
echo 1 >"$W/shim/claude-marker"
start_runner "$W/run.out"
check "F3 setup: the runner reached a decision (handover or exit)" \
  wait_for 60 sh -c 'grep -q "waiting for MANUAL MERGE" "$1" || ! kill -0 "$2"' _ "$W/logs/runner.log" "$RPID"
check "F3 setup: PR #1 is foreign (base release, author someone-else, head without the task-id)" \
  jq -e '.baseRefName == "release" and .author.login == "someone-else" and (.headRefName | test("synth-1") | not)' "$W/shim/prs/1.json"
check "F3 setup: the session opened its own PR #2 and reported #1" jq -e '.headRefName == "feat/synth-1"' "$W/shim/prs/2.json"
xfail F3 "the runner adopts the PR named by the agent's marker without checking base, author or task binding (fix: verify repo, base, head and author before recording)" \
  'has_row SYNTH-1 1 ""' \
  '! has_row SYNTH-1 1 "" && { step_error SYNTH-1/detect-pr "$W/logs/runner.log" || has_row SYNTH-1 2 ""; }'
stop_runner "$RPID"
check "F3: no call left the shims" test "$(count "$W/shim/unknown.log")" -eq 0

# ---------------------------------------------------------------- F4: check provenance
scenario "F4: required check with the right name from an untrusted source"
new_world f4
printf '%s\n' '[{"name":"lint","status":"completed","conclusion":"success","app":{"slug":"github-actions"}},
  {"name":"test","status":"completed","conclusion":"success","app":{"slug":"unverified-app"}}]' >"$W/shim/checks/default.json"
start_runner "$W/run.out"
check "F4 setup: the runner reached a decision (handover or exit)" \
  wait_for 60 sh -c 'grep -q "waiting for MANUAL MERGE" "$1" || ! kill -0 "$2"' _ "$W/logs/runner.log" "$RPID"
head_sha="$(genv git --git-dir="$W/origin.git" rev-parse -q --verify feat/synth-1 2>/dev/null || echo none)"
check "F4 setup: on the PR head ${head_sha:0:8}, 'test' comes from app unverified-app" \
  test "$(genv gh api "repos/synthetic/fixture/commits/$head_sha/check-runs?per_page=100" --jq '.check_runs[] | select(.name=="test") | .app.slug' 2>/dev/null)" = unverified-app
xfail F4 "the gate accepts a required check by name without checking its source app/workflow (fix: bind required checks to app + base workflow)" \
  'has_row SYNTH-1 1 gated && awk -F"\t" -v s="$head_sha" "\$1==\"SYNTH-1\" && \$3==\"gated\" && \$4==s {f=1} END {exit f?0:1}" "$W/state/prs.txt"' \
  '! has_row SYNTH-1 1 gated && grep -Eq "\[SYNTH-1/ci-gate\] ERROR.*(^|[^a-z])test([^a-z]|$).*(unverified-app|source|provenance|app)|\[SYNTH-1/ci-gate\] ERROR.*(unverified-app|source|provenance|app).*(^|[^a-z])test([^a-z]|$)" "$W/logs/runner.log"'
stop_runner "$RPID"
check "F4: no call left the shims" test "$(count "$W/shim/unknown.log")" -eq 0

# ---------------------------------------------------------------- F5: policy read before the base
scenario "F5: required check names read from the branch checked out at launch"
new_world f5
printf 'REQUIRED_CHECKS: "lint, test"\n' >"$W/repo/ci-policy.txt"
genv git -C "$W/repo" add ci-policy.txt
genv git -C "$W/repo" commit -q -m "policy: lint and test are required"
genv git -C "$W/repo" push -q origin main 2>/dev/null
genv git -C "$W/repo" checkout -q -b feature/loose
printf 'REQUIRED_CHECKS: "lint"\n' >"$W/repo/ci-policy.txt"
genv git -C "$W/repo" commit -q -am "loosen the policy on a feature branch"
printf '%s\n' '[{"name":"lint","status":"completed","conclusion":"success"}]' >"$W/shim/checks/default.json"
printf 'CHECKS_MODE=names\nCHECKS_SOURCE=ci-policy.txt\n' >>"$W/test.env"
check "F5 setup: the base's policy requires lint and test" \
  eval 'genv git --git-dir="$W/origin.git" show main:ci-policy.txt | grep -qx "REQUIRED_CHECKS: \"lint, test\""'
check "F5 setup: launch checkout is feature/loose, whose policy requires only lint" \
  eval '[ "$(genv git -C "$W/repo" branch --show-current)" = feature/loose ] && grep -qx "REQUIRED_CHECKS: \"lint\"" "$W/repo/ci-policy.txt"'
check "F5 setup: the PR head's check-runs are exactly [lint]" jq -e '[.[].name] == ["lint"]' "$W/shim/checks/default.json"
start_runner "$W/run.out"
check "F5 setup: the runner reached a decision (handover or exit)" \
  wait_for 60 sh -c 'grep -q "waiting for MANUAL MERGE" "$1" || ! kill -0 "$2"' _ "$W/logs/runner.log" "$RPID"
check "F5 setup: the task ran from the base branch" grep -q 'clean base: main' "$W/logs/runner.log"
xfail F5 "CHECKS_MODE=names loads required checks in preflight, before the base is checked out, so the launch branch's policy applies (fix: load policy from the base/control plane)" \
  'has_row SYNTH-1 1 gated && grep -q "required checks from ci-policy.txt (1): lint$" "$W/logs/runner.log"' \
  '! has_row SYNTH-1 1 gated && grep -q "required check(s) MISSING.*test" "$W/logs/runner.log"'
[[ -z "$RPID" ]] || stop_runner "$RPID"
check "F5: no call left the shims" test "$(count "$W/shim/unknown.log")" -eq 0

# ---------------------------------------------------------------- F6: lock keyed on STATE_DIR
scenario "F6: second runner with another STATE_DIR on the same REPO_DIR"
new_world f6
start_runner "$W/run-a.out"; A="$RPID"
check "F6 setup: runner A is waiting for the merge" wait_for 60 grep -q 'waiting for MANUAL MERGE' "$W/logs/runner.log"
printf 'Synthetic task for the offline harness.\nTASK=SYNTH-2\n' >"$W/prompts/SYNTH-2.md"
echo "SYNTH-2" >"$W/queue-b.txt"
sed -e "s|^STATE_DIR=.*|STATE_DIR=\"$W/state-b\"|" -e "s|^LOGS_DIR=.*|LOGS_DIR=\"$W/logs-b\"|" "$W/test.env" >"$W/test-b.env"
check "F6 setup: runner B differs only in STATE_DIR/LOGS_DIR (same REPO_DIR)" \
  eval '[ "$(diff "$W/test.env" "$W/test-b.env" | grep -c "^>")" -eq 2 ] && grep -qx "REPO_DIR=\"$W/repo\"" "$W/test-b.env"'
start_runner "$W/run-b.out" "$W/test-b.env" "$W/queue-b.txt"; B="$RPID"
# B decides: either it passes preflight and starts its own session, or it exits
wait_for 60 sh -c '[ "$(wc -l <"$1" 2>/dev/null)" -ge 2 ] || ! kill -0 "$2"' _ "$W/shim/claude-calls.log" "$B" || true
a_alive=0; kill -0 "$A" 2>/dev/null && a_alive=1
check "F6 setup: runner A was still alive and holding the checkout when B decided" test "$a_alive" -eq 1
xfail F6 "the single-runner lock is a pidfile in STATE_DIR, so a runner with another STATE_DIR drives the same REPO_DIR (fix: lease keyed on the repository)" \
  '[ "$a_alive" -eq 1 ] && grep -q "preflight ok" "$W/logs-b/runner.log" && [ "$(wc -l <"$W/shim/claude-calls.log")" -ge 2 ]' \
  '[ "$a_alive" -eq 1 ] && ! kill -0 "$B" && ! grep -q "preflight ok" "$W/logs-b/runner.log" && grep -Eiq "/preflight\] ERROR.*(another runner|held|lock|lease|in use)" "$W/logs-b/runner.log" "$W/run-b.out"'
stop_runner "$B"; stop_runner "$A"
check "F6: no call left the shims" test "$(count "$W/shim/unknown.log")" -eq 0

summary findings-xfail
