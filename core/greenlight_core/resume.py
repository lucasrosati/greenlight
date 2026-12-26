"""How a run goes on after an interruption (B4; spec v1 §9.4; docs/checkpoints.md).

What comes next follows from what is observed now: the same facts give the same step, whoever asks and whenever. The text of a checkpoint, of a reason or of a provider is no fact.

No command uses this yet: nothing is eligible, and there is no step after the review.
"""
from __future__ import annotations

from . import attempts, checkpoints, journal, leases, review, verification, worktrees

_FOUND = {("CLAIMED", "IMPLEMENTING"): "its worktree is ready", ("IMPLEMENTED", "IMPLEMENTING"): journal.CHANGED, ("IMPLEMENTING", "IMPLEMENTED"): journal.RESTORED, ("IMPLEMENTING", "FAILED"): "no attempt is left", ("FAILED", "IMPLEMENTED"): journal.RESTORED,
          ("IMPLEMENTED", "VERIFYING"): journal.OF_THIS, ("VERIFYING", "IMPLEMENTED"): journal.OVER, ("VERIFYING", "IMPLEMENTING"): journal.CHANGED,
          ("VERIFYING", "REVIEWING"): journal.REVIEW_OF_THIS, ("REVIEWING", "VERIFYING"): journal.REVIEW_OVER, ("REVIEWING", "IMPLEMENTED"): journal.OVER, ("REVIEWING", "IMPLEMENTING"): journal.CHANGED}
_THROUGH = {"REVIEWING": "VERIFYING", "VERIFYING": "IMPLEMENTED"}  # what comes right before a phase; before every other one that work comes to, it is being implemented


def _way(last, phase) -> list[str]:
    """The phases from one to another, with nothing left out."""
    through = _THROUGH.get(phase, "IMPLEMENTING")
    return [phase] if (last, phase) in _FOUND or through in (last, phase) else [*_way(last, through), phase]


def _record(h, run, phase, env, found, look):
    """Write down in which phase the run was found, one transition after the other: that work was changed is said before anything that follows from it (spec §7).

    Out of FAILED it takes more than one look: the approvals of the claim are asked for again after it, and then the work is looked at again, as before an attempt. In the transaction the lease is held in time, and the
    project, its files and the ledger are as they were when the approvals were found.
    """
    run_id = run["run_id"]
    last = journal.phase_of(h.store.db, run_id)
    if last in (None, phase):
        return
    if last == "FAILED":  # not for the others: a question without an answer blocks a run for good, and a second look takes its time from the lease
        h.beat(run_id)  # the look had its time, and the question has its own
        checkpoints.going_on(h, run_id, env)
        if look() != found:
            raise worktrees.Unavailable("its work was changed while it was looked at: ask again")
    with h.as_found() if last == "FAILED" else h._tx():
        if last == "FAILED":
            h.at_work(run_id)
        for to in _way(last, phase):
            journal.moved(h.store, run, to, _FOUND.get((last, to), "it was found so"))  # which is no reason, and refused
            last = to


def resume(h, run_id, env) -> dict:
    """{phase, next, attempt, checkpoint} of a run, once everything is written down that happened before. Starts nothing, and changes nothing in the worktree.

    `next`: "prepare" its worktree, "implement" (with the number of the attempt), "verify", "review", a "person" has to look, or None when the run is closed. `checkpoint` is the one of the
    implementation when it is to be verified, the one of the verification or of the review when that holds, and the last one if not. Refused while something that the run started could be alive, and when what is recorded does not add up.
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
    verification.settle(h, run_id)
    review.settle(h, run_id)
    made = attempts.of(h.store.db, run_id)
    checkpoints.noted(h, run_id, made, env)
    if h.run(run_id)["state"] != "blocked":
        try:
            checkpoints.going_on(h, run_id, env)  # the approvals of the claim, and no newer ones: a checkpoint is none
            run = h.run(run_id)

            def look():
                return review.stage(h, run, made, checkpoints.observed(h, run, env), env)
            phase, following, attempt, proof = found = look()
            try:
                if following == "implement":
                    attempts.allowed(h, run)
            except attempts.Exhausted:
                phase, following, attempt = "FAILED", "person", None
            _record(h, run, phase, env, found, look)
            return said(phase, following, attempt, proof)
        except leases.Blocked:
            pass
    return said("BLOCKED", "person")
