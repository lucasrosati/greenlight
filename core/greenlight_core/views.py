"""What the dashboard shows, worked out from the ledger, the Registry and the Journal (B5, C4; ADR-0004, ADR-0014; docs/dashboard.md).

Everything here only reads, and every answer is of one moment. A project whose records do not add up is said to be damaged, and nothing else is said of it: it hides none of the others.

What is not known is null and is counted as such: it is never 0, and a sum says how much is missing in it. Some things are never given: where a checkout is, who worked, and the reasons in the
ledger, which can name anything. What a reviewer found is a text of a model about code: it is given of synthetic projects only, whoever asks (ADR-0014, #57). Of the others there are counts.

Whether evidence counts is what the core recorded last. Nothing here looks at the work: no git runs, and no lock is taken.
"""
from __future__ import annotations

import collections
import contextlib
import datetime
import decimal
import math
import re
import sqlite3

from . import VERSION, attempts, checkpoints, checks, ids, journal, leases, providers, registry, review, sightings, strictjson, verification, worktrees

STATES = ("active", "interrupted", "blocked", "finished", "abandoned")
VERDICTS = ("pass", "fail", "inconclusive", "open")  # of a review. `open`: it has no end
ROLES = ("implementation", "review")
_DAYS = 366  # the most days that a chart gets


class Bad(ValueError):
    """What was asked is not a question that there is an answer to (400)."""


class Unknown(ValueError):
    """There is no such run (404). `head` says in which registry."""

    def __init__(self, head):
        super().__init__("no such run")
        self.head = head


# ------------------------------------------------------------------------------------------ what can be asked
_CRITERION = re.compile(r"AC[0-9]+")
_NUMBER = re.compile(r"0|[1-9][0-9]{0,15}")
_CURSOR = re.compile(r"0|[1-9][0-9]{0,18}")
_ASKED = {"project": re.compile(r"prj_[0-9a-hjkmnp-tv-z]{26}"), "run": leases._RUN_ID, "state": journal._words(*STATES, "none"), "lifecycle": journal._words(*journal.LIFECYCLES), "provider": journal._words(*journal.PROVIDERS), "since": journal.TIME, "until": journal.TIME,
          "type": journal._words(*journal.PAYLOADS), "after": _CURSOR, "before": _CURSOR, "limit": re.compile(r"[1-9][0-9]{0,2}"), "tz": re.compile(r"-?[0-9]{1,3}"), "journal": re.compile(r"[0-9a-f]{32}"), "ticket": re.compile(r"[1-9][0-9]{0,15}"), "verdict": journal._words(*VERDICTS), "role": journal._words(*ROLES), "skip": _NUMBER}


def asked(pairs, allowed) -> dict:
    """The parameters of a question, each once and as it can be. `type` can be there many times."""
    out = {}
    for name, value in pairs:
        if name not in allowed or name in out and name != "type":
            raise Bad(f"a parameter that is not one of {', '.join(allowed)}, or is there twice" if allowed else "this has no parameters")
        if not _ASKED[name].fullmatch(value) or name in ("after", "before") and int(value) >= 2 ** 63:
            raise Bad(f"{name} is not what it can be")
        if name == "type":
            out.setdefault(name, []).append(value)
        else:
            out[name] = int(value) if name in ("after", "before", "limit", "tz", "ticket", "skip") else value
    return out


# ------------------------------------------------------------------------------------------ numbers
def _total(made) -> dict:
    """What these sessions used, as far as it is known, and how many of them do not say."""
    ended = [a["end"]["usage"] for a in made if a["end"]]
    tokens, money = [u for u in ended if u["quality"] != "unknown"], [u for u in ended if u["cost_quality"] != "unknown"]
    cost = float(sum(decimal.Decimal(str(u["cost_usd"])) for u in money))
    if math.isinf(cost):  # what they said is more than a number of JSON can be: then the sum is not known
        money = []
    return {"sessions": len(made), "open": len(made) - len(ended), "tokens_unknown": len(ended) - len(tokens), "cost_unknown": len(ended) - len(money),
            "input_tokens": sum(u["input_tokens"] for u in tokens) if tokens else None, "output_tokens": sum(u["output_tokens"] for u in tokens) if tokens else None,
            "cost_usd": cost if money else None, "cost_quality": "estimated" if any(u["cost_quality"] == "estimated" for u in money) else "observed" if money else "unknown"}


def _of_ticket(p, run, provider) -> list | None:
    """What a provider did under this approval of the ticket, in any run: its attempts, and the reviews that it was asked for, as the core counts them before the next one. None if a part of it does not add up."""
    runs = [r for r in p.runs if r["ticket_approval"] == run["ticket_approval"]]
    if any(p.reviews[r["run_id"]] is None for r in runs):
        return None
    return [s for r in runs for s in (*r["made"], *_asked_somebody(p.reviews[r["run_id"]])) if s["provider"] == provider]


def _budgets(limits, provider, run, made, of_ticket) -> list[dict]:
    """What the configuration of the claim allows, and what is used of it. A session that does not say what it used counts for all that it was allowed, as attempts.py counts it: `reserved`."""
    out = []
    for scope, amounts in sorted(limits.get("budget", {}).get(provider, {}).items()):
        counted = {"attempt": made[-1:], "run": made, "ticket": of_ticket}[scope]
        for measure, most in sorted(amounts.items()):
            if counted is None:
                out.append({"scope": scope, "measure": measure, "limit": most, "used": None, "reserved": None, "unknown": 1})
                continue
            known = [attempts._MEASURES[measure](a["end"]["usage"]) if a["end"] else None for a in counted]
            reserved = [a[measure] for a, n in zip(counted, known) if n is None]
            used = [n for n in known if n is not None]
            out.append({"scope": scope, "measure": measure, "limit": most, "used": sum(used) if (used or not counted) and sum(used) < 2 ** 53 else None, "reserved": None if None in reserved else sum(reserved), "unknown": len(reserved)})
    return out


# ------------------------------------------------------------------------------------------ projects and runs
_OR_NONE = (int, type(None))
_END = {"outcome": str, "recorded_at": str, "reason": str, "exit": _OR_NONE, "duration_ms": _OR_NONE, "stopped": _OR_NONE, "turns": _OR_NONE, "usage": dict, "over": [str], "work": object, "printed": object}
_WORK = {"head": object, "branch": object, "commits": int, "changed": int, "added": int}
_WORKTREE = ("building", "ready", "removing", "removed")


def _sound(run, criteria) -> bool:
    """Whether everything that is shown of a run is what the core writes: a number, a time, an identifier or a known word. The database does not check that, and somebody else could have written in it."""
    limits = run["rec"]["limits"]
    return all(run["rec"]["agents"][who] in journal.PROVIDERS for who in ("implementer", "reviewer")) and all(rule.fullmatch(text) for rule, text in ((leases._RUN_ID, run["run_id"]), (journal.COMMIT, run["base_commit"]), (journal.HASH, run["spec_hash"]), (journal.HASH, run["effective_config_hash"]),
                                                        *((_CRITERION, c) for c in criteria))) \
        and all(map(journal.a_time, (run["claimed_at"], *(e["recorded_at"] for e in run["events"]), *(a["started_at"] for a in run["made"]), *(a["end"]["recorded_at"] for a in run["made"] if a["end"]), *((run["lease"]["heartbeat_at"], run["lease"]["expires_at"]) if run["lease"] else ())))) and all(a["provider"] in journal.PROVIDERS for a in run["made"]) \
        and all(strictjson.fits(n, int) for n in (run["issue"], limits["max_attempts"], limits["task_timeout_s"], *(a["timeout_s"] for a in run["made"]), *(n for a in run["made"] for n in (a["tokens"], a["cents"]) if n is not None))) \
        and all(who in journal.PROVIDERS and scope in ("attempt", "run", "ticket") and what in attempts._MEASURES and strictjson.fits(n, int) for who, scopes in limits.get("budget", {}).items() for scope, amounts in scopes.items() for what, n in amounts.items()) \
        and all(strictjson.fits(end, _END) and (end["work"] is None or strictjson.fits(end["work"], _WORK) and (end["work"]["head"] is None or isinstance(end["work"]["head"], str) and journal.COMMIT.fullmatch(end["work"]["head"])))
                and providers.sound(a["provider"], end["usage"]) and not journal._wrong("usage.observed", "usage.observed/1", {**end["usage"], "attempt": a["number"], "outcome": end["outcome"], "duration_ms": end["duration_ms"]}) for a in run["made"] if (end := a["end"]))


class _Project:
    """All there is of one project. `rec`, or `runs`, is None if it does not add up."""

    def __init__(self, store, project_id, told=None, strange=None):
        self.store, self.project_id = store, project_id
        self.others = (leases.strangers(store.db) if strange is None else strange).get(project_id, ())  # the runs that are of another one, whatever a row of them says
        self.rec = self.runs = None
        self.known = isinstance(project_id, str) and _ASKED["project"].fullmatch(project_id) is not None  # if not, it could be anything, also the alias of another one
        with contextlib.suppress(LookupError, TypeError, ValueError, AttributeError):  # whatever is wrong with what is stored of it, the others are shown
            if not self.known:
                raise LookupError("nothing can be asked for by this")
            self.rec = store.get(project_id, shown=True)
            made = collections.defaultdict(list)
            runs = leases.history(store.db, project_id, self.others)
            recorded = journal.receipts(store.db, project_id, {r["run_id"] for r in runs if r["state"] in leases.CLOSED})
            for a in attempts._made(store.db, "a.project_id = ?", project_id, recorded=recorded):
                made[a["run_id"]].append(a)
            then = {r: strictjson.loads(text) for r, text in store.db.execute("SELECT revision, record_json FROM project_revisions WHERE project_id = ?", (project_id,))}
            criteria = collections.defaultdict(list)
            for run_id, c in store.db.execute("SELECT run_id, criterion FROM claim_criteria WHERE project_id = ? ORDER BY seq", (project_id,)):
                criteria[run_id].append(c)
            runs = [{**r, "recorded": recorded, "made": made[r["run_id"]], "rec": then[r["revision"]], "criteria": criteria[r["run_id"]]} for r in runs]
            if all(_sound(r, r["criteria"]) for r in runs):
                self.runs = runs
        # history() orders claims oldest first. Compute this before applying any
        # date, verdict or page filter, and only among this project's claims.
        self.latest = {r["issue"]: r for r in self.runs or ()}
        self.verifications = {r["run_id"]: _verifications_of(store, r) for r in self.runs or ()}
        self.reviews = {r["run_id"]: _reviews_of(store, r) for r in self.runs or ()}  # None: those of this run do not add up
        try:
            # it has to be what the Journal tells of it: a row that is moved to another project or ticket says nothing there, and is missing where it was
            told = journal.told(store.db, "github.observed", "sighting") if told is None else told
            self.strange = {n: {p: says for p, says in its.items() if p != project_id} for n, its in told.items()}
            self.seen = sightings.of(store.db, project_id, self.strange, self.others) if sightings.news(store.db, project_id, self.strange, self.others) == {n: its[project_id] for n, its in told.items() if project_id in its} else None
        except registry.RegistryError:
            self.seen = None
        self.alias = self.rec["alias"] if self.rec else None

    def whose(self) -> dict:
        """An id that is none is not repeated: it could be anything."""
        return {"project_id": self.project_id if self.known else None, "alias": self.alias}

    def run(self, r) -> dict:
        ended = r["events"][-1]["recorded_at"] if r["state"] in leases.CLOSED else None
        lease, held = r["lease"], r["lease"] is not None and r["lease"]["holder"] is not None
        activity = [*r["made"], *(self.verifications[r["run_id"]] or ()), *(self.reviews[r["run_id"]] or ())]
        return {**self.whose(), "run_id": r["run_id"], "seq": r["seq"], "issue": r["issue"], "state": r["state"], "phase": journal.phase_of(self.store.db, r["run_id"]), "provider": r["rec"]["agents"]["implementer"], "claimed_at": r["claimed_at"], "ended_at": ended,
                "changed_at": max([r["events"][-1]["recorded_at"], *(a["started_at"] for a in activity), *(a["end"]["recorded_at"] for a in activity if a["end"])]),
                "attempts": len(r["made"]), "max_attempts": r["rec"]["limits"]["max_attempts"], "last_sign": lease and lease["heartbeat_at"], "expires_at": lease["expires_at"] if held else None, "late": held and lease["expires_at"] <= ids.now(), "usage": _total(r["made"]), "review_usage": None if (its := self.reviews[r["run_id"]]) is None else _total(_asked_somebody(its))}


def _reviews_of(store, run) -> list | None:
    """The reviews of a run, or None if they do not add up, have something in them that the core would not have written, or are of another ticket or approval than their claim."""
    try:
        made, ticket = review.of(store.db, run["run_id"], run["project_id"], run["recorded"]), {"issue": run["issue"], "spec_hash": run["spec_hash"], "approval": run["ticket_approval"]}
        good = all(r["manifest"]["ticket"] == ticket for r in made) and all(r["asked"].keys() == {"change", "text"} and all(x is None or strictjson.fits(x, {"sha256": str, "bytes": int}) for x in r["asked"].values()) for r in made) and all(journal.a_time(t) for r in made for t in (r["started_at"], *([r["end"]["recorded_at"]] if r["end"] else ()))) and all(r["provider"] in journal.PROVIDERS and _nobody(r) for r in made) and all(strictjson.fits(n, int) for r in made for n in (r["tokens"], r["cents"]) if n is not None) \
            and all(_proven(r) and not (r["end"] and journal._wrong("usage.observed", "usage.observed.review/1", {**r["end"]["usage"], "review": r["number"], "status": r["end"]["status"], "duration_ms": r["end"]["duration_ms"]})) for r in made)
        return made if good else None
    except (registry.RegistryError, LookupError, TypeError, ValueError, AttributeError):
        return None


def _nobody(r) -> bool:
    """Whether what it says of having asked nobody goes with its end: who was not asked said nothing and used nothing, and whoever was asked was given something."""
    end = r["end"]
    if end is None:
        return True
    if r["asked"]["text"]:
        return end["reason"] not in (worktrees.LARGE, worktrees.UNSEEN)
    return end["reason"] in (worktrees.LARGE, worktrees.UNSEEN, verification.GONE) and (end["said"], end["usage"]["quality"], end["usage"]["cost_quality"], end["duration_ms"]) == (None, "unknown", "unknown", None) and not end["alarm"] and not any(end["found"].values())


_PROVENANCE = {"base": journal.COMMIT, "head": journal.COMMIT, "manifest": journal.HASH, "verification_manifest": journal.HASH, "ticket": journal.HASH, "ticket_approval": journal.HASH, "project_approval": journal.HASH, "configuration": journal.HASH, "policy": journal.HASH, "skills": journal.HASH, "program": journal.HASH,
               "environment": journal.HASH, "arguments": journal.HASH}


def _provenance(r) -> dict:
    """What a review depends on, by digests, commits and numbers."""
    m = r["manifest"]
    return {"base": m["base_sha"], "head": m["head_sha"], "manifest": r["manifest_hash"], "verification_manifest": m["verification"]["manifest"], "ticket": m["ticket"]["spec_hash"], "ticket_approval": m["ticket"]["approval"], "project_approval": m["project_approval"],
            "configuration": m["configuration"]["effective_config_hash"], "policy": m["configuration"]["policy_hash"], "skills": m["skills"]["manifest"], "program": m["reviewer"]["program"], "environment": m["reviewer"]["environment"], "arguments": m["reviewer"]["arguments"],
            "verification": m["verification"]["number"], "attempt": m["attempt"], "rules": m["rules"]}


def _proven(r) -> bool:
    its = _provenance(r)
    return all(its[k] is None and k == "skills" or isinstance(its[k], str) and rule.fullmatch(its[k]) for k, rule in _PROVENANCE.items()) and all(strictjson.fits(its[k], int) for k in ("verification", "attempt", "rules"))


def _asked_somebody(reviews) -> list:
    """Where nobody was asked, nothing was used: that is no session."""
    return [r for r in reviews if r["asked"]["text"]]


def _projects(store, only=None) -> list:
    every = [p for p, in store.db.execute("SELECT project_id FROM projects UNION SELECT project_id FROM project_revisions")]
    told, strange = journal.told(store.db, "github.observed", "sighting"), leases.strangers(store.db)  # once for all of them
    found = [_Project(store, p, told, strange) for p in every if only in (None, p)]
    return sorted(found, key=lambda p: (p.alias is None, p.alias or str(p.project_id)))


def _within(at, q) -> bool:
    return q.get("since", "") <= at and ("until" not in q or at < q["until"])


def _open_then(r, q) -> bool:
    """Whether a run was open at some moment of the period."""
    return (r["state"] not in leases.CLOSED or q.get("since", "") <= r["events"][-1]["recorded_at"]) and ("until" not in q or r["claimed_at"] < q["until"])


def _runs(projects, q) -> list[dict]:
    """Runs that were open at some moment of the period, the last one first."""
    out = [p.run(r) for p in projects for r in p.runs or () if q.get("ticket") in (None, r["issue"]) and q.get("state") in (None, r["state"]) and _open_then(r, q)]
    return sorted((r for r in out if q.get("provider") in (None, r["provider"])), key=lambda r: -r["seq"])


def _sessions(projects, q) -> list[tuple]:
    """(project, run, session, its role) of the sessions of the period, by when it was known what they used; one that has no end yet, by when it began. A session is an attempt, or a review that somebody was asked for."""
    return [(p, r, a, role) for p in projects for r in p.runs or () if q.get("ticket") in (None, r["issue"]) and q.get("state") in (None, r["state"]) for role, made in (("implementation", r["made"]), ("review", _asked_somebody(p.reviews[r["run_id"]] or ()))) if q.get("role") in (None, role)
            for a in made if q.get("provider") in (None, a["provider"]) and _within(a["end"]["recorded_at"] if a["end"] else a["started_at"], q)]


def _uncounted(projects) -> int:
    """How many projects have sessions that are in no sum, because they do not add up."""
    return sum(p.runs is None or None in p.reviews.values() for p in projects)


def _by_role(sessions) -> dict:
    return {role: _total([a for _, _, a, its in sessions if its == role]) for role in ROLES}


def _days(sessions, q) -> list[dict]:
    """What was used on each day, as the clock of whoever asks says it (`tz`: minutes behind UTC, as a browser gives it)."""
    by = collections.defaultdict(list)
    for _, _, a, _ in sessions:
        at = datetime.datetime.strptime(a["end"]["recorded_at"] if a["end"] else a["started_at"], "%Y-%m-%dT%H:%M:%SZ") - datetime.timedelta(minutes=q.get("tz", 0))
        by[at.date().isoformat()].append(a)
    return [{"day": day, **_total(made)} for day, made in sorted(by.items())[-_DAYS:]]


# ------------------------------------------------------------------------------------------ the answers
def head(store) -> dict:
    """What every answer says: whose data this is, and up to where."""
    if store is None:
        return {"origin": "real", "journal": None, "last_event_id": 0, "now": ids.now(), "version": VERSION}
    mark = store.db.execute("SELECT value FROM meta WHERE key = 'origin'").fetchone()
    return {"origin": "synthetic" if mark == ("synthetic",) else "real", "journal": journal.name(store.db), "last_event_id": journal.following(store.db) - 1, "now": ids.now(), "version": VERSION}


def _attention(projects) -> list[dict]:
    """What waits for a person, or for somebody to go on."""
    out = []
    for p in projects:
        if p.rec is None or p.runs is None:
            out.append({**p.whose(), "what": "damaged", "run_id": None, "issue": None, "since": None})
        if p.rec and p.rec["lifecycle"] == "BLOCKED":
            out.append({**p.whose(), "what": "project-blocked", "run_id": None, "issue": None, "since": p.rec["updated_at"]})
        for r in (p.run(r) for r in p.runs or () if r["lease"]):
            what = r["state"] if r["state"] in ("blocked", "interrupted") else "late" if r["late"] else None
            if r["phase"] == "FAILED" and what != "blocked":
                what = "failed"
            if what:
                out.append({**p.whose(), "what": what, "run_id": r["run_id"], "issue": r["issue"], "since": r["changed_at"] if what != "late" else r["last_sign"]})
    return out


def summary(store, q) -> dict:
    projects = _projects(store, q.get("project")) if store else []
    runs, sessions = _runs(projects, q), _sessions(projects, q)
    now = [r for r in _runs(projects, {}) if r["state"] == "active"]
    return {"projects": {"total": len(projects), "damaged": sum(p.rec is None or p.runs is None for p in projects), "lifecycle": collections.Counter(p.rec["lifecycle"] for p in projects if p.rec)},
            "runs": {"total": len(runs), "state": collections.Counter(r["state"] for r in runs)}, "at_work": now, "attention": _attention(projects), "usage": _total([a for _, _, a, _ in sessions]), "roles": _by_role(sessions), "uncounted": _uncounted(projects), "days": _days(sessions, q),
            "recent": events(store, {**{k: v for k, v in q.items() if k in ("project", "since", "until")}, "limit": 12})["events"]}


def projects(store, q) -> dict:
    out = []
    for p in _projects(store, q.get("project")) if store else ():
        rec, runs = p.rec, [p.run(r) for r in p.runs or ()]
        if q.get("lifecycle") not in (None, rec and rec["lifecycle"]) or q.get("provider") not in (None, rec and rec["agents"]["implementer"]):
            continue
        out.append({**p.whose(), "damaged": rec is None or p.runs is None, **({} if rec is None else {
            "repo": rec["repo"]["canonical_remote"], "provisional": rec["repo"]["provisional"], "base_branch": rec["base_branch"], "lifecycle": rec["lifecycle"], "onboarding": rec["onboarding"]["state"], "doctor": rec["onboarding"]["doctor"]["status"], "doctor_at": rec["onboarding"]["doctor"]["observed_at"],
            "blocked_reasons": len(rec["blocked_reasons"]), "profile": rec["config"]["profile"], "configured": rec["config"]["effective_config_hash"] is not None, "agents": rec["agents"],
            "limits": {k: rec["limits"][k] for k in ("max_attempts", "task_timeout_s")}, "budget": rec["limits"].get("budget", {}), "registered_at": rec["created_at"], "revision": rec["revision"],
            "runs": collections.Counter(r["state"] for r in runs), "open_run": next((r for r in runs if r["state"] not in leases.CLOSED), None), "last_run_at": max((r["changed_at"] for r in runs), default=None), "usage": _total([a for r in p.runs or () for a in r["made"]]), "review_usage": None if None in p.reviews.values() else _total([a for its in p.reviews.values() for a in _asked_somebody(its)])})})
    return {"projects": out}


def runs(store, q) -> dict:
    every = _projects(store, q.get("project")) if store else []
    found = _runs(every, q)
    page = [r for r in found if r["seq"] < q.get("before", 2 ** 63)]
    limit = q.get("limit", 50)
    return {"runs": page[:limit], "damaged": sum(p.runs is None for p in every), "total": len(found), "next": page[limit - 1]["seq"] if len(page) > limit else None}


# ------------------------------------------------------------------------------------------ whether evidence counts
def _observations(store, run) -> tuple:
    """The recorded selection, its gate receipts, and any later observation of the work.
    Event ids order observations even in the same second. A halt alone selects no result.
    """
    phase = why = halt = None
    gates = {}
    for row in journal.read(store.db, store.validator, limit=500, newest=True, project_id=run["project_id"], run_id=run["run_id"], kinds=["phase.transition", "checkpoint.written", "gate.decision"]):
        e = row["event"]
        if e is None:
            if phase is None:
                return None, None, {}, None
            break
        what = e["payload"]
        if e["type"] == "gate.decision":
            gates.setdefault((what["gate"], what["number"]), what)
        elif phase is None and e["type"] == "phase.transition" and what["to"] not in ("BLOCKED", "FAILED"):
            phase, why = what["to"], what["reason"]
        elif phase is None and halt is None and e["type"] == "checkpoint.written" and what["classification"] in ("BLOCKED", "INTERRUPTED"):
            halt = e["event_id"]
    if halt is not None:
        try:
            kept = checkpoints.of(store, run, run["made"], shown=True, recorded=run["recorded"])
            halt = next(c for c in kept if c["event_id"] == halt)
        except (registry.RegistryError, StopIteration):
            return None, None, {}, None
    elif run["state"] == "blocked":
        return None, None, {}, None  # the work at the stop was never recorded
    return phase, why, gates, halt


def _moved(x) -> bool:
    return bool(x["end"]) and x["end"]["reason"] == verification.MOVED


def _revision(x) -> int | None:
    """Of which revision of the configuration a verification or a review is."""
    its = c.get("revision") if isinstance(c := x["manifest"].get("configuration"), dict) else None
    return its if strictjson.fits(its, int) else None


def _over(x, now) -> bool:
    """Whether it is of a configuration that is over: the revision only goes up, so that one is not back again."""
    return None not in (_revision(x), now) and _revision(x) < now


def _in_force(store, run, those) -> tuple:
    """The latest application and whether its order relative to the results is ambiguous.
    The clock has only seconds. A MOVED result or a new manifest supplies independent evidence.
    """
    latest = registry.shown_config(store.db, run["project_id"])
    if not latest:
        return None, False
    revision, at = latest
    earlier = [x for x in those if _over(x, revision)]
    tied = bool(earlier) and all(x["end"] and x["end"]["recorded_at"] == at and not _moved(x) for x in earlier)
    return revision, tied and not any(_revision(x) == revision for x in those)


def _left(run) -> tuple:
    """(the last commit that an attempt of a run is known to have left, whether the last attempt left that and nothing else, whether it is known what the last attempt left). While one goes on, or if nobody saw what it left, it is not."""
    works = [a["end"] and a["end"]["work"] for a in run["made"]]
    known, last = next((w for w in reversed(works) if w), None), works[-1] if works else None
    return known and known["head"], bool(last) and not last["changed"] and not last["added"], bool(last and last["head"])


def _selected(run, verifications, reviews, phase, why, now) -> tuple:
    """Candidate numbers from the recorded transitions. Only _counting may confirm them."""
    about = lambda v: (v["manifest"]["head_sha"], v["manifest"]["attempt"])
    # of those that looked at the same work with other inputs, an earlier one can count again when they are back, and no event tells of that. Of each manifest it is the last one: the core goes by no other
    alike = {v["manifest_hash"]: v["number"] for v in verifications or () if about(v) == about(verifications[-1]) and not _over(v, _revision(verifications[-1]))}
    back = [v["number"] for v in verifications or () if v["number"] in alike.values() and not _over(v, now)]  # and which of them can be
    commit, whole, _ = _left(run)
    # what a review found stays so for its commit, whoever would look at it now and whatever became of the verification (review._following). Of other work it says nothing
    stays = {r["number"]: True for r in reviews or () if review._wrong(r) and r["manifest"]["head_sha"] == commit} if whole and (phase in ("IMPLEMENTED", "VERIFYING", "REVIEWING") or why == f"attempt {run['made'][-1]['number']} began") else {}  # also if the last attempt implemented nothing, and left it as it was
    if phase == "REVIEWING":  # of the others only the last one can be of exactly this, and it names its verification
        if not reviews:
            return dict.fromkeys(alike.values()) or None, None
        last, its = reviews[-1], reviews[-1]["manifest"]["verification"]
        if _moved(last) and why != journal.REVIEW_OF_THIS:
            return dict.fromkeys(back) if verifications else None, {**({} if _over(last, now) else {last["number"]: None}), **stays}  # it was so when it ended. If that is back the core goes by it, and writes nothing down
        return {its["number"]: True} if any((v["number"], v["manifest_hash"]) == (its["number"], its["manifest"]) for v in verifications or ()) else dict.fromkeys(alike.values()) or None, {**stays, last["number"]: True}
    going_on = {verifications[-1]["number"]: True} if verifications and not verifications[-1]["end"] else None  # until it has an end the core goes by no other one
    if phase == "VERIFYING":
        # one that says itself that something was changed was right when it ended. If that is back the core goes by it, a failure too, and writes nothing down
        sure = len(alike) == 1 and (not _moved(verifications[-1]) or why in (journal.OF_THIS, journal.REVIEW_OVER))
        return (going_on or (dict.fromkeys(alike.values(), True) if sure else dict.fromkeys(back))) if verifications else None, stays
    # work that is not committed has no phase for its diagnosis. That the core found other inputs since is not in its events, so it is never said that one counts
    diagnosis = phase == "IMPLEMENTED" and bool(verifications) and about(verifications[-1]) == (None, run["made"][-1]["number"] if run["made"] else None)
    return dict.fromkeys(going_on or back) if diagnosis else {}, stays


def _counting(store, run, verifications, reviews) -> tuple:
    """Recorded relevance, separate from the current availability of a file and from approval.
    True requires a named observation. False means superseded. None means the ledger cannot say.
    """
    phase, why, gates, halt = _observations(store, run)
    if phase is None:
        return None, None
    now, tied = _in_force(store, run, (*(verifications or ()), *(reviews or ())))
    v, r = _selected(run, verifications, reviews, phase, why, None if tied else now)
    commit, whole, _ = _left(run)

    def confirmed(kind, rows, selected):
        if selected is None:
            return None
        out = {}
        for x in rows or ():
            m, end, number = x["manifest"], x["end"], x["number"]
            if number not in selected:
                continue
            gate = gates.get((kind, number))
            warning = kind == "review" and review._wrong(x)
            if halt and (m["fingerprint"] != halt["fingerprint"] or m["head_sha"] and m["head_sha"] != halt["git"]["head_sha"]):
                continue
            if _over(x, now) and not warning:
                if tied:
                    out[number] = None
                continue
            missing_end = not end and (
                gate or run["state"] in leases.CLOSED
                or kind == "review" and run["recorded"](run["run_id"], kind, number)
                or kind == "verification" and any(x["manifest"]["verification"]["number"] == number for x in reviews or ())
            )
            if missing_end or end and (not gate or (gate["manifest"], gate["status"]) != (x["manifest_hash"], end["status"])):
                out[number] = None
            elif not warning and (not run["made"] or m["attempt"] != run["made"][-1]["number"]
                                  or m["head_sha"] and (not whole or commit != m["head_sha"])):
                out[number] = None
            elif not warning and why.startswith(kind + " ") and why != f"{kind} {number} began":
                out[number] = None
            else:
                out[number] = selected[number]
        return out

    v, r = confirmed("verification", verifications, v), confirmed("review", reviews, r)
    for item in reviews or ():
        if (r or {}).get(item["number"]) and item["end"] and item["end"]["status"] == "pass":
            link = item["manifest"]["verification"]
            if not (v or {}).get(link["number"]):
                r[item["number"]] = None  # no confirmed verification for this review
    return v, r


def _kept(look) -> str:
    """Whether what was kept is there and is what it was: `there`, `gone` (also if it is something else now), or `unread` if this computer could not say."""
    try:
        return "there" if look() else "gone"
    except worktrees.Unavailable:
        return "unread"


def _proof(store, run, x, known, kept) -> dict:
    """`counts`: whether the core went by it when it recorded something of the run last, or, of a review that found something, whether the work is still the commit that it is of; null if the records do not say. `evidence`: null while there is no end."""
    return {"counts": None if known is None else known.get(x["number"], False), "evidence": kept(store, run, x) if x["end"] else None}


def _of_verification(store, run, v) -> str:
    """Also `none`, or `part` if some of the checks left nothing, or it was not theirs any more when the core looked."""
    with_some = [c for c in v["end"]["checks"] if c["evidence"]]
    if not with_some:
        return "gone" if any(c["reason"] == verification.MOVED for c in v["end"]["checks"]) else "none"
    said = _kept(lambda: all(verification._record(store, run, v, c) for c in with_some))
    return "part" if said == "there" and len(with_some) < len(v["end"]["checks"]) else said


def _of_review(store, run, r) -> str:
    return _kept(lambda: review._record(store, run, r) is not None)


def _review(p, run, r, known) -> dict:
    """A review for a table: whose, what it said, and what it depends on. No text of it."""
    end = r["end"]
    proof = _proof(p.store, run, r, known, _of_review)
    if end and end["status"] == "pass" and proof["counts"]:
        number = r["manifest"]["verification"]["number"]
        linked = next((c for c in p.verifications[run["run_id"]] or () if c["number"] == number), None)
        if not linked or not linked["end"] or _of_verification(p.store, run, linked) != "there":
            proof["verification_missing"] = True
    return {**p.whose(), "run_id": run["run_id"], "issue": run["issue"], "seq": r["seq"], "number": r["number"], "provider": r["provider"], "started_at": r["started_at"], "asked": bool(r["asked"]["text"]),
            **({k: end[k] for k in ("status", "said", "reason", "alarm", "found", "duration_ms", "recorded_at", "usage")} if end else dict.fromkeys(("status", "said", "reason", "alarm", "found", "duration_ms", "recorded_at", "usage"))),
            **proof, "provenance": _provenance(r)}


def _verifications_of(store, run) -> list | None:
    """The verifications of a run, or None if they do not add up, or have something in them that the core would not have written. Every page goes by this one."""
    try:
        made = verification.of(store.db, run["run_id"], run["project_id"], run["recorded"])
        ended = [v["end"] for v in made if v["end"]]
        good = all(map(journal.a_time, (*(v["started_at"] for v in made), *(end["recorded_at"] for end in ended)))) and all(v["manifest"]["head_sha"] is None or journal.COMMIT.fullmatch(v["manifest"]["head_sha"]) for v in made) \
            and all(_CRITERION.fullmatch(c) for end in ended for c in end["matrix"]) and all(re.fullmatch(checks.NAME, c["id"]) for end in ended for c in end["checks"])
        return made if good else None
    except (registry.RegistryError, LookupError, TypeError):
        return None


def _verifications(store, run, found, known) -> list:
    """Each verification of a run, with what it says of each criterion."""
    return [{"number": v["number"], "head_sha": v["manifest"]["head_sha"], "started_at": v["started_at"], "recorded_at": v["end"] and v["end"]["recorded_at"], "status": v["end"] and v["end"]["status"], "reason": v["end"] and v["end"]["reason"],
             "criteria": {c: m["result"] for c, m in v["end"]["matrix"].items()} if v["end"] else {}, "checks": [{k: c[k] for k in ("id", "adapter", "result", "reason")} for c in v["end"]["checks"]] if v["end"] else [], **_proof(store, run, v, known, _of_verification)} for v in found]


def _warnings(p, run) -> tuple[set, bool]:
    """Rejected commits and unreadable reviews under this ticket approval.
    A failure or alarm belongs to its subject across runs. Other verdicts do not.
    """
    ticket = {"issue": run["issue"], "spec_hash": run["spec_hash"], "approval": run["ticket_approval"]}
    every = [p.reviews[r["run_id"]] for r in p.runs if r["ticket_approval"] == run["ticket_approval"]]
    rejected = {head for some in every for r in some or () if review._wrong(r)
                for subject, head in [review._subject(r["manifest"])] if subject == ticket}
    closed = {r["run_id"] for r in p.runs if r["state"] in leases.CLOSED}
    missing = any(not r["end"] and (r["run_id"] in closed or run["recorded"](r["run_id"], "review", r["number"])) for some in every for r in some or ())
    return rejected, None in every or missing


def _looked_at(p, r) -> tuple:
    """Return the records of this run and their relevance to the ticket's latest claim."""
    made, its = p.verifications[r["run_id"]], p.reviews[r["run_id"]]
    latest = p.latest[r["issue"]]
    if latest["run_id"] != r["run_id"]:
        # A newer claim supersedes earlier evidence even if its number, timestamp
        # and commit are identical. The original verdict and files remain history.
        commit, whole, _ = _left(latest)
        warnings = {}
        if whole and (r["ticket_approval"], r["spec_hash"]) == (latest["ticket_approval"], latest["spec_hash"]):
            warnings = {x["number"]: True for x in its or () if review._wrong(x) and x["manifest"]["head_sha"] == commit}
        return made, its, {}, warnings
    v, n = _counting(p.store, r, made, its)
    if n and its:
        rejected, unreadable = _warnings(p, r)
        for x in its:
            if n.get(x["number"]) and x["end"] and x["end"]["status"] == "pass":
                if x["manifest"]["head_sha"] in rejected:
                    n[x["number"]] = False
                elif unreadable:
                    n[x["number"]] = None
    return made, its, v, n


def reviews(store, q) -> dict:
    """The reviews of the period, by when they ended, or began if they have no end; the last one first."""
    every, found = _projects(store, q.get("project")) if store else [], []
    for p in every:
        for r in p.runs or ():
            if q.get("ticket") in (None, r["issue"]) and p.reviews[r["run_id"]]:
                found += [(p, r, x) for x in p.reviews[r["run_id"]] if q.get("provider") in (None, x["provider"]) and q.get("verdict") in (None, x["end"]["status"] if x["end"] else "open") and _within(x["end"]["recorded_at"] if x["end"] else x["started_at"], q)]
    found.sort(key=lambda x: -x[2]["seq"])
    page = [x for x in found if x[2]["seq"] < q.get("before", 2 ** 63)]
    limit = q.get("limit", 50)
    return {"reviews": [_review(p, r, x, _looked_at(p, r)[3]) for p, r, x in page[:limit]], "total": len(found), "next": page[limit - 1][2]["seq"] if len(page) > limit else None, "damaged": _uncounted(every)}


def _seen(x, last) -> dict:
    """When it was seen, and whether something happened in the run of its ticket since (`last`: the id of its last event). Null if it is not known what became of its runs."""
    return {"seen_at": x["seen_at"], "before": None if last is None else x["after"] < last}


def _pull(x, last, p, run, made, its, v, n) -> dict:
    """Classify the exact observed PR commit. No phase or file alone can attest a PASS."""
    commit, _, told = _left(run) if run else (None, False, True)
    done = {commit}
    # On the path past a holding verification, review.stage may fail on another
    # run's unreadable reviews. It need not read them before verification.
    rejected, unreadable = _warnings(p, run) if run else (set(), False)
    implemented = any(checkpoints.implements(a) and a["end"]["work"]["commits"] and a["end"]["work"]["head"] == commit for a in run["made"]) if run else False
    verified, reviewed, failed, missing = set(), set(), set(), set()
    for c in made or ():
        if not (v or {}).get(c["number"]) or not c["end"]:
            continue
        sha = c["manifest"]["head_sha"]
        if c["end"]["status"] == "fail":
            failed.add(sha)
        elif c["end"]["status"] == "pass":
            (verified if _of_verification(p.store, run, c) == "there" else missing).add(sha)
    for r in its or ():
        if not r["end"] or r["end"]["status"] != "pass" or not (n or {}).get(r["number"]):
            continue
        sha = r["manifest"]["head_sha"]
        (reviewed if sha in verified and _of_review(p.store, run, r) == "there" else missing).add(sha)
    uncertain = {c["manifest"]["head_sha"] for c in made or () if v is None or v.get(c["number"], False) is None}
    uncertain.update(r["manifest"]["head_sha"] for r in its or () if n is None or n.get(r["number"], False) is None)
    heads = [("found", rejected), ("unsure", {x["commit"]} if unreadable else set()),
             ("failed", failed), ("unsure", missing | uncertain | (done if made is None and v is None else set())),
             ("reviewed", reviewed), ("verified", verified), ("implemented" if implemented else "observed", done)]
    return {"number": x["number"], "state": x["state"], "checks": x["checks"], "head_sha": x["commit"], **_seen(x, last), "commit_is": None if run is None else next((what for what, those in heads if x["commit"] in those), "another" if told else "unknown")}


def tickets(store, q) -> dict:
    """Every ticket that there was a run for, or that was seen on GitHub: an Issue of one project, with its pull requests and its last run. What was touched last comes first."""
    every, found = _projects(store, q.get("project")) if store else [], []
    for p in every:
        by, seen = collections.defaultdict(list), collections.defaultdict(list)
        for r in p.runs or ():
            by[r["issue"]].append(r)
        for x in (p.seen or {}).values():
            seen[x["issue"]].append(x)
        looked = sightings.looked(store.db, p.project_id, *(q[k] if k in q else end for k, end in (("since", ""), ("until", "9"))), p.strange, p.others) if seen else ()
        for issue in sorted(by.keys() | seen.keys()):
            its, last = seen[issue], (by[issue] or [None])[-1]
            shown = last and p.run(last)
            changed = max([x["since"] for x in its] + ([shown["changed_at"], journal.last_of(store.db, last["run_id"], p.project_id)[1]] if last else []))
            who = {r["rec"]["agents"]["implementer"] for r in by[issue]} | {x["provider"] for r in by[issue] for x in p.reviews[r["run_id"]] or ()}
            there = issue in looked or any(_open_then(r, q) for r in by[issue])
            if q.get("ticket") in (None, issue) and q.get("state") in (None, last["state"] if last else "damaged" if p.runs is None else "none") and (q.get("provider") is None or q["provider"] in who) and there:
                found.append((changed, p, issue, its, by[issue], shown))
    found.sort(key=lambda x: (x[0], x[2]), reverse=True)
    out, start, limit = [], q.get("skip", 0), q.get("limit", 50)
    for changed, p, issue, its, its_runs, shown in found[start:start + limit]:
        last = its_runs[-1] if its_runs else None
        made, judged, v, n = _looked_at(p, last) if last else (None, None, None, None) if p.runs is None else ([], [], None, None)
        known, then = next((x for x in its if x["kind"] == "issue"), None), None if p.runs is None else journal.last_of(store.db, last["run_id"], p.project_id)[0] if last else 0
        out.append({**p.whose(), "issue": issue, "changed_at": changed, "seen": known and {"state": known["state"], **_seen(known, then)},
                    "pulls": None if p.seen is None else [_pull(x, then, p, last, made, judged, v, n) for x in sorted(its, key=lambda x: -x["number"]) if x["kind"] == "pull"], "runs": None if p.runs is None else len(its_runs), "run": shown,
                    "verification": None if not made else {"number": made[-1]["number"], "head_sha": made[-1]["manifest"]["head_sha"], "status": made[-1]["end"] and made[-1]["end"]["status"], **_proof(store, last, made[-1], v, _of_verification)}, "verification_damaged": made is None,
                    "review": None if not judged else {"head_sha": judged[-1]["manifest"]["head_sha"], **{k: x for k, x in _review(p, last, judged[-1], n).items() if k in ("number", "provider", "status", "alarm", "found", "counts", "evidence", "verification_missing")}}, "review_damaged": judged is None})
    return {"tickets": out, "total": len(found), "next": start + limit if len(found) > start + limit else None, "damaged": sum(p.runs is None or p.seen is None or None in p.reviews.values() for p in every)}


def run(store, run_id) -> dict:
    row = store and store.db.execute("SELECT project_id FROM claims WHERE run_id = ?", (run_id,)).fetchone()
    if not row:
        raise Unknown(head(store))
    synthetic, p = head(store)["origin"] == "synthetic", _Project(store, row[0])
    r = next((r for r in p.runs or () if r["run_id"] == run_id), None)
    if not r:  # with runs that add up, it is not one of them, whatever its row says: then nobody knows whose it is
        return {**(p.whose() if p.runs is None else dict.fromkeys(p.whose())), "run_id": run_id, "damaged": True}
    try:
        kept = [{**{k: c[k] for k in ("checkpoint_id", "event_id", "classification", "phase", "attempt", "created_at", "gates")}, "head_sha": c["git"]["head_sha"], **{k: c["git"]["uncommitted"][k] for k in ("changed_files", "untracked_files")}, "pending_criteria": c["work"]["pending_criteria"]}
                for c in checkpoints.of(store, r, r["made"], shown=True, recorded=r["recorded"])]
        kept = kept if all(journal.a_time(c["created_at"]) for c in kept) else None
    except registry.RegistryError:
        kept = None
    made, its, v, n = _looked_at(p, r)
    reviewer = r["rec"]["agents"]["reviewer"]
    worktree = store.db.execute("SELECT status FROM worktree_events WHERE run_id = ? AND project_id = ? ORDER BY seq DESC LIMIT 1", (run_id, p.project_id)).fetchone()
    return {**p.run(r), "damaged": False, "base_commit": r["base_commit"], "spec_hash": r["spec_hash"], "config_hash": r["effective_config_hash"], "criteria": r["criteria"],
            "worktree": worktree and (worktree[0] if worktree[0] in _WORKTREE else "damaged"), "timeout_s": r["rec"]["limits"]["task_timeout_s"], "checkpoints": kept, "verifications": None if made is None else _verifications(store, r, made, v),
            # the text of a finding is given of a synthetic project, and of no other one (#57)
            "reviews": None if its is None else [{**_review(p, r, x, n), "findings": review.findings(store, r, x) if synthetic and x["end"] and _of_review(store, r, x) == "there" else None} for x in its], "findings_shown": synthetic,
            "sessions": [{"number": a["number"], "provider": a["provider"], "started_at": a["started_at"], "timeout_s": a["timeout_s"], "allowed_tokens": a["tokens"], "allowed_cents": a["cents"],
                          **{k: a["end"] and a["end"][k] for k in ("outcome", "recorded_at", "exit", "duration_ms", "usage")}, "work": a["end"] and a["end"]["work"] and {k: a["end"]["work"][k] for k in ("commits", "changed", "added")}} for a in r["made"]],
            "budgets": _budgets(r["rec"]["limits"], r["rec"]["agents"]["implementer"], r, r["made"], [a for other in p.runs if other["ticket_approval"] == r["ticket_approval"] for a in other["made"] if a["provider"] == r["rec"]["agents"]["implementer"]]),
            "review_budgets": None if its is None else _budgets(r["rec"]["limits"], reviewer, r, _asked_somebody(its), _of_ticket(p, r, reviewer)),
            "events": events(store, {"run": run_id, "project": p.project_id, "limit": 500})["events"]}


def events(store, q) -> dict:
    """The newest first, unless they are asked for from a cursor on (`after`)."""
    limit = q.get("limit", 100)
    found = store and journal.read(store.db, store.validator, after=q.get("after", 0), before=q.get("before"), limit=limit + 1, newest="after" not in q, project_id=q.get("project"), run_id=q.get("run"), kinds=q.get("type"), since=q.get("since"), until=q.get("until"), issue=q.get("ticket")) or []
    return {"events": with_alarms(store, found[:limit]), "next": found[limit - 1]["event_id"] if len(found) > limit else None}


def with_alarms(store, found) -> list[dict]:
    """Next to the event of a review: whether that said that something is wrong. The event has only what it found, which can be nothing then, and the core waits for a person all the same. None if its record does not add up."""
    known = {}
    for e in found:
        payload = e["event"]["payload"] if e["event"] and e["event"]["type"] == "gate.decision" else {}
        if payload.get("gate") == "review":
            run_id = e["event"]["run_id"]
            if run_id not in known:
                try:
                    known[run_id] = {(r["number"], r["manifest_hash"], r["end"]["status"]): r["end"]["alarm"] for r in review.of(store.db, run_id, e["event"]["project_id"]) if r["end"]}
                except registry.RegistryError:
                    known[run_id] = {}
            e["alarm"] = known[run_id].get((payload["number"], payload["manifest"], payload["status"]))
    return found


def usage(store, q) -> dict:
    every = _projects(store, q.get("project")) if store else []
    sessions = _sessions(every, q)

    def by(what):
        groups = collections.defaultdict(list)
        for p, r, a, role in sessions:
            groups[what(p, a, role)].append(a)
        return groups
    roles = _by_role(sessions)
    return {"total": _total([a for _, _, a, _ in sessions]), "roles": [{"role": n, **roles[n]} for n in ROLES if q.get("role") in (None, n)], "days": _days(sessions, q), "damaged": _uncounted(every),
            "projects": [{"project_id": i, "alias": alias, **_total(made)} for (alias, i), made in sorted(by(lambda p, a, _: (p.alias, p.project_id)).items())],
            "providers": [{"provider": n, "role": role, **_total(made)} for (n, role), made in sorted(by(lambda _, a, role: (a["provider"], role)).items())],
            "models": [{"provider": n, "model": m, "role": role, **_total(made)} for (n, role, m), made in sorted(by(lambda _, a, role: (a["provider"], role, a["end"]["usage"]["model"] if a["end"] else None)).items(), key=repr)],
            "sessions": [{**p.whose(), "run_id": r["run_id"], "issue": r["issue"], "role": role, "number": a["number"], "provider": a["provider"], "started_at": a["started_at"], "outcome": a["end"] and a["end"]["outcome" if role == "implementation" else "status"], "usage": a["end"] and a["end"]["usage"]}
                         for p, r, a, role in sorted(sessions, key=lambda x: (x[2]["started_at"], x[1]["seq"], x[3], x[2]["number"]), reverse=True)[:q.get("limit", 100)]]}


_PERIOD = ("since", "until")
ANSWERS = {"/api/summary": (summary, ("project", *_PERIOD, "tz")), "/api/projects": (projects, ("project", "lifecycle", "provider")), "/api/tickets": (tickets, ("project", "ticket", "state", "provider", *_PERIOD, "skip", "limit")),
           "/api/runs": (runs, ("project", "ticket", "state", "provider", *_PERIOD, "before", "limit")), "/api/reviews": (reviews, ("project", "ticket", "provider", "verdict", *_PERIOD, "before", "limit")),
           "/api/events": (events, ("project", "ticket", "run", "type", *_PERIOD, "after", "before", "limit")), "/api/usage": (usage, ("project", "ticket", "state", "provider", "role", *_PERIOD, "tz", "limit"))}


@contextlib.contextmanager
def looking(path, validator):
    """A Reader at one moment, or None while there is no Registry."""
    try:
        store = registry.Reader(path, validator)
    except registry.NotFound:
        yield None
        return
    with contextlib.closing(store):
        store.db.execute("BEGIN")
        try:
            if journal.name(store.db) is None:  # it gets its new tables, and a name, from any command that opens it to write. This one never does
                raise registry.RegistryError("this registry was last used by an earlier version of Greenlight: `greenlight projects list` brings it up to date, and then the dashboard can read it")
            yield store
        finally:
            with contextlib.suppress(sqlite3.Error):
                store.db.execute("ROLLBACK")


def answer(path, validator, where, pairs) -> dict | None:
    """The answer to one question, or None if nobody can ask that."""
    with looking(path, validator) as store:
        if where in ANSWERS:
            ask, allowed = ANSWERS[where]
            return {**head(store), **ask(store, asked(pairs, allowed))}
        if where.startswith("/api/runs/") and leases._RUN_ID.fullmatch(run_id := where.removeprefix("/api/runs/")):
            asked(pairs, ())
            return {**head(store), **run(store, run_id)}
    return None
