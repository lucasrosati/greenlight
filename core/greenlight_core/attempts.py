"""The sessions of a provider that a run made: what each was allowed, how it ended and what it used (B3; spec v1 §5, §10, §11; docs/providers.md).

An attempt is written down before it starts, and its end when nothing that it started is alive. Both are only added. The provider is the one of the project's
configuration, which the claim names by its hash. When that one cannot be used there is no attempt: no other provider takes its place.

No command uses this yet: nothing is eligible, and no host has a worker (providers.workers()).
"""
from __future__ import annotations

import contextlib
import decimal
import hashlib
import os
import shlex
import subprocess
import time

from . import approvals, executables, ids, leases, providers, registry, statefiles, strictjson, supervisor, worktrees

BEAT = leases.SECONDS / 4  # between two signs of the holder
LOOK = 1  # seconds between two looks at the supervisor
BYTES = 64 << 20  # the most that a session may print
_MEASURES = {"tokens": lambda u: None if u["quality"] == "unknown" else u["input_tokens"] + u["output_tokens"],
             "cents": lambda u: None if u["cost_quality"] == "unknown" else int((decimal.Decimal(str(u["cost_usd"])) * 100).to_integral_value(decimal.ROUND_CEILING))}


class Deferred(registry.RegistryError):
    """The host has no room for a session now (LOAD_CHECK). Nothing was started or written; it can be asked again."""


class Exhausted(registry.RegistryError):
    """The attempts, or the budget, that the configuration allows are used up."""


# ------------------------------------------------------------------------------------------ the ledger
def _made(conn, where, *args) -> list[dict]:
    """Attempts, oldest first, each with its `end` or None. Only if those of each run tell one story."""
    found = conn.execute("SELECT a.*, e.outcome, e.result_json, e.recorded_at AS ended_at FROM attempts a JOIN claims c USING (run_id, project_id) LEFT JOIN attempt_ends e USING (run_id, number) "
                         f"WHERE {where} ORDER BY a.seq", args)
    names, out, last = [c[0] for c in found.description], [], {}
    for row in found.fetchall():
        a = dict(zip(names, row))
        outcome, result, at = (a.pop(k) for k in ("outcome", "result_json", "ended_at"))
        before = last.get(a["run_id"])
        if a["number"] != (before["number"] + 1 if before else 1) or before and before["end"] is None:
            raise registry.InconsistentRecord(f"the attempts of {a['run_id']} do not follow from each other")
        a["end"] = outcome and {"outcome": outcome, "recorded_at": at, **strictjson.loads(result)}
        last[a["run_id"]] = a
        out.append(a)
    return out


def of(conn, run_id) -> list[dict]:
    return _made(conn, "a.run_id = ?", run_id)


# ------------------------------------------------------------------------------------------ what it may use
def _used(a, measure) -> int | None:
    """What an attempt used. When that is not known, all that it was allowed to; None if that had no limit."""
    known = a["end"] and _MEASURES[measure](a["end"]["usage"])
    return a[measure] if known is None else known


def _allowed(limits, provider, run_id, made) -> dict:
    """What the next attempt may use, after those that were `made` under this approval of the ticket."""
    if len(made) >= limits["max_attempts"]:
        raise Exhausted(f"{len(made)} attempts were made under this approval of the ticket, and {limits['max_attempts']} are allowed")
    out = {"timeout_s": limits["task_timeout_s"], "tokens": None, "cents": None}
    for scope, amounts in limits.get("budget", {}).get(provider, {}).items():
        before = [a for a in made if a["provider"] == provider and scope != "attempt" and (scope == "ticket" or a["run_id"] == run_id)]
        for measure, most in amounts.items():
            if measure not in providers.ADAPTERS[provider].reports:
                raise registry.RegistryError(f"the configuration has a budget of {measure} for {provider}, which does not say how many it uses: the budget could not be kept")
            used = [_used(a, measure) for a in before]
            if None in used:
                raise Exhausted(f"what an earlier attempt used is not known, so nothing says that the budget of the {scope} has {measure} left")
            if sum(used) >= most:
                raise Exhausted(f"the budget of the {scope} is used up: {sum(used)} of {most} {measure}")
            out[measure] = min(most - sum(used), out[measure] or most)
    return out


def _room(env):
    """LOAD_CHECK of the operator (spec §11): a program by its absolute path, and its arguments. Any answer but 0 defers."""
    said = env.get("LOAD_CHECK", "")
    if not said.strip():
        return
    try:
        argv = shlex.split(said)
        executables.given("LOAD_CHECK", argv[0])
    except ValueError:
        raise executables.ProgramError("LOAD_CHECK is not a command") from None
    try:
        rc = executables.run_given("LOAD_CHECK", argv, env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60).returncode
    except subprocess.TimeoutExpired:
        raise Deferred("LOAD_CHECK gave no answer; nothing was started") from None
    if rc != 0:
        raise Deferred(f"LOAD_CHECK says that this is not the moment (exit {rc}); nothing was started")


# ------------------------------------------------------------------------------------------ a session
def _place(h, run_id):
    return h.store.path.parent / "artifacts" / h.project_id / run_id


def attempt(h, run_id, number, prompt, env) -> tuple[str, dict]:
    """("ended", the attempt), or ("unchanged", the attempt) when this number was made before, however it ended. Waits until it is over.

    The caller says which one it is, counting from 1, and repeats that when it does not know whether it was made.
    """
    run, prompt_hash = h.run(run_id), "sha256:" + hashlib.sha256(prompt.encode()).hexdigest()
    settle(h, run_id, env)
    made = of(h.store.db, run_id)
    if 0 < number <= len(made):
        if made[number - 1]["prompt_hash"] != prompt_hash:
            raise registry.Conflict(f"attempt {number} of {run_id} had another prompt")
        return "unchanged", made[number - 1]
    if number != len(made) + 1:
        raise ValueError(f"the next attempt of {run_id} is number {len(made) + 1}")
    with worktrees.opened(h, run_id, env) as where:
        return "ended", _session(h, run, number, prompt, prompt_hash, where, env)


def _session(h, run, number, prompt, prompt_hash, where, env) -> dict:
    """The attempt itself, in the directory that is open as `where`."""
    run_id, rec = run["run_id"], h.store.get(h.project_id)
    if (rec["config"]["effective_config_hash"], rec["policy"]["policy_hash"]) != (run["effective_config_hash"], run["policy_hash"]):
        raise registry.RegistryError("the configuration is not the one of the claim")
    provider = rec["agents"]["implementer"]
    worker = providers.workers().get(provider)
    if worker is None:
        raise registry.RegistryError(f"this host has no worker for {provider}, the provider of this project; the owner has to set it up (spec §17). No other one is used")
    program = executables.given(provider, worker.program)
    allowed = _allowed(rec["limits"], provider, run_id, _made(h.store.db, "a.project_id = ? AND c.ticket_approval = ?", h.project_id, run["ticket_approval"]))
    _room(env)
    files = _place(h, run_id)
    for d in (files.parent.parent, files.parent, files):
        statefiles.directory(d)
    commit = h.go_on(run_id)  # right before it: a session is an effect
    with h._tx():
        h.at_work(run_id)
        h.store.db.execute("INSERT INTO attempts VALUES (NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", (run_id, number, h.project_id, provider, prompt_hash, commit, *allowed.values(), ids.now()))
    try:
        _supervise(h, run_id, {"files": str(files / str(number)), "mark": f"{run_id}.{number}", "argv": [program, *providers.ADAPTERS[provider].argv(allowed)], "env": worker.env, "where": where, "prompt": prompt,
                               "timeout_s": allowed["timeout_s"], "grace": supervisor.GRACE, "bytes": BYTES})
    finally:
        done = settle(h, run_id, env)
    return done


def _supervise(h, run_id, job):
    """Start the supervisor, and give signs for as long as it is there. Whatever goes wrong here ends the session."""
    s = executables.start(supervisor.command(), {}, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd="/", pass_fds=(h.lock, job["where"]), start_new_session=True)
    try:
        with contextlib.suppress(BrokenPipeError):  # it is gone, and settle() sees that
            s.stdin.write(strictjson.dumps(job).encode() + b"\n")
            s.stdin.flush()
        beat = time.monotonic() + BEAT
        while True:
            with contextlib.suppress(subprocess.TimeoutExpired):
                s.wait(LOOK)
                return
            if time.monotonic() >= beat:
                h.beat(run_id)
                beat = time.monotonic() + BEAT
    finally:
        with contextlib.suppress(BrokenPipeError):
            s.stdin.close()  # the supervisor takes this for the end of Greenlight
        s.wait()


def settle(h, run_id, env) -> dict | None:
    """Write down how the last attempt of a run ended, if that is not known yet. Refused while something that it started is alive. Returns the last attempt."""
    run, made = h.run(run_id), of(h.store.db, run_id)
    if not made or made[-1]["end"]:
        return made[-1] if made else None
    h.quiet(run_id)
    outcome, result = _end(h, run, made[-1], env)
    with h._tx():
        h.store.db.execute("INSERT INTO attempt_ends VALUES (NULL, ?, ?, ?, ?, ?)", (run_id, made[-1]["number"], outcome, strictjson.dumps(result), ids.now()))
    return of(h.store.db, run_id)[-1]


def _end(h, run, a, env) -> tuple[str, dict]:
    """(its outcome, everything else there is to know). It is only "done" if everybody who can tell says so."""
    files, provider = _place(h, run["run_id"]) / str(a["number"]), a["provider"]
    end = said = work = None
    unreadable = OSError, statefiles.StateError, LookupError, TypeError, ValueError, AttributeError
    with contextlib.suppress(*unreadable):  # nobody saw it end
        end = strictjson.loads(statefiles.read(files.with_name(f"{files.name}.end")).decode())
        end = end if approvals.fits(end, {"why": str, "exit": int, "duration_ms": int, "stopped": int}) else None
    printed = {}
    for x in ("out", "err"):
        with contextlib.suppress(OSError, statefiles.StateError), os.fdopen(statefiles.open_checked(files.with_name(f"{files.name}.{x}"), os.O_RDONLY), "rb") as f:  # what cannot be read is not known
            printed[x] = "sha256:" + hashlib.file_digest(f, "sha256").hexdigest()
            if x == "out" and f.tell() <= BYTES:
                f.seek(0)
                with contextlib.suppress(*unreadable):
                    said = providers.ADAPTERS[provider].read(f.read().decode())
    why = end and end["why"]
    if why == "exited":
        outcome, reason = (said.outcome, said.reason) if said else ("failed", "what it printed is not an answer")
        if end["exit"] != 0 and outcome == "done":
            outcome, reason = "failed", f"it ended with {end['exit']}"
    else:
        outcome, reason = {"timed-out": ("timed-out", "its time was over"), "printed-too-much": ("failed", "it printed too much"), "not-written-down": ("interrupted", "what it started could not be written down")}.get(why, ("interrupted", "it was stopped" if end else "nobody saw it end"))
    used = said.usage if said else providers.usage(provider)
    counts = {m: count(used) for m, count in _MEASURES.items() if a[m] is not None}
    over = [m for m, n in counts.items() if n is not None and n > a[m]]
    if over and outcome == "done":
        outcome, reason = "over-budget", f"it used more {' and '.join(over)} than it was allowed"
    if None in counts.values() and outcome == "done":
        outcome, reason = "failed", "it had a budget, and does not say what it used"
    try:
        work = worktrees.look(h, run, env)
    except worktrees.WorktreeError as e:
        outcome, reason = ("failed", str(e)) if outcome == "done" else (outcome, f"{reason}; {e}")
    return outcome, {"reason": reason, "exit": end and end["exit"], "duration_ms": end and end["duration_ms"], "stopped": end and end["stopped"], "turns": said and said.turns, "session": said and said.session,
                     "usage": used, "over": over, "work": work, "printed": printed}
