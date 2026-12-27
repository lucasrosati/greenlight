"""The sessions of a provider that a run made: what each was allowed, how it ended and what it used (B3; spec v1 §5, §10, §11; docs/providers.md).

An attempt is written down before it starts, and its end when it is proved that nothing is left of what it started. Both are only added. The provider is the one of the
project's configuration, which the claim names by its hash. When that one cannot be used there is no attempt: no other provider takes its place.

What is kept of a session is numbers, hashes, and words that are known here. The prompt, what the provider printed and the names that it gave to things are not:
any of them can have a secret in it.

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

from . import checkpoints, executables, ids, journal, leases, providers, registry, statefiles, strictjson, supervisor, worktrees

BEAT = leases.SECONDS / 4  # between two signs of the holder
LOOK = 1  # seconds between two looks at the supervisor
ROOM = 60  # seconds for LOAD_CHECK
BYTES = 8 << 20  # the most that a session may print, on both of its outputs together. No more is ever read, and that is in memory only
FILE = 2 << 30  # bytes of one file that it writes: the kernel keeps to it
DISK = 20 << 30  # how much less may be free on its disks while it runs, whoever uses it. Checked at each look, so this one is not exact
_MEASURES = {"tokens": lambda u: None if u["quality"] == "unknown" else u["input_tokens"] + u["output_tokens"],
             "cents": lambda u: None if u["cost_quality"] == "unknown" else int((decimal.Decimal(str(u["cost_usd"])) * 100).to_integral_value(decimal.ROUND_CEILING))}


class Deferred(registry.RegistryError):
    """The host has no room for a session now (the disk, or LOAD_CHECK). No session was started or recorded; it can be asked again."""


class Exhausted(registry.RegistryError):
    """The attempts, or the budget, that the configuration allows are used up."""


class Unmeasured(registry.RegistryError):
    """The configuration has a budget of something that the provider does not report."""


# ------------------------------------------------------------------------------------------ the ledger
def _made(conn, where, *args, recorded=None) -> list[dict]:
    """Attempts, oldest first, each with its `end` or None. Only if those of each run tell one story."""
    found = conn.execute("SELECT a.*, e.outcome, e.result_json, e.recorded_at AS ended_at FROM attempts a JOIN claims c USING (run_id, project_id) LEFT JOIN attempt_ends e USING (run_id, number) "
                         f"WHERE {where} ORDER BY a.seq", args)
    names, out, last = [c[0] for c in found.description], [], {}
    for row in found.fetchall():
        a = dict(zip(names, row))
        outcome, result, at = (a.pop(k) for k in ("outcome", "result_json", "ended_at"))
        if recorded is not None and not recorded(a["run_id"], "attempt", a["number"]):
            outcome = None  # the read-only projection cannot attribute this end to the run
        before = last.get(a["run_id"])
        if a["number"] != (before["number"] + 1 if before else 1) or before and before["end"] is None:
            raise registry.InconsistentRecord(f"the attempts of {a['run_id']} do not follow from each other")
        try:
            a["end"] = None if outcome is None else {**strictjson.loads(result), "outcome": outcome, "recorded_at": at}
        except (TypeError, ValueError):
            raise registry.InconsistentRecord(f"how attempt {a['number']} of {a['run_id']} ended cannot be read") from None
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
    return left(limits, provider, run_id, made)


def left(limits, provider, run_id, made) -> dict:
    """What the next session of a provider may use, after those that were `made` under this approval of the ticket: attempts, or reviews."""
    out = {"timeout_s": limits["task_timeout_s"], "tokens": None, "cents": None}
    for scope, amounts in limits.get("budget", {}).get(provider, {}).items():
        before = [a for a in made if a["provider"] == provider and scope != "attempt" and (scope == "ticket" or a["run_id"] == run_id)]
        for measure, most in amounts.items():
            if measure not in providers.ADAPTERS[provider].reports:
                raise Unmeasured(f"the configuration has a budget of {measure} for {provider}, which does not say how many it uses: the budget could not be kept")
            used = [_used(a, measure) for a in before]
            if None in used:
                raise Exhausted(f"what an earlier attempt used is not known, so nothing says that the budget of the {scope} has {measure} left")
            if sum(used) >= most:
                raise Exhausted(f"the budget of the {scope} is used up: {sum(used)} of {most} {measure}")
            out[measure] = min(most - sum(used), out[measure] or most)
    return out


def allowed(h, run) -> dict:
    """What the next attempt of a run may use, by the configuration of its project. Exhausted if there is none left."""
    rec = h.store.get(h.project_id)
    return _allowed(rec["limits"], rec["agents"]["implementer"], run["run_id"], _made(h.store.db, "a.project_id = ? AND c.ticket_approval = ?", h.project_id, run["ticket_approval"]))


def _space(h, worker):
    """Refuse when a disk that a session is expected to write on has no room for it."""
    for place in (h.store.path.parent, *statefiles.places(worker.env)):
        if (free := statefiles.free(place)) < statefiles.SPARE + DISK:
            raise Deferred(f"the disk has no room for a session at {place}: {free} bytes are free, and {statefiles.SPARE + DISK} are needed; nothing was started")


def command(name, env) -> list:
    """A command of the operator (spec §11): a program by its absolute path, and its arguments. Empty if there is none."""
    said = env.get(name, "")
    if not said.strip():
        return []
    try:
        argv = shlex.split(said)
    except ValueError:
        raise executables.ProgramError(f"{name} is not a command") from None
    executables.given(name, argv[0])
    return argv


def _room(h, run_id, env):
    """Refuse when LOAD_CHECK of the operator says so. Any answer but 0 defers."""
    argv = command("LOAD_CHECK", env)
    if not argv:
        return
    files, slash = _place(h, run_id) / f"load-{os.urandom(8).hex()}", os.open("/", os.O_RDONLY)
    text = {k: v for k, v in env.items() if (k + v).encode("utf-8", "ignore").decode() == k + v}
    try:
        mark = _mark(run_id, files.name)
        supervisor.write(f"{files}.processes", supervisor.nobody(mark))
        _supervise(h, run_id, {"files": str(files), "mark": mark, "argv": argv, "env": {**text, "PATH": "/usr/bin:/bin"}, "where": slash, "prompt": "", "reads": None, "timeout_s": ROOM, **_limits()})
    finally:
        os.close(slash)
    h.quiet(run_id)  # until that is proved, or confirmed, there is no session either
    end = _told(files)
    for kind in ("processes", "end"):  # it was no session, and nothing of it is left
        with contextlib.suppress(FileNotFoundError):
            os.unlink(f"{files}.{kind}")
    if end is None or end["why"] != "exited":
        raise Deferred("LOAD_CHECK gave no answer; nothing was started")
    if end["exit"] != 0:
        raise Deferred(f"LOAD_CHECK says that this is not the moment (exit {end['exit']}); nothing was started")


# ------------------------------------------------------------------------------------------ a session
def _place(h, run_id):
    return h.store.path.parent / "artifacts" / h.project_id / run_id


def _mark(run_id, session) -> str:
    """For the environment of a session. Whoever has it got it from there: nobody else can have it by chance, or because they know the run."""
    return f"{run_id}.{session}.{os.urandom(16).hex()}"


def _limits() -> dict:
    return {"grace": supervisor.GRACE, "patience": supervisor.PATIENCE, "bytes": BYTES, "file": FILE, "spare": statefiles.SPARE, "disk": DISK}


def attempt(h, run_id, number, prompt, env) -> tuple[str, dict]:
    """("ended", the attempt), or ("unchanged", the attempt) when this number was made before, however it ended. Waits until it is over.

    The caller says which one it is, counting from 1, and repeats that when it does not know whether it was made.
    """
    run, prompt_hash = h.run(run_id), "sha256:" + hashlib.sha256(prompt.encode()).hexdigest()
    settle(h, run_id, env)
    from . import review, verification
    verification.settle(h, run_id)
    review.settle(h, run_id)
    made = of(h.store.db, run_id)
    if 0 < number <= len(made):
        if made[number - 1]["prompt_hash"] != prompt_hash:
            raise registry.Conflict(f"attempt {number} of {run_id} had another prompt")
        return "unchanged", made[number - 1]
    if number != len(made) + 1:
        raise ValueError(f"the next attempt of {run_id} is number {len(made) + 1}")
    h.quiet(run_id)
    run = h.at_work(run_id)
    return "ended", _session(h, run, number, prompt, prompt_hash, env)


def _as_claimed(h, run) -> dict:
    """The record of the project, if it is configured as it was when the work was claimed."""
    rec = h.store.get(h.project_id)
    if (rec["config"]["effective_config_hash"], rec["policy"]["policy_hash"]) != (run["effective_config_hash"], run["policy_hash"]):
        raise registry.RegistryError("the configuration is not the one of the claim")
    return rec


def _not_again(h, run, env):
    """Refuse when the last attempt implemented it and the work is as it was left, and when no checkpoint could say what is there."""
    made, proof = of(h.store.db, run["run_id"]), checkpoints.observed(h, run, env)
    if checkpoints.holds(h, run, made, proof):
        raise registry.Conflict(f"attempt {len(made)} implemented it, and the work is as it was left: what comes next is to verify it")


def _session(h, run, number, prompt, prompt_hash, env) -> dict:
    run_id, rec = run["run_id"], _as_claimed(h, run)
    provider = rec["agents"]["implementer"]
    worker = providers.workers().get(provider)
    if worker is None:
        raise registry.RegistryError(f"this host has no worker for {provider}, the provider of this project; the owner has to set it up (spec §17). No other one is used")
    program = executables.given(provider, worker.program)
    limits = allowed(h, run)
    checkpoints.noted(h, run_id, of(h.store.db, run_id), env)
    files = _place(h, run_id)
    for d in (files.parent.parent, files.parent, files):
        statefiles.directory(d)
    _space(h, worker)
    _room(h, run_id, env)
    files, mark = files / str(number), _mark(run_id, number)
    with worktrees.opened(h, run_id, env) as where:  # after whatever takes time
        _not_again(h, run, env)
        commit = checkpoints.going_on(h, run_id, env)  # right before it: a session is an effect
        if number > 1:
            _not_again(h, run, env)  # that took its time, and somebody can have put the work back
        _space(h, worker)  # all of that took its time
        supervisor.write(f"{files}.processes", supervisor.nobody(mark))  # before the attempt is recorded: when that is there and this is not, somebody took it away
        with h.as_found():  # looking at the work took its time too
            h.at_work(run_id)
            _as_claimed(h, run)
            h.store.db.execute("INSERT INTO attempts VALUES (NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", (run_id, number, h.project_id, provider, prompt_hash, commit, *limits.values(), ids.now()))
            last = journal.phase_of(h.store.db, run_id)
            if last in ("IMPLEMENTED", "VERIFYING", "REVIEWING"):  # _not_again() saw that its work was changed, and nobody had asked what comes next
                journal.moved(h.store, run, "IMPLEMENTING", journal.CHANGED)
            elif last == "CLAIMED":  # its worktree is open here, and the event that said so is damaged
                journal.moved(h.store, run, "IMPLEMENTING", "its worktree is ready")
            journal.moved(h.store, run, "IMPLEMENTING", f"attempt {number} began", f"attempt-{number}")
        try:
            _supervise(h, run_id, {"files": str(files), "mark": mark, "argv": [program, *providers.ADAPTERS[provider].argv(limits)], "env": worker.env, "where": where, "prompt": prompt, "reads": provider,
                                   "timeout_s": limits["timeout_s"], **_limits()})
        finally:
            done = settle(h, run_id, env)
    return done


def _supervise(h, run_id, job):
    """Start the supervisor, and give signs for as long as it is there. Whatever goes wrong here ends the session."""
    job["lock"] = h.lock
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
    """Write down how the last attempt of a run ended, if that is not known yet, and its checkpoint if it implemented the ticket: both, or neither. Refused until it is proved, or confirmed, that nothing is left of what it started. Returns the last attempt."""
    run, made = h.run(run_id), of(h.store.db, run_id)
    if not made or made[-1]["end"]:
        return made[-1] if made else None
    h.quiet(run_id)
    outcome, result, proof = _end(h, run, made[-1], env)
    checkpoints.of(h.store, run, made)  # what is there has to add up
    with h._tx():
        h.store.db.execute("INSERT INTO attempt_ends VALUES (NULL, ?, ?, ?, ?, ?)", (run_id, made[-1]["number"], outcome, strictjson.dumps(result), ids.now()))
        now, number = of(h.store.db, run_id), made[-1]["number"]
        journal.append(h.store, "usage.observed", {"attempt": number, "outcome": outcome, "duration_ms": result["duration_ms"], **result["usage"]}, h.project_id, f"attempt-{number}", run)
        if checkpoints.implements(now[-1]):
            run = h.run(run_id)
            if run["state"] != "blocked" and journal.phase_of(h.store.db, run_id) == "IMPLEMENTING":  # an end stays one, and a phase that the Journal does not know keeps nobody from saying how it ended
                journal.moved(h.store, run, "IMPLEMENTED", f"attempt {number} implemented it", f"implemented-{number}")
            checkpoints.write(h, run, now, "IMPLEMENTED", number, "BLOCKED" if run["state"] == "blocked" else "IMPLEMENTED", proof)
    return of(h.store.db, run_id)[-1]


_ENDS = {  # what is said of a session that did not end by itself
    "timed-out": ("timed-out", "its time was over"), "printed-too-much": ("failed", "it printed too much"), "disk-full": ("interrupted", "the disk was getting full"), "stopped": ("interrupted", "it was stopped"),
    "not-written-down": ("interrupted", "what it started could not be written down"), "not-seen": ("interrupted", "what it started could not be seen")}


def _told(files) -> dict | None:
    """What the supervisor wrote when a session was over, only if it has exactly that form. Nobody saw it end if not. That the disk does not answer now is something else."""
    try:
        end = strictjson.loads(statefiles.read(files.with_name(f"{files.name}.end")).decode())
        if strictjson.fits(end, {"why": str, "gone": (int, type(None)), "exit": (int, type(None)), "duration_ms": int, "stopped": int, "printed": {"out": int, "err": int}, "said": object}) \
                and end["why"] in supervisor.WHY and min(end["duration_ms"], end["stopped"], *end["printed"].values()) >= 0:
            return end
    except (OSError, statefiles.StateError, ValueError) as e:
        if statefiles.of_the_computer(e):
            raise worktrees.Unavailable("how the session ended cannot be read now: it is asked again, and until then the attempt has no end") from None
    return None


def _end(h, run, a, env) -> tuple[str, dict, worktrees.Evidence | None]:
    """(its outcome, everything else there is to know, what its worktree is evidence of if it is done). It is only "done" if everybody who can tell says so. Every text in it is one that is known here."""
    provider, said, work, proof = a["provider"], None, None, None
    files = _place(h, run["run_id"]) / str(a["number"])
    end = _told(files)
    with contextlib.suppress(LookupError, TypeError, ValueError):
        said = providers.told(provider, end["said"])
    if end is None:
        outcome, reason = "interrupted", "nobody saw it end"
    elif end["why"] != "exited":
        outcome, reason = _ENDS[end["why"]]
    else:
        outcome, reason = (said.outcome, said.reason) if said else ("failed", "what it printed is not an answer")
        if end["exit"] != 0 and outcome == "done":
            outcome, reason = "failed", f"it ended with {end['exit']}"
    used = said.usage if said else providers.usage(provider)
    counts = {m: count(used) for m, count in _MEASURES.items() if a[m] is not None}
    over = [m for m, n in counts.items() if n is not None and n > a[m]]
    if over and outcome == "done":
        outcome, reason = "over-budget", f"it used more {' and '.join(over)} than it was allowed"
    if None in counts.values() and outcome == "done":
        outcome, reason = "failed", "it had a budget, and does not say what it used"
    try:
        work = worktrees.look(h, run, env)
        proof = worktrees.evidence(h, run, env) if outcome == "done" else None
        # after the last look, so that nothing in it is of later either. Nobody can say whose work that is. If it was a person who saw that nothing is left, it is since the supervisor gave up
        if proof and worktrees.changed_after(h, run, end["gone"] or os.stat(f"{files}.end").st_ctime_ns):
            outcome, reason = "interrupted", "its work was changed after it ended, and before that was written down"
        elif proof and not proof.own:
            outcome, reason = "failed", "its work is not on the branch of the run"
    except worktrees.Unavailable:
        raise  # that is no answer: it is asked again, and until then the attempt has no end
    except worktrees.WorktreeError:  # why is for whoever looks there: it can name what the worker made
        outcome, reason = ("failed", "its worktree cannot be used") if outcome == "done" else (outcome, f"{reason}, and its worktree cannot be used")
    return outcome, {"reason": reason, "exit": end and end["exit"], "duration_ms": end and end["duration_ms"], "stopped": end and end["stopped"], "turns": said and said.turns,
                     "usage": used, "over": over, "work": work, "printed": end and end["printed"]}, proof
