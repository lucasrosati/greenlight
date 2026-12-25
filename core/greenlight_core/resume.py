"""How a run goes on after an interruption (B4; spec v1 §9.4; docs/checkpoints.md).

What comes next follows from what is observed now: the same facts give the same step, whoever asks and whenever. The text of a checkpoint, of a reason or of a provider is no fact.

No command uses this yet: nothing is eligible, and there is no step after the implementation.
"""
from __future__ import annotations

import time

from . import attempts, checkpoints, journal, leases, worktrees

_FOUND = {("CLAIMED", "IMPLEMENTING"): "its worktree is ready", ("IMPLEMENTED", "IMPLEMENTING"): journal.CHANGED, ("IMPLEMENTING", "IMPLEMENTED"): journal.RESTORED, ("IMPLEMENTING", "FAILED"): "no attempt is left", ("FAILED", "IMPLEMENTED"): journal.RESTORED}


def _record(h, run_id, phase, moment, env):
    """Write down in which phase the run was found, one transition after the other: that work was changed is said before anything that follows from it (spec §7).

    Looking at the work took its time, so the approvals of the claim are asked for again. Then all of it is one transaction, in which the lease is held in time, the project, its files and the ledger are as they were
    when the approvals were found, and nothing in the worktree was changed since the `moment` before it was looked at.
    """
    last, run = journal.phase_of(h.store.db, run_id), h.run(run_id)
    if last in (None, phase):
        return
    checkpoints.going_on(h, run_id, env)
    with h.as_found():
        h.at_work(run_id)
        worktrees.still(h, run, moment)
        for to in [phase] if (last, phase) in _FOUND else ["IMPLEMENTING", phase]:
            journal.moved(h.store, run, to, _FOUND.get((last, to), "it was found so"))  # which is no reason, and refused
            last = to


def resume(h, run_id, env) -> dict:
    """{phase, next, attempt, checkpoint} of a run, once everything is written down that happened before. Starts nothing, and changes nothing in the worktree.

    `next`: "prepare" its worktree, "implement" (with the number of the attempt), "verify", a "person" has to look, or None when the run is closed. `checkpoint` is the one that proves the
    implementation when it is to be verified, and the last one if not. Refused while something that the run started could be alive, and when what is recorded does not add up.
    """
    def said(phase, following, attempt=None, checkpoint=None):
        last = checkpoints.of(h.store, h.run(run_id), attempts.of(h.store.db, run_id))
        return {"phase": phase, "next": following, "attempt": attempt, "checkpoint": checkpoint or (last[-1]["checkpoint_id"] if last else None)}
    checkpoints.of(h.store, h.run(run_id), attempts.of(h.store.db, run_id))  # first: what does not add up is not written on
    if h.run(run_id)["state"] in leases.CLOSED:
        checkpoints.noted(h, run_id, attempts.of(h.store.db, run_id), env)  # its process could have died before that
        return said(None, None)
    h.reconcile()
    attempts.settle(h, run_id, env)
    made = attempts.of(h.store.db, run_id)
    checkpoints.noted(h, run_id, made, env)
    if h.run(run_id)["state"] != "blocked":
        try:
            checkpoints.going_on(h, run_id, env)  # the approvals of the claim, and no newer ones: a checkpoint is none
            run, moment = h.run(run_id), time.time_ns()
            phase, following, attempt, proof = checkpoints.stage(h, run, made, checkpoints.observed(h, run, env))
            try:
                if following == "implement":
                    attempts.allowed(h, run)
            except attempts.Exhausted:
                phase, following, attempt = "FAILED", "person", None
            _record(h, run_id, phase, moment, env)
            return said(phase, following, attempt, proof)
        except leases.Blocked:
            pass
    return said("BLOCKED", "person")
