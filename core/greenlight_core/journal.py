"""What happened on this host, in the order in which the core wrote it down (B5; spec v1 §8; docs/journal.md).

An event is added in the transaction of the operation that it tells of, so there is never one of them without the other. Events are only added, their ids only grow, and
an id is the cursor of whoever reads on from there. No event proves anything to the core, which
asks them only for the last phase of a run: to say where the next one begins, and when it is the way out of FAILED, which asks for more (spec §7).

What an event can say is closed. Each type that is written has a payload with exactly these keys, and each value is a number, an identifier or a word that is known here.
So no reason of the ledger, no path, no name of a user and nothing that a person or a provider wrote can get in, whoever passes it on.
"""
from __future__ import annotations

import collections
import contextlib
import datetime
import re

from . import ids, providers, registry, strictjson

PHASES = ("DRAFT", "READY", "CLAIMED", "IMPLEMENTING", "IMPLEMENTED", "VERIFYING", "REVIEWING", "PR_OPEN", "CI_PENDING", "GATE_PENDING", "HUMAN_REVIEW", "MERGE_ELIGIBLE", "MERGED", "RETRO", "DONE", "BLOCKED", "FAILED")
LIFECYCLES = ("DISCOVERED", "ONBOARDING", "REGISTERED", "READY", "BLOCKED", "PAUSED", "ARCHIVED")
ONBOARDING = ("none", "planned", "applied", "verified")
PROVIDERS = ("claude", "codex")
OUTCOMES = ("done", "failed", "timed-out", "over-budget", "interrupted")


def _words(*known):
    return re.compile("|".join(map(re.escape, known)))


HASH, COMMIT, TIME = (re.compile(p) for p in (r"sha256:[0-9a-f]{64}", r"[0-9a-f]{40}(?:[0-9a-f]{24})?", r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ"))
_COUNT, _NUMBER, _TRUTH, _USED = object(), object(), object(), object()  # _NUMBER: of an Issue or a pull request, from 1. _USED: judged together, as a provider can say it
_REVISION = "registry.revision/1", {"revision": _COUNT, "lifecycle": _words(*LIFECYCLES), "onboarding": _words(*ONBOARDING), "configuration": (HASH, None)}
_USAGE = {"provider": _words(*PROVIDERS), "duration_ms": (_COUNT, None), **dict.fromkeys(("model", "quality", "input_tokens", "output_tokens", "source", "cost_quality", "cost_usd", "cost_source"), _USED)}
# {type: (its payload contract, {key: what its value can be})}. A type that is not here has no contract yet, and is not written (spec §8)
PAYLOADS = {
    **dict.fromkeys(("registry.registered", "registry.updated", "registry.lifecycle", "onboarding.planned", "onboarding.applied", "onboarding.verified"), _REVISION),
    "run.started": ("run.started/1", {"base_commit": COMMIT}),
    "run.finished": ("run.finished/1", {"outcome": _words("finished", "abandoned")}),
    "phase.transition": ("phase.transition/1", {"from": _words(*PHASES), "to": _words(*PHASES), "reason": re.compile(r"[a-z0-9 ]+")}),  # and TRANSITIONS
    "checkpoint.written": ("checkpoint.written/1", {"checkpoint_id": re.compile(r"ckp_[0-9a-hjkmnp-tv-z]{26}"), "classification": _words("IMPLEMENTED", "VERIFIED", "REVIEWED", "INTERRUPTED", "BLOCKED")}),
    "lease.acquired": ("lease.acquired/1", {"expires_at": TIME, "resumed": _TRUTH}),
    "lease.expired": ("lease.expired/1", {"why": _words("its holder is gone", "it was late"), "last_sign": TIME}),
    "lease.released": ("lease.released/1", {}),
    "usage.observed": ("usage.observed/1", {"attempt": _COUNT, "outcome": _words(*OUTCOMES), **_USAGE}),
    "gate.decision": ("gate.decision/1", {"gate": _words("verification"), "mode": _words("shadow", "diagnosis"), "number": _NUMBER, "status": _words("pass", "fail", "inconclusive", "skip"), "manifest": HASH,
                                          **dict.fromkeys(("passed", "failed", "unknown", "skipped"), _COUNT)}),  # how many of the criteria. It authorizes nothing: `shadow`
    "github.observed": ("github.observed/1", {"found": _words("an approval has ended"), "approval": HASH}),
}
# the same types, told of something else: a review (C3), which has severities and no criteria, and what was seen of an Issue or of a pull request (C4). Which one it is, its keys say
OTHERS = {"gate.decision": [("gate.decision.review/1", {"gate": _words("review"), "mode": _words("shadow"), "number": _NUMBER, "status": _words("pass", "fail", "inconclusive"), "manifest": HASH, **dict.fromkeys(("critical", "high", "medium", "low"), _COUNT)})],
          "usage.observed": [("usage.observed.review/1", {"review": _NUMBER, "status": _words("pass", "fail", "inconclusive"), **_USAGE})],
          "github.observed": [("github.observed.issue/1", {"number": _NUMBER, "state": _words("open", "completed", "not planned")}),
                              ("github.observed.pull/1", {"number": _NUMBER, "issue": _NUMBER, "state": _words("draft", "open", "merged", "closed"), "checks": (_words("pass", "fail", "pending"), None), "commit": COMMIT})]}
_FACT = re.compile(r"(?:(?:revision|attempt|implemented|verification|review|sighting|found|IMPLEMENTED|VERIFIED|REVIEWED|INTERRUPTED|INTERRUPTED-attempt|BLOCKED)-)?[0-9]{1,18}|sha256:[0-9a-f]{64}")
CHANGED, RESTORED = "its work was changed after it was written down", "its work is as it was written down"
OF_THIS, OVER = "there is a verification of exactly this", "its verification does not count any more"  # whatever it said
REVIEW_OF_THIS, REVIEW_OVER = "there is a review of exactly this", "its review does not count any more"
# {(from, to): its reasons}. These are all that there can be, as in spec §7. Back it goes only because the work was changed, and nothing leads out of an end
TRANSITIONS = {phases: re.compile(reasons) for phases, reasons in {
    ("READY", "CLAIMED"): "it was claimed", ("CLAIMED", "IMPLEMENTING"): "its worktree is ready", ("IMPLEMENTING", "IMPLEMENTING"): r"attempt \d+ began", ("IMPLEMENTING", "IMPLEMENTED"): rf"attempt \d+ implemented it|{RESTORED}",
    ("IMPLEMENTED", "VERIFYING"): rf"verification \d+ began|{OF_THIS}", ("VERIFYING", "VERIFYING"): r"verification \d+ began", ("VERIFYING", "IMPLEMENTED"): OVER, ("VERIFYING", "IMPLEMENTING"): CHANGED,
    ("VERIFYING", "REVIEWING"): rf"review \d+ began|{REVIEW_OF_THIS}", ("REVIEWING", "REVIEWING"): r"review \d+ began", ("REVIEWING", "VERIFYING"): REVIEW_OVER, ("REVIEWING", "IMPLEMENTED"): OVER, ("REVIEWING", "IMPLEMENTING"): CHANGED,
    ("IMPLEMENTED", "IMPLEMENTING"): CHANGED, ("IMPLEMENTING", "FAILED"): "no attempt is left", ("FAILED", "IMPLEMENTED"): RESTORED,
    **dict.fromkeys(((phase, "BLOCKED") for phase in ("CLAIMED", "IMPLEMENTING", "IMPLEMENTED", "VERIFYING", "REVIEWING", "FAILED")), "an approval of the claim could not be used")}.items()}
_SEVERITY = {"lease.expired": "warning", "github.observed": "warning"}


def a_time(x) -> bool:
    """Whether it is a time as the core writes it, and one that there is: no 31st of February. Nor one in the first or the last year that there can be: in another zone it is in none."""
    try:
        return isinstance(x, str) and TIME.fullmatch(x) is not None and 1 < datetime.datetime.strptime(x, "%Y-%m-%dT%H:%M:%SZ").year < 9999
    except ValueError:
        return False


def _fits(value, rule) -> bool:
    if isinstance(rule, tuple):
        return any(value is None if r is None else _fits(value, r) for r in rule)
    if rule is _TRUTH:
        return isinstance(value, bool)
    if rule is _COUNT or rule is _NUMBER:
        return strictjson.fits(value, int) and (rule is _NUMBER) <= value < 2 ** 53
    return rule is _USED or isinstance(value, str) and rule.fullmatch(value) is not None


def _contract(kind, payload) -> tuple | None:
    """(the name of the payload contract, its keys) for an event of this type that says this."""
    return next((c for c in OTHERS.get(kind, ()) if isinstance(payload, dict) and payload.keys() == c[1].keys()), PAYLOADS.get(kind))


def _wrong(kind, schema, payload) -> str | None:
    """Why this is not the payload of that type, without repeating anything of it."""
    if kind not in PAYLOADS:
        return "its type has no payload contract yet"
    named, shape = _contract(kind, payload)
    if schema != named or not isinstance(payload, dict) or payload.keys() != shape.keys():
        return f"its payload does not have the keys of {named}"
    bad = next((f"its {key} is not what {named} allows" for key, rule in shape.items() if not _fits(payload[key], rule)), None)
    if kind == "usage.observed" and not bad and not providers.sound(payload["provider"], {k: v for k, v in payload.items() if k not in ("attempt", "outcome", "review", "status", "duration_ms")}):
        return "its numbers, their qualities and their sources do not belong together"
    if kind == "github.observed" and not bad and payload.get("issue") == payload.get("number") is not None:
        return "a pull request is of another number"
    if kind == "phase.transition" and not bad and not ((reasons := TRANSITIONS.get((payload["from"], payload["to"]))) and reasons.fullmatch(payload["reason"])):
        return "there is no such transition"
    return bad


# ------------------------------------------------------------------------------------------ what is written
def key(project_id, run_id, kind, fact) -> str:
    return f"{project_id}:{run_id or '-'}:{kind}:{fact}"


def following(db) -> int:
    """The id of the next event. Inside of a transaction, nobody else gets it."""
    # At SQLite's largest row id, SQL addition promotes the value to a float.
    # Keep the original integer exact for readers of the preceding cursor.
    return db.execute("SELECT coalesce(max(event_id), 0) FROM events").fetchone()[0] + 1


def event(kind, payload, event_id, at, project_id, repo, fact, run=None, phase=None) -> dict:
    """The event itself, as schemas/v1/event.schema.json wants it."""
    bad = kind == "registry.lifecycle" and payload.get("lifecycle") == "BLOCKED" or kind == "phase.transition" and payload.get("to") in ("BLOCKED", "FAILED")
    run_id = run and run["run_id"]
    return {"schema_version": 1, "event_id": event_id, "idempotency_key": key(project_id, run_id, kind, fact), "type": kind, "occurred_at": at, "recorded_at": at, "project_id": project_id, "repo": repo, "run_id": run_id,
            "ticket": run and {"issue": run["issue"], "spec_hash": run["spec_hash"]}, "phase": phase, "source": {"source": "core", "actor": "greenlight-core"}, "severity": "error" if bad else "warning" if kind == "gate.decision" and payload.get("status") != "pass" else "info" if kind == "github.observed" and "found" not in payload else _SEVERITY.get(kind, "info"),
            "payload_schema": _contract(kind, payload)[0] if kind in PAYLOADS else "none/1", "payload": payload, "sanitized": True}


def _repo(db, project_id) -> str:
    """What the repository of a project is called. That never changes, so its first revision, its record and its row all say it. What most of them say counts: an event can also be written of a project that is damaged in one place."""
    said = []
    for what, where in (("record_json", "project_revisions WHERE project_id = ? ORDER BY revision LIMIT 1"), ("record_json", "projects WHERE project_id = ?"), ("canonical_remote", "projects WHERE project_id = ?")):
        for text, in db.execute(f"SELECT CAST({what} AS BLOB) FROM {where}", (project_id,)):
            with contextlib.suppress(LookupError, TypeError, ValueError, AttributeError):
                said.append(text.decode() if what == "canonical_remote" else strictjson.loads(text.decode())["repo"]["canonical_remote"])
    names = collections.Counter(name for name in said if isinstance(name, str)).most_common(1)
    if not names:
        raise registry.InconsistentRecord("an event cannot be written: there is no project that it could be of")
    return names[0][0]


def append(store, kind, payload, project_id, fact, run=None, phase=None, at=None) -> dict:
    """Add an event in the transaction of what it tells of, and return it; or the one that is there, if this fact has been told before.

    `fact` says which one it is among those of its type and its run (or project), for example the number of a row of the ledger. `phase` is the one of the run, and the last one recorded if it is not said.
    """
    db = store.db
    if not db.in_transaction:
        raise RuntimeError("an event is written in the transaction of what it tells of")
    new = event(kind, payload, following(db), at or ids.now(), project_id, _repo(db, project_id), fact, run, phase)
    wrong = _wrong(kind, new["payload_schema"], payload) or (None if _FACT.fullmatch(fact) else "it does not say which fact it is about")
    if wrong:
        raise ValueError(f"an event {kind if kind in PAYLOADS else 'of another type'} cannot be written: {wrong}")
    there = db.execute("SELECT record_json FROM events WHERE idempotency_key = ?", (new["idempotency_key"],)).fetchone()
    if there:
        first = strictjson.loads(there[0])  # the run can have gone on since then, and it is the same fact
        if any(first[k] != new[k] for k in ("type", "project_id", "run_id", "ticket", "payload_schema", "payload")):
            raise registry.Conflict(f"another event was written as {new['idempotency_key']}")
        return first
    if run and phase is None:
        new["phase"] = phase_of(db, run["run_id"])
    errors = store.validator.errors("event", new)
    if errors:
        raise registry.InconsistentRecord(f"an event {kind} cannot be written as the contract says ({errors[0].partition(':')[0]})")
    db.execute("INSERT INTO events VALUES (?, ?, ?, ?, ?, ?, ?)", (*(new[k] for k in ("event_id", "idempotency_key", "type", "project_id", "run_id")), strictjson.dumps(new), new["recorded_at"]))
    return new


def phase_of(db, run_id) -> str | None:
    """The last phase of a run that was recorded, or None: it was claimed before there was a Journal. An event that is damaged says nothing, and stops nobody: a lease has to be let go of whatever became of it."""
    known = {}
    for row in db.execute(f"SELECT {_ROW} FROM events WHERE run_id = ? AND type = 'phase.transition' ORDER BY event_id DESC", (run_id,)):
        if e := _as_written(db, row, known):
            return e["phase"]
    return None


def moved(store, run, to, reason, fact=None):
    """A run is in another phase now, or in the same one anew. Without a `fact` of its own it is what was found when somebody looked. Refused if it is none of TRANSITIONS, and if the run is closed or blocked: that is an end.

    Whoever says CHANGED or RESTORED has proved it: the work was looked at right before.
    """
    db, fact = store.db, fact or f"found-{following(store.db)}"
    there = db.execute("SELECT record_json FROM events WHERE idempotency_key = ?", (key(run["project_id"], run["run_id"], "phase.transition", fact),)).fetchone()
    before = strictjson.loads(there[0])["payload"]["from"] if there else phase_of(db, run["run_id"]) or ("READY" if to == "CLAIMED" else None)  # told again, it began where it began then
    if before is None:
        return  # it was claimed before there was a Journal: where it began is not made up
    payload = {"from": before, "to": to, "reason": reason}
    if not there:
        ends = {status for status, in db.execute("SELECT status FROM claim_events WHERE run_id = ? AND status IN ('finished', 'abandoned', 'blocked')", (run["run_id"],))}
        if ends - ({"blocked"} if to == "BLOCKED" else set()):
            raise registry.LifecycleError(f"{run['run_id']} is {', '.join(sorted(ends))}: that is an end, and its phase does not change any more")
        if _wrong("phase.transition", "phase.transition/1", payload):
            raise registry.LifecycleError(f"{run['run_id']} cannot go from {before} to {to}: there is no such transition, or not for that reason")
    append(store, "phase.transition", payload, run["project_id"], fact, run, to)


# ------------------------------------------------------------------------------------------ what is read
def name(db) -> str | None:
    """Which journal this is: a cursor is of one of them, and says nothing in another."""
    row = db.execute("SELECT CAST(value AS BLOB) FROM meta WHERE key = 'journal_id'").fetchone()
    return row[0].decode() if row and row[0] and re.fullmatch(rb"[0-9a-f]{32}", row[0]) else None


_ROW = "event_id, " + ", ".join(f"CAST({c} AS BLOB)" for c in ("project_id", "idempotency_key", "type", "run_id", "recorded_at", "record_json"))  # a text that is damaged is found out one at a time


def _as_written(db, row, known) -> dict | None:
    """The event of a row, or None if the core would not have written exactly this. `known` keeps what was looked up for the rows before it."""
    try:
        n, project, its_key, kind, its_run, at, text = (x.decode() if isinstance(x, bytes) else x for x in row)
        e, fact = strictjson.loads(text), its_key.removeprefix(key(project, its_run, kind, ""))
        if project not in known:
            known[project] = _repo(db, project)
        if its_run and (project, its_run) not in known:
            known[project, its_run] = dict(zip(("run_id", "issue", "spec_hash"), db.execute("SELECT run_id, issue, spec_hash FROM claims WHERE run_id = ? AND project_id = ?", (its_run, project)).fetchone()))
        if _wrong(kind, e["payload_schema"], e["payload"]) or not _FACT.fullmatch(fact) or not datetime.datetime.fromisoformat(at):
            return None
        return e if registry._same_json(e, event(kind, e["payload"], n, at, project, known[project], fact, its_run and known[project, its_run], e["payload"]["to"] if kind == "phase.transition" else e["phase"])) else None
    except (LookupError, TypeError, ValueError, AttributeError):
        return None


def read(db, validator, after=0, before=None, limit=100, newest=False, project_id=None, run_id=None, kinds=None, since=None, until=None, issue=None) -> list[dict]:
    """[{event_id, project_id, event}] in the order of their ids, or the newest first. One that is not exactly what the core would write is damaged: only its number is told, and it hides none of the others."""
    where, args = ["event_id > ?"], [after]
    if project_id is not None:  # what its row, its key and its text say of whose it is, or two of them: one that was changed is shown as damaged where it was, and is nothing of the other project
        where.append("(project_id IS ?) + (substr(idempotency_key, 1, length(?) + 1) IS ? || ':') + (CASE WHEN json_valid(record_json) THEN json_extract(record_json, '$.project_id') END IS ?) > 1")
        args += [project_id] * 4
    for condition, value in (("event_id < ?", before), ("run_id = ?", run_id), ("recorded_at >= ?", since), ("recorded_at < ?", until)):
        if value is not None:
            where.append(condition)
            args.append(value)
    if kinds is not None:
        where.append(f"type IN ({', '.join('?' * len(kinds))})")
        args += kinds
    if issue is not None:  # what is told of a ticket: of its runs, and of what was seen of it on GitHub. In each project that has one with this number, if none is named
        there = db.execute("SELECT 1 FROM sqlite_master WHERE name = 'sightings'").fetchone()
        # by the row that it tells of, and not if it says itself that it is of another one
        where.append("(run_id IN (SELECT run_id FROM claims WHERE issue = ?)" + (" OR idempotency_key IN (SELECT project_id || ':-:github.observed:sighting-' || seq FROM sightings WHERE issue = ?) AND coalesce(CASE WHEN json_valid(record_json) THEN coalesce(json_extract(record_json, '$.payload.issue'), json_extract(record_json, '$.payload.number')) END, ?) = ?" if there else "") + ")")
        args += [issue] * (4 if there else 1)
    out, known = [], {}
    for row in db.execute(f"SELECT {_ROW} FROM events WHERE {' AND '.join(where)} ORDER BY event_id {'DESC' if newest else ''} LIMIT ?", (*args, limit)).fetchall():
        e = _as_written(db, row, known)
        whole = e is not None and not validator.errors("event", e)
        out.append({"event_id": row[0], "project_id": e["project_id"], "event": e} if whole else {"event_id": row[0], "project_id": None, "event": None})
    return out


def told(db, kind, what) -> dict:
    """{number of a row: {project: (the id of the event, when, its payload)}} of the events that tell of rows of another table, which are of no run: their fact is `what` and the number.

    Only if the row of the event, its key and its text name the same project and the same key. If not it is of nobody, and is missing where it was. One whose text cannot be read is one of its project that says nothing."""
    out, begin = {}, key("", None, kind, f"{what}-")
    for event_id, whose, its_key, at, text in db.execute("SELECT event_id, CAST(project_id AS BLOB), CAST(idempotency_key AS BLOB), CAST(recorded_at AS BLOB), CAST(record_json AS BLOB) FROM events WHERE type = ? AND instr(idempotency_key, ?) > 0", (kind, begin)):
        whose, at, its_key = ((x or b"").decode(errors="replace") for x in (whose, at, its_key))
        named, _, n = its_key.partition(begin)
        if whose != named or not re.fullmatch(r"[0-9]{1,18}", n):
            continue
        try:
            says = strictjson.loads((text or b"").decode())
        except ValueError:
            says = None
        if not isinstance(says, dict):
            out.setdefault(int(n), {})[whose] = (event_id, at, "unreadable")
        elif (says.get("project_id"), says.get("idempotency_key"), says.get("event_id")) == (whose, its_key, event_id):
            out.setdefault(int(n), {})[whose] = (event_id, at, says.get("payload"))
    return out


def receipts(db, project_id, closed=()):
    """For the dashboard only. End rows have no project id. Their events, written
    atomically with them, bind the run and numbered operation to the project.
    This establishes attribution only. The reader checks the actual verdict separately.
    """
    keys = {k for k, in db.execute("SELECT idempotency_key FROM events WHERE project_id = ? AND type IN ('usage.observed', 'gate.decision')", (project_id,))}

    # An implementation may predate the Journal and only have been released
    # after the upgrade. Closing events alone do not attest individual attempts.
    legacy = set(closed) - {r for r, in db.execute(
        "SELECT DISTINCT run_id FROM events WHERE project_id = ? AND run_id IS NOT NULL "
        "AND type NOT IN ('lease.released', 'run.finished')", (project_id,))}

    def recorded(run_id, kind, number):
        if kind == "attempt" and run_id in legacy:
            return True
        # review._end writes both receipts atomically. The usage event also
        # binds an end to this project, run and review number. This preserves
        # a rejection if the gate was lost. Only a matching gate can confirm
        # a positive result in the dashboard. No writer consults this reader.
        if kind == "review" and key(project_id, run_id, "usage.observed", f"review-{number}") in keys:
            return True
        event_type = "usage.observed" if kind == "attempt" else "gate.decision"
        return key(project_id, run_id, event_type, f"{kind}-{number}") in keys
    return recorded


def last_of(db, run_id, project_id) -> tuple[int, str]:
    """(the id of the last event of a run of this project, when it was written down): (0, "") if there is none, and no time if it is none."""
    n, at = db.execute("SELECT event_id, recorded_at FROM events WHERE run_id = ? AND project_id = ? ORDER BY event_id DESC LIMIT 1", (run_id, project_id)).fetchone() or (0, "")
    whole = re.sub(r"\.\d+Z$", "Z", at) if isinstance(at, str) else None  # the contract allows a part of a second, and the core writes none
    return n, whole if a_time(whole) else ""


def there_is(db, event_id) -> bool:
    return db.execute("SELECT 1 FROM events WHERE event_id = ?", (event_id,)).fetchone() is not None
