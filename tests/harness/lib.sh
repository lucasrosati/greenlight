#!/usr/bin/env bash
# tests/harness/lib.sh — shared world, isolation and assertion helpers for the offline harness.
# Sourced by legacy-e2e.sh and findings-xfail.sh; not run on its own.
#
# A world is a throwaway directory under $TMPDIR: a bare git origin, a clone as REPO_DIR, a
# synthetic prompt and queue. The runner runs under `env -i` with a temporary HOME, no tokens, git
# restricted to file:// and the fail-closed shims (tests/harness/shims) first in PATH.
# shellcheck disable=SC2016  # single-quoted sh -c bodies expand inside the isolated env, on purpose
# shellcheck disable=SC2034  # counters and RC are read by the sourcing script
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"   # tests/harness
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

room() { # asked at the start, and before each world
  [[ "$(df -Pk "${TMPDIR:-/tmp}" | awk 'NR == 2 { print $4 }')" -gt 6291456 ]] || { echo "not enough room on the disk for the harness: 6 GiB have to be free" >&2; exit 2; }
}
room
ulimit -c 0; ulimit -f 65536   # no file of a scenario gets larger than 64 MiB (KiB blocks), whatever is wrong with it (docs/testing.md)
pass=0; fail=0; xfailed=0; RPID=""; RPIDS=(); WORLDS=(); GENV=()
ok()  { echo "ok   - $1"; pass=$((pass + 1)); }
nok() { echo "FAIL - $1"; fail=$((fail + 1)); }
check() { local d="$1"; shift; if "$@" >/dev/null 2>&1; then ok "$d"; else nok "$d"; fi; }
require() { check "$@"; [[ $fail -eq 0 ]] || { echo "isolation precondition failed — aborting before anything runs" >&2; exit 1; }; }
# xfail <finding> <reason> <defect-observed-cmd> <secure-observed-cmd> — three-valued, never by absence:
#   defect observed, secure not  → "xfail": the defect is still present (an open defect, never a fix)
#   secure observed, defect not  → "XPASS": counts as a failure; the fix must turn this into a check
#   neither or both              → FAIL (inconclusive): the scenario did not reach a decision
# Each cmd is a string run with eval, so it can use the scenario's variables.
scenario() { echo "# $1"; SCENARIO_FAIL0=$fail; }   # marks where a scenario's setup checks start
SCENARIO_FAIL0=0
xfail() {
  local id="$1" why="$2" defect=0 secure=0
  if [[ $fail -gt $SCENARIO_FAIL0 ]]; then   # a setup check failed: no decision can be trusted
    echo "FAIL - $id: inconclusive (a setup check of this scenario failed; neither xfail nor XPASS is evaluated)"
    fail=$((fail + 1)); return 0
  fi
  eval "$3" >/dev/null 2>&1 && defect=1
  eval "$4" >/dev/null 2>&1 && secure=1
  if [[ $defect -eq 1 && $secure -eq 0 ]]; then
    echo "xfail - $id: $why"
    xfailed=$((xfailed + 1))
  elif [[ $secure -eq 1 && $defect -eq 0 ]]; then
    echo "XPASS - $id: secure behavior observed — the defect may be fixed: replace this xfail with a check (reason was: $why)"
    fail=$((fail + 1))
  else
    echo "FAIL - $id: inconclusive (defect observed=$defect, secure observed=$secure): the scenario did not reach a decision"
    fail=$((fail + 1))
  fi
}
summary() { # summary <suite> — exit status: 0 only without FAIL or XPASS
  echo "$1: $pass passed, $fail failed, $xfailed expected failures (open defects, not fixes)"
  [[ $fail -eq 0 ]]
}
cleanup() {
  local w p
  for p in ${RPIDS[@]+"${RPIDS[@]}"}; do kill -KILL -- -"$p" 2>/dev/null || kill -KILL "$p" 2>/dev/null || true; done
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
  room
  W="$(mktemp -d "${TMPDIR:-/tmp}/greenlight-harness-$1.XXXXXX")"
  W="$(cd "$W" && pwd -P)"
  WORLDS+=("$W")
  safe_path "$W"
  genv_vars
  mkdir -p "$W/home" "$W/tmp" "$W/shim/prs" "$W/shim/checks" "$W/prompts" "$W/state" "$W/logs"
  : >"$W/shim/unknown.log"
  printf '[user]\n\tname = greenlight-harness\n\temail = harness@example.invalid\n[init]\n\tdefaultBranch = main\n' >"$W/gitconfig"
  # before the first git or runner call of the suite: prove the world is isolated, or abort
  if [[ $ISOLATION_CHECKED -eq 0 ]]; then echo "# isolation"; require_isolation; ISOLATION_CHECKED=1; fi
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

start_runner() { # start_runner <out-file> [env-file] [queue] — background runner; sets RPID
  # exec: $! must be the runner itself (a backgrounded function would leave a wrapper subshell)
  # env -i first (nothing from the caller reaches perl), then perl makes the runner lead its own
  # process group (same pid) and restores SIGINT, which bash ignores for asynchronous commands
  (cd "$W" && exec env -i "${GENV[@]}" perl -e '$SIG{INT} = "DEFAULT"; setpgrp(0, 0); exec @ARGV or die "exec: $!"' \
     "$RUNNER_BASH" "$ROOT/greenlight.sh" "${3:-$W/queue.txt}" --env "${2:-$W/test.env}") >"$1" 2>&1 &
  RPID=$!; RPIDS+=("$RPID")
  # the runner must lead its own process group before the scenario goes on (or have already exited)
  if ! wait_for 5 sh -c '[ "$(ps -o pgid= -p "$1" | tr -d " ")" = "$1" ] || ! kill -0 "$1"' _ "$RPID"; then
    nok "runner $RPID did not become a process-group leader; killing it"
    kill -KILL "$RPID" 2>/dev/null || true
  fi
}
kill_hard() { # kill_hard <pid> — simulated crash/OOM of the runner's process group: no trap runs.
  # The shell reports a signal-killed child when it reaps it; reap it here with stderr muted so the
  # expected "Killed: 9" notice does not look like a failure in the logs.
  exec 3>&2 2>/dev/null
  kill -KILL -- -"$1" || kill -KILL "$1" || true
  wait "$1" || true
  exec 2>&3 3>&-
}
wait_for() { # wait_for <seconds> <cmd...> — polls until cmd succeeds
  local deadline=$(( $(date +%s) + $1 )); shift
  until "$@" >/dev/null 2>&1; do
    [[ $(date +%s) -lt $deadline ]] || return 1; room; :
    sleep 0.2
  done
}
wait_exit() { # wait_exit <pid> → sets RC (bounded: after 60s kills the runner's whole process group)
  local i=0
  while kill -0 "$1" 2>/dev/null; do i=$((i + 1)); room; [[ $i -lt 300 ]] || kill -KILL -- -"$1" 2>/dev/null || true; sleep 0.2; done
  RC=0; wait "$1" 2>/dev/null || RC=$?
  kill -KILL -- -"$1" 2>/dev/null || true   # descendants left in the leader's group
  [[ "$1" != "$RPID" ]] || RPID=""
  local p keep=()
  for p in ${RPIDS[@]+"${RPIDS[@]}"}; do [[ "$p" == "$1" ]] || keep+=("$p"); done
  RPIDS=(${keep[@]+"${keep[@]}"})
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

require_isolation() { # the world the runner sees: aborts the suite if any of these fails
  require "HOME is the temporary one" genv sh -c '[ "$HOME" = "'"$W/home"'" ]'
  require "no token variables reach the runner" genv sh -c '[ -z "${GH_TOKEN:-}${GITHUB_TOKEN:-}${ANTHROPIC_API_KEY:-}${CLAUDE_CODE_OAUTH_TOKEN:-}${OPENAI_API_KEY:-}" ]'
  require "gh resolves to the shim" genv sh -c '[ "$(command -v gh)" = "'"$SHIMS/gh"'" ]'
  require "claude resolves to the shim" genv sh -c '[ "$(command -v claude)" = "'"$SHIMS/claude"'" ]'
  # the refusal must be git's protocol check (before any connection), not a DNS failure
  require "git refuses non-file transports (protocol check, before any connection)" transport_refused
}
transport_refused() {
  local out; out="$(genv git ls-remote https://github.invalid/x/y.git 2>&1 || true)"
  [[ "$out" == *"transport 'https' not allowed"* ]]
}
ISOLATION_CHECKED=0
recorded_pr_of() { awk -F'\t' -v t="$1" '$1==t {p=$2} END {print p}' "$W/state/prs.txt" 2>/dev/null; }
has_row() { [[ -f "$W/state/prs.txt" ]] && awk -F'\t' -v t="$1" -v pr="$2" -v ph="$3" '$1==t && $2==pr && (ph=="" || $3==ph) {f=1} END {exit f ? 0 : 1}' "$W/state/prs.txt"; }
step_error() { grep -q "\[$1\] ERROR" "$2" 2>/dev/null; }   # step_error <task/step> <log>
stop_runner() { kill_hard "$1"; wait_exit "$1"; }   # end a scenario's runner (the scenario asserts nothing after it)
