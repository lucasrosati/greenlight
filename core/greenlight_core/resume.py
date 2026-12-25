"""How a run goes on after an interruption (B4; spec v1 §9.4; docs/checkpoints.md).

What comes next follows from what is observed now: the same facts give the same step, whoever asks and whenever. The text of a checkpoint, of a reason or of a provider is no fact.

No command uses this yet: nothing is eligible, and there is no step after the implementation.
"""
from __future__ import annotations

from . import attempts, checkpoints, journal, leases


_FOUND = {"CLAIMED": "there is no worktree", "IMPLEMENTING": "its work was changed after it was written down", "IMPLEMENTED": "its work is as it was written down", "FAILED": "no attempt is left"}  # why it is another phase than the last one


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
            run = h.run(run_id)
            phase, following, attempt, proof = checkpoints.stage(h, run, made, checkpoints.observed(h, run, env))
            try:
                if following == "implement":
                    attempts.allowed(h, run)
            except attempts.Exhausted:
                phase, following, attempt = "FAILED", "person", None
            if journal.phase_of(h.store.db, run_id) != phase:
                with h._tx():
                    journal.moved(h.store, run, phase, _FOUND[phase])
            return said(phase, following, attempt, proof)
        except leases.Blocked:
            pass
    return said("BLOCKED", "person")
