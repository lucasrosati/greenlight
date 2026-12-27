"""What a run had done at some moment, written down so that the core can go on from it (B4; spec v1 §9; docs/checkpoints.md).

The core writes them, never a worker, and they are only added: when an implementation ends well, in the transaction in which its end is recorded and before anything can
verify it, when a verification or a review passed, in the one in which that is recorded, and when a run was interrupted or blocked. Each has its `checkpoint.written` event, in the same transaction too.

A checkpoint says what was observed. It proves no approval, and that it says VERIFIED is no verification either: whoever goes by one looks at the evidence again (verification.py). It authorizes nothing: approvals are asked for again before every effect, and none of what
decides on them, on a lease or on a release reads a checkpoint. It has identifiers, digests, counts and words that are known here, and nothing that a person or a provider wrote.

This is the operational record of one run. The notes that a person's assistant keeps about its own sessions are something else: they are not read here, and decide nothing.
"""
from __future__ import annotations

from . import ids, journal, leases, registry, strictjson, worktrees

NOT_RUN = dict.fromkeys(("verification", "review", "ci", "eval", "risk"), "not_run")  # there is no step yet that could say anything else, but for the first
WRITTEN = {"IMPLEMENTED": "verify the work of attempt {}", "VERIFIED": "review the work of attempt {}", "REVIEWED": "a person has to decide about the work of attempt {}: no step follows a review yet", "INTERRUPTED": "resume the run", "BLOCKED": "a person has to abandon the run: it does not go on"}  # what comes next. The other classifications of the contract have no step yet
BLOCKER = "an approval of the claim could not be used"  # why exactly is in the ledger: it can name anything
_LOOKED = ("VERIFIED", "REVIEWED")  # somebody looked at the work, and it passed
_OF = {"INTERRUPTED": "interrupted", "BLOCKED": "blocked"}  # which event of the claim they are about. An attempt can be interrupted too, while its run is at work
_NOTHING = {"provider": "none", "model": None, "quality": "unknown", "input_tokens": None, "output_tokens": None, "source": None, "cost_quality": "unknown", "cost_usd": None, "cost_source": None}


def implements(a) -> bool:
    """Whether an attempt implemented the ticket: it ended well, and there is work. That a provider says that it is done is not enough."""
    work = a["end"] and a["end"]["outcome"] == "done" and a["end"]["work"]
    return bool(work and (work["commits"] or work["changed"] or work["added"]))


def _stopped(a) -> bool:
    return bool(a["end"]) and a["end"]["outcome"] == "interrupted"


# ------------------------------------------------------------------------------------------ what is there
def _gates(classification) -> dict:
    """Only the checkpoint of a verification or of a review that passed speaks of one, and a review passes only after a verification that holds. The others are of something else, and nobody looked for them whether it still holds."""
    return {**NOT_RUN, **{gate: "pass" for gate, by in (("verification", _LOOKED), ("review", _LOOKED[1:])) if classification in by}}


def _key(run, classification, fact) -> str:
    return journal.key(run["project_id"], run["run_id"], "checkpoint.written", f"{classification}-{fact}")


def _facts(run, made, verified, reviewed) -> dict:
    """{idempotency key: (classification, attempt)} of everything in the ledger that there can be a checkpoint of."""
    return {**{_key(run, c, v["number"]): (c, v["manifest"]["attempt"]) for c, looked in zip(_LOOKED, (verified, reviewed)) for v in looked if v["end"] and v["end"]["status"] == "pass"}, **{_key(run, "IMPLEMENTED", a["number"]): ("IMPLEMENTED", a["number"]) for a in made if implements(a)},
            **{_key(run, "INTERRUPTED", f"attempt-{a['number']}"): ("INTERRUPTED", a["number"]) for a in made if _stopped(a)},
            **{_key(run, c, e["seq"]): (c, None) for c, status in _OF.items() for e in run["events"] if e["status"] == status}}


def of(store, run, made, shown=False, recorded=None) -> list[dict]:
    """The checkpoints of a run, oldest first. `shown`: for who only shows them, a row that is of another project is not one of this run. Only if all of them add up: with the contract, with each other, with their events and with the ledger. None is used if not, also no older one."""
    def wrong(what):
        return registry.InconsistentRecord(f"the checkpoints of {run['run_id']} do not add up: {what}")
    rows, events = ({}, {})
    for table, its, into in (("checkpoints", "", rows), ("events", " AND type = 'checkpoint.written'", events)):  # a run has many other events
        found = store.db.execute(f"SELECT * FROM {table} WHERE run_id = ?{its}{' AND project_id = ?' if shown else ''} ORDER BY event_id", (run["run_id"], *([run["project_id"]] if shown else ())))
        names = [c[0] for c in found.description]
        into.update((r["event_id"], r) for r in (dict(zip(names, row)) for row in found))
    from . import review, verification
    looked = {c: its.of(store.db, run["run_id"], run["project_id"] if shown else None, recorded) for c, its in zip(_LOOKED, (verification, review))}
    facts, out, repo, before = _facts(run, made, *looked.values()), [], store.get(run["project_id"], shown)["repo"]["canonical_remote"], []
    if rows.keys() != events.keys():
        raise wrong("one of them has no event, or an event has no checkpoint")
    for n, row in rows.items():
        try:
            ck, event = (strictjson.loads(r["record_json"]) for r in (row, events[n]))
        except ValueError:
            raise wrong("one of them is no JSON") from None
        errors = [*store.validator.errors("checkpoint", ck), *store.validator.errors("event", event)]
        if errors:
            raise wrong(f"one of them is not as the contract says ({errors[0].partition(':')[0]})")
        fact = facts.get(ck["idempotency_key"])
        its = {"checkpoint_id": row["checkpoint_id"], "previous_checkpoint_id": out[-1]["checkpoint_id"] if out else None, "event_id": n, "project_id": run["project_id"], "run_id": run["run_id"], "repo": repo,
               "ticket": {"issue": run["issue"], "spec_hash": run["spec_hash"]}, "classification": row["classification"], "config_hash": run["effective_config_hash"], "policy_hash": run["policy_hash"],
               "created_at": row["recorded_at"], "effects": [], "authorizes_transition": False}
        if fact is None or fact[0] != ck["classification"] or fact[1] not in (None, ck["attempt"]):
            raise wrong("one of them is about something that is not in the ledger")
        if its != {k: ck[k] for k in its} or row["previous_checkpoint_id"] != ck["previous_checkpoint_id"] \
                or (ck["git"]["branch"], ck["git"]["worktree_id"], ck["git"]["base_sha"]) != (worktrees.branch(run), worktrees.path(store, run).name, run["base_commit"]) \
                or (row["project_id"], row["project_approval"], row["ticket_approval"]) != tuple(run[k] for k in ("project_id", "project_approval", "ticket_approval")):
            raise wrong("one of them is not of this claim, or does not follow the one before it")
        passed = fact[0] in _LOOKED
        if ck["gates"] != _gates(fact[0]) or passed == bool(ck["work"]["pending_criteria"]) \
                or passed and (row["fingerprint"], ck["git"]["head_sha"], ck["idempotency_key"]) not in [(v["manifest"]["fingerprint"], v["manifest"]["head_sha"], _key(run, fact[0], v["number"])) for v in looked[fact[0]]]:
            raise wrong("one of them says something else of its verification or its review")
        least, before = len(before), made[:len(ck["work"]["done"])]  # the attempts that had ended then: all of them up to the one that it is about, and no fewer than the one before it says
        if ck["work"]["done"] != _done(before) or len(before) < least or len(before) != (fact[1] or len(before)) or ck["attempt"] != (len(before) or 1) \
                or row["ledger_commit"] != (next(v for v in looked["REVIEWED"] if _key(run, "REVIEWED", v["number"]) == ck["idempotency_key"]) if fact[0] == "REVIEWED" else before[-1] if before else run)["ledger_commit"]:
            raise wrong("one of them says something else of the attempts before it, or of where the approvals were found")
        if event != _event(ck) or any(events[n][k] != event[k] for k in ("event_id", "idempotency_key", "type", "project_id", "run_id", "recorded_at")):
            raise wrong("an event says something else than its checkpoint")
        # Only the reader compares later observations with the work described by a gate.
        # Keep this digest internal. It is neither a field of the contract nor part of the API.
        out.append({**ck, "fingerprint": row["fingerprint"]} if shown else ck)
    if {k for k, (c, _) in facts.items() if c in ("IMPLEMENTED", *_LOOKED)} - {ck["idempotency_key"] for ck in out}:
        raise wrong("an attempt implemented the ticket, or a verification or a review passed, and has none")
    return out


# ------------------------------------------------------------------------------------------ what is written
def _told(ck) -> dict:
    return {k: ck[k] for k in ("checkpoint_id", "classification")}


def _event(ck) -> dict:
    return journal.event("checkpoint.written", _told(ck), ck["event_id"], ck["created_at"], ck["project_id"], ck["repo"], ck["idempotency_key"].rpartition(":")[2], {"run_id": ck["run_id"], **ck["ticket"]}, ck["phase"])


def _done(made) -> list[str]:
    return [f"attempt {a['number']}: {a['end'] and a['end']['outcome']}" for a in made]


def write(h, run, made, classification, fact, phase, proof, ran=(), usage=None, ledger_commit=None):
    """Add a checkpoint and its event, inside of the transaction of what it is about. Whoever calls it has the lock of the project, and looked at what is there with of(). `ran`: the commands besides the sessions. `usage` and `ledger_commit` are of the last attempt, if it is not about a session of its own."""
    db, now, rec = h.store.db, ids.now(), h.store.get(run["project_id"])
    last = db.execute("SELECT checkpoint_id FROM checkpoints WHERE run_id = ? ORDER BY seq DESC LIMIT 1", (run["run_id"],)).fetchone()
    number, criteria = made[-1]["number"] if made else 1, [c for (c,) in db.execute("SELECT criterion FROM claim_criteria WHERE run_id = ? ORDER BY seq", (run["run_id"],))]
    if not criteria:
        raise registry.InconsistentRecord(f"{run['run_id']} has no acceptance criteria on record, so no checkpoint can say which are pending")
    ck = {"schema_version": 1, "checkpoint_id": ids.new_checkpoint_id(), "previous_checkpoint_id": last and last[0], "event_id": journal.following(db),
          "idempotency_key": _key(run, classification, fact), "project_id": run["project_id"], "repo": rec["repo"]["canonical_remote"], "run_id": run["run_id"], "ticket": {"issue": run["issue"], "spec_hash": run["spec_hash"]},
          "phase": phase, "classification": classification, "attempt": number, "config_hash": run["effective_config_hash"], "policy_hash": run["policy_hash"], "created_at": now, "git": proof.git,
          "work": {"done": _done(made), "pending_criteria": [] if classification in _LOOKED else criteria,
                   "commands": [{"command": a["provider"], "exit_code": a["end"]["exit"], "started_at": a["started_at"], "duration_ms": a["end"]["duration_ms"], "evidence_sha256": None} for a in made if a["end"]["exit"] is not None] + list(ran)},
          "gates": _gates(classification), "usage": usage or (made[-1]["end"]["usage"] if made else _NOTHING), "decisions": [], "blockers": [BLOCKER] if phase == "BLOCKED" else [], "next_action": WRITTEN["BLOCKED" if phase == "BLOCKED" else classification].format(number),
          "lease": {k: run["lease"] and run["lease"][its] for k, its in (("holder_pid", "pid"), ("expires_at", "expires_at"))}, "effects": [], "provenance": {"source": "core", "actor": "greenlight-core"}, "authorizes_transition": False}
    h.store.validator.check("checkpoint", ck)
    journal.append(h.store, "checkpoint.written", _told(ck), run["project_id"], f"{classification}-{fact}", run, phase, now)
    db.execute("INSERT INTO checkpoints VALUES (NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
               (*(ck[k] for k in ("checkpoint_id", "previous_checkpoint_id", "event_id", "run_id", "project_id", "classification")), run["project_approval"], run["ticket_approval"],
                ledger_commit or (made[-1] if made else run)["ledger_commit"], proof.fingerprint, strictjson.dumps(ck), now))


def observed(h, run, env) -> worktrees.Evidence:
    return worktrees.evidence(h, run, env) if worktrees.ready(h, run) else worktrees.nothing(h, run)


def noted(h, run_id, made, env):
    """Write down that a run was interrupted or blocked, if nobody has. Nothing goes on before that, and no worktree is deleted. Of a run that is blocked, that is all there is to say."""
    run = h.run(run_id)
    there = {ck["idempotency_key"] for ck in of(h.store, run, made)}
    last = {status: e["seq"] for e in run["events"] for status in _OF.values() if e["status"] == status}
    facts = [("BLOCKED", last["blocked"])] if "blocked" in last else [*(("INTERRUPTED", f"attempt-{a['number']}") for a in made[-1:] if _stopped(a)), *(("INTERRUPTED", n) for n in [last.get("interrupted")] if n)]
    facts = [(kind, fact) for kind, fact in facts if _key(run, kind, fact) not in there]
    if facts:
        proof = observed(h, run, env)
        phase = journal.phase_of(h.store.db, run_id) or stage(h, run, made, proof)[0]  # as it is recorded when this is written, like the work that goes with it. Whether the run is in another one is not found here: that can need the approvals too
        with h._tx():
            for kind, fact in facts:
                write(h, run, made, kind, fact, kind if kind == "BLOCKED" else phase, proof)


def going_on(h, run_id, env) -> str:
    """leases.Holder.go_on(), and if that blocks the run, its checkpoint."""
    from . import attempts
    try:
        return h.go_on(run_id)
    except leases.Blocked:
        noted(h, run_id, attempts.of(h.store.db, run_id), env)
        raise


# ------------------------------------------------------------------------------------------ what it is good for
def holds(h, run, made, proof) -> str | None:
    """The checkpoint of the last attempt, if that implemented the ticket and the work is exactly as it was then. If anybody changed it, the checkpoint is stale: it says nothing about what is there now."""
    if not made or not implements(made[-1]):
        return None
    ck = next(c for c in of(h.store, run, made) if c["idempotency_key"] == _key(run, "IMPLEMENTED", made[-1]["number"]))
    then, = h.store.db.execute("SELECT fingerprint FROM checkpoints WHERE checkpoint_id = ?", (ck["checkpoint_id"],)).fetchone()
    return ck["checkpoint_id"] if (proof.git, proof.fingerprint) == (ck["git"], then) else None


def passed(store, run, made, classification, number) -> str:
    """The checkpoint of a verification or of a review that passed."""
    return next(c["checkpoint_id"] for c in of(store, run, made) if c["idempotency_key"] == _key(run, classification, number))


def stage(h, run, made, proof) -> tuple[str, str, int | None, str | None]:
    """(the phase of a run at work, what comes next, which attempt that is, the checkpoint that proves it). From the ledger, the worktree and the checkpoint of the last attempt, and nothing else."""
    if not worktrees.ready(h, run):
        return "CLAIMED", "prepare", None, None
    if ck := holds(h, run, made, proof):
        return "IMPLEMENTED", "verify", None, ck
    return "IMPLEMENTING", "implement", len(made) + 1, None
