"""Whether work may be taken for a ticket now, requirement by requirement (B1; spec v1 §5, §7).

Every requirement has to be met. `wrong` is what was read and is not as it has to be; `unknown` is what could not be read or
proved. Neither is ever "met", and they are told apart, because only the first one says something about the project.
The answer is about this moment. It is stored nowhere, and takes no work.
"""
from __future__ import annotations

import dataclasses
import typing

from . import approvals

REQUIREMENTS = ("identity", "bootstrap", "onboarding", "configuration", "project-state", "project-approval", "issue", "dependencies", "ticket-approval")
NO_SOURCES = "this host has no ledger, approvers or proof that workers are kept apart; the owner has to set them up (spec §17)"


class Sources(typing.NamedTuple):
    """Where the proof of an approval comes from. `base` says which repository its protection is of; the commit is asked for each time."""
    ledger: approvals.Branch
    base: approvals.Branch
    host: approvals.Host


def sources() -> Sources | None:
    """None: nothing on a host says any of it yet, so nothing is eligible. Setting it up is a decision of the owner."""
    return None


class Found(typing.NamedTuple):
    wrong: typing.Sequence[str] = ()
    unknown: typing.Sequence[str] = ()

    @property
    def met(self):
        return not self.wrong and not self.unknown


def _approval(verdict):
    kind, said = verdict
    return (Found(), said) if kind == "usable" else (Found([said]) if kind == "ended" else Found((), [said]), None)


def decide(rec, history, status, commit, ticket, found, given, env, tmp) -> dict:
    """The whole answer. `found` has what was looked at outside: identity, onboarding, configuration, issue and dependencies.

    `status` is what `bootstrap status` prints, `ticket` what intake.facts() read, `given` the Sources or None. The answer
    also has what was found out besides, for whoever may write it down: `ended`, {hash of an approval that has ended: why}, and `seen`, what approvals.seen() gives.
    """
    onboarding, state = found["onboarding"], rec["onboarding"]["state"]
    if state != "verified":
        onboarding = Found([f"the onboarding is {state}, not verified", *onboarding.wrong], onboarding.unknown)
    pending = next((o for o in status["operations"] if o["operation_id"] == status["pending"]), None)
    lifecycle = [] if rec["lifecycle"] == "READY" else [f"the project is {rec['lifecycle']}, not READY"]
    hashes, ended, seen = {"project": None, "ticket": None}, {}, {}
    if given is None:
        project = its_own = Found((), [NO_SOURCES])
    else:
        base = dataclasses.replace(given.base, repo=rec["checkout_root"], head=commit)
        verified_now = onboarding.met and found["configuration"].met
        project, hashes["project"] = _approval(approvals.project(rec, history, status, given.ledger, base, given.host, verified_now, taking_work=True, env=env, tmp=tmp, ended=ended))
        its_own, hashes["ticket"] = _approval(approvals.ticket(rec, ticket, given.ledger, given.host, env=env, tmp=tmp, ended=ended))
        seen = approvals.seen(given.ledger, base, rec["repo"]["node_id"], env)
    all_found = {
        **found, "onboarding": onboarding, "project-approval": project, "ticket-approval": its_own,
        "bootstrap": Found([f"there is an unfinished {pending['kind']} of plan {pending['plan_hash']}"] if pending else [], [] if bool(pending) == bool(status["pending"]) else ["its operations are not known"]),
        "project-state": Found([*lifecycle, *(f"it is blocked: {b}" for b in rec["blocked_reasons"])]),
    }
    requirements = [{"requirement": r, "state": "met" if all_found[r].met else "failed" if all_found[r].wrong else "unproved", "reasons": [*all_found[r].wrong, *all_found[r].unknown]}
                    for r in REQUIREMENTS]
    return {"eligible": all(r["state"] == "met" for r in requirements), "commit": commit, "ticket": ticket if found["issue"].met else None, "approvals": hashes, "ended": ended, "seen": seen, "ledger": given and {"node_id": given.ledger.node_id, "commit": given.ledger.head}, "requirements": requirements}
