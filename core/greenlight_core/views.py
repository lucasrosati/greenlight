"""What the dashboard shows, worked out from the ledger, the Registry and the Journal (B5; ADR-0004; docs/dashboard.md).

Everything here only reads, and every answer is of one moment. A project whose records do not add up is said to be damaged, and nothing else is said of it: it hides none of the others.

What is not known is null and is counted as such: it is never 0, and a sum says how much is missing in it. Some things are never given: where a checkout is, who worked, and the reasons in the
ledger, which can name anything.
"""
from __future__ import annotations

import collections
import contextlib
import datetime
import decimal
import math
import re
import sqlite3

from . import VERSION, attempts, checkpoints, checks, ids, journal, leases, providers, registry, strictjson, verification

STATES = ("active", "interrupted", "blocked", "finished", "abandoned")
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
_ASKED = {"project": re.compile(r"prj_[0-9a-hjkmnp-tv-z]{26}"), "run": leases._RUN_ID, "state": journal._words(*STATES), "lifecycle": journal._words(*journal.LIFECYCLES), "provider": journal._words(*journal.PROVIDERS), "since": journal.TIME, "until": journal.TIME,
          "type": journal._words(*journal.PAYLOADS), "after": _NUMBER, "before": _NUMBER, "limit": re.compile(r"[1-9][0-9]{0,2}"), "tz": re.compile(r"-?[0-9]{1,3}"), "journal": re.compile(r"[0-9a-f]{32}")}


def asked(pairs, allowed) -> dict:
    """The parameters of a question, each once and as it can be. `type` can be there many times."""
    out = {}
    for name, value in pairs:
        if name not in allowed or name in out and name != "type":
            raise Bad(f"a parameter that is not one of {', '.join(allowed)}, or is there twice" if allowed else "this has no parameters")
        if not _ASKED[name].fullmatch(value):
            raise Bad(f"{name} is not what it can be")
        if name == "type":
            out.setdefault(name, []).append(value)
        else:
            out[name] = int(value) if name in ("after", "before", "limit", "tz") else value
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


def _budgets(limits, provider, run, made, of_ticket) -> list[dict]:
    """What the configuration of the claim allows, and what is used of it. A session that does not say what it used counts for all that it was allowed, as attempts.py counts it: `reserved`."""
    out = []
    for scope, amounts in sorted(limits.get("budget", {}).get(provider, {}).items()):
        counted = {"attempt": made[-1:], "run": made, "ticket": of_ticket}[scope]
        for measure, most in sorted(amounts.items()):
            known = [attempts._MEASURES[measure](a["end"]["usage"]) if a["end"] else None for a in counted]
            reserved = [a[measure] for a, n in zip(counted, known) if n is None]
            used = [n for n in known if n is not None]
            out.append({"scope": scope, "measure": measure, "limit": most, "used": sum(used) if (used or not counted) and sum(used) < 2 ** 53 else None, "reserved": None if None in reserved else sum(reserved), "unknown": len(reserved)})
    return out


# ------------------------------------------------------------------------------------------ projects and runs
_OR_NONE = (int, type(None))
_END = {"outcome": str, "recorded_at": str, "reason": str, "exit": _OR_NONE, "duration_ms": _OR_NONE, "stopped": _OR_NONE, "turns": _OR_NONE, "usage": dict, "over": [str], "work": object, "printed": object}
_WORK = {"head": object, "branch": object, "commits": int, "changed": int, "added": int}


def _sound(run, criteria) -> bool:
    """Whether everything that is shown of a run is what the core writes: a number, a time, an identifier or a known word. The database does not check that, and somebody else could have written in it."""
    limits = run["rec"]["limits"]
    return all(rule.fullmatch(text) for rule, text in ((journal.COMMIT, run["base_commit"]), (journal.HASH, run["spec_hash"]), (journal.HASH, run["effective_config_hash"]), (journal.TIME, run["claimed_at"]), *((journal.TIME, e["recorded_at"]) for e in run["events"]),
                                                        *((_CRITERION, c) for c in criteria), *((journal.TIME, a["started_at"]) for a in run["made"]))) \
        and all(strictjson.fits(n, int) for n in (run["issue"], limits["max_attempts"], limits["task_timeout_s"], *(a["timeout_s"] for a in run["made"]), *(n for a in run["made"] for n in (a["tokens"], a["cents"]) if n is not None))) \
        and all(who in journal.PROVIDERS and scope in ("attempt", "run", "ticket") and what in attempts._MEASURES and strictjson.fits(n, int) for who, scopes in limits.get("budget", {}).items() for scope, amounts in scopes.items() for what, n in amounts.items()) \
        and all(strictjson.fits(end, _END) and journal.TIME.fullmatch(end["recorded_at"]) and (end["work"] is None or strictjson.fits(end["work"], _WORK))
                and providers.sound(a["provider"], end["usage"]) and not journal._wrong("usage.observed", "usage.observed/1", {**end["usage"], "attempt": a["number"], "outcome": end["outcome"], "duration_ms": end["duration_ms"]}) for a in run["made"] if (end := a["end"]))


class _Project:
    """All there is of one project. `rec`, or `runs`, is None if it does not add up."""

    def __init__(self, store, project_id):
        self.store, self.project_id = store, project_id
        self.rec = self.runs = None
        with contextlib.suppress(LookupError, TypeError, ValueError, AttributeError):  # whatever is wrong with what is stored of it, the others are shown
            self.rec = store.get(project_id)
            made = collections.defaultdict(list)
            for a in attempts._made(store.db, "a.project_id = ?", project_id):
                made[a["run_id"]].append(a)
            runs = leases.history(store.db, project_id)
            then = {r: strictjson.loads(text) for r, text in store.db.execute("SELECT revision, record_json FROM project_revisions WHERE project_id = ?", (project_id,))}
            criteria = collections.defaultdict(list)
            for run_id, c in store.db.execute("SELECT run_id, criterion FROM claim_criteria WHERE project_id = ? ORDER BY seq", (project_id,)):
                criteria[run_id].append(c)
            runs = [{**r, "made": made[r["run_id"]], "rec": then[r["revision"]], "criteria": criteria[r["run_id"]]} for r in runs]
            if all(_sound(r, r["criteria"]) for r in runs):
                self.runs = runs
        self.alias = self.rec["alias"] if self.rec else None

    def whose(self) -> dict:
        return {"project_id": self.project_id, "alias": self.alias}

    def run(self, r) -> dict:
        ended = r["events"][-1]["recorded_at"] if r["state"] in leases.CLOSED else None
        lease, held = r["lease"], r["lease"] is not None and r["lease"]["holder"] is not None
        return {**self.whose(), "run_id": r["run_id"], "seq": r["seq"], "issue": r["issue"], "state": r["state"], "phase": journal.phase_of(self.store.db, r["run_id"]), "provider": r["rec"]["agents"]["implementer"], "claimed_at": r["claimed_at"], "ended_at": ended,
                "changed_at": max(r["events"][-1]["recorded_at"], *(a["end"]["recorded_at"] if a["end"] else a["started_at"] for a in r["made"]), ""),
                "attempts": len(r["made"]), "max_attempts": r["rec"]["limits"]["max_attempts"], "last_sign": lease and lease["heartbeat_at"], "expires_at": lease["expires_at"] if held else None, "late": held and lease["expires_at"] <= ids.now(), "usage": _total(r["made"])}


def _projects(store, only=None) -> list:
    every = [p for p, in store.db.execute("SELECT project_id FROM projects UNION SELECT project_id FROM project_revisions")]
    found = [_Project(store, p) for p in every if only in (None, p)]
    return sorted(found, key=lambda p: (p.alias is None, p.alias or p.project_id))


def _within(at, q) -> bool:
    return q.get("since", "") <= at and ("until" not in q or at < q["until"])


def _runs(projects, q) -> list[dict]:
    """Runs that were open at some moment of the period, the last one first."""
    out = [p.run(r) for p in projects for r in p.runs or ()]
    return sorted((r for r in out if q.get("state") in (None, r["state"]) and q.get("provider") in (None, r["provider"]) and (r["ended_at"] is None or q.get("since", "") <= r["ended_at"]) and ("until" not in q or r["claimed_at"] < q["until"])), key=lambda r: -r["seq"])


def _sessions(projects, q) -> list[tuple]:
    """(project, attempt) of the sessions of the period, by when it was known what they used; one that has no end yet, by when it began."""
    return [(p, r, a) for p in projects for r in p.runs or () for a in r["made"] if q.get("provider") in (None, a["provider"]) and _within(a["end"]["recorded_at"] if a["end"] else a["started_at"], q)]


def _days(sessions, q) -> list[dict]:
    """What was used on each day, as the clock of whoever asks says it (`tz`: minutes behind UTC, as a browser gives it)."""
    by = collections.defaultdict(list)
    for _, _, a in sessions:
        at = datetime.datetime.strptime(a["end"]["recorded_at"] if a["end"] else a["started_at"], "%Y-%m-%dT%H:%M:%SZ") - datetime.timedelta(minutes=q.get("tz", 0))
        by[at.date().isoformat()].append(a)
    return [{"day": day, **_total(made)} for day, made in sorted(by.items())[-_DAYS:]]


# ------------------------------------------------------------------------------------------ the answers
def head(store) -> dict:
    """What every answer says: whose data this is, and up to where."""
    if store is None:
        return {"origin": "real", "journal": None, "last_event_id": 0, "now": ids.now(), "version": VERSION}
    mark = store.db.execute("SELECT value FROM meta WHERE key = 'origin'").fetchone()
    return {"origin": "real" if mark is None else "synthetic", "journal": journal.name(store.db), "last_event_id": journal.following(store.db) - 1, "now": ids.now(), "version": VERSION}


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
            "runs": {"total": len(runs), "state": collections.Counter(r["state"] for r in runs)}, "at_work": now, "attention": _attention(projects), "usage": _total([a for *_, a in sessions]), "days": _days(sessions, q),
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
            "runs": collections.Counter(r["state"] for r in runs), "open_run": next((r for r in runs if r["state"] not in leases.CLOSED), None), "last_run_at": max((r["changed_at"] for r in runs), default=None), "usage": _total([a for r in p.runs or () for a in r["made"]])})})
    return {"projects": out}


def runs(store, q) -> dict:
    found = _runs(_projects(store, q.get("project")), q) if store else []
    page = [r for r in found if r["seq"] < q.get("before", 2 ** 63)]
    limit = q.get("limit", 50)
    return {"runs": page[:limit], "total": len(found), "next": page[limit - 1]["seq"] if len(page) > limit else None}


def _verifications(store, run_id) -> list | None:
    """Each verification of a run, with what it says of each criterion. None if they do not add up, or have a word in them that the core does not know."""
    try:
        made = [{"number": v["number"], "head_sha": v["manifest"]["head_sha"], "started_at": v["started_at"], "recorded_at": v["end"] and v["end"]["recorded_at"], "status": v["end"] and v["end"]["status"], "reason": v["end"] and v["end"]["reason"],
                 "criteria": {c: m["result"] for c, m in v["end"]["matrix"].items()} if v["end"] else {}, "checks": [{k: c[k] for k in ("id", "adapter", "result", "reason")} for c in v["end"]["checks"]] if v["end"] else []} for v in verification.of(store.db, run_id)]
        good = all(journal.TIME.fullmatch(t) for v in made for t in (v["started_at"], v["recorded_at"]) if t is not None) and all(v["head_sha"] is None or journal.COMMIT.fullmatch(v["head_sha"]) for v in made) \
            and all(_CRITERION.fullmatch(c) for v in made for c in v["criteria"]) and all(re.fullmatch(checks._NAME, c["id"]) for v in made for c in v["checks"])
        return made if good else None
    except (registry.RegistryError, TypeError):
        return None


def run(store, run_id) -> dict:
    row = store and store.db.execute("SELECT project_id FROM claims WHERE run_id = ?", (run_id,)).fetchone()
    if not row:
        raise Unknown(head(store))
    p = _Project(store, row[0])
    if not p.runs:
        return {**p.whose(), "run_id": run_id, "damaged": True}
    r = next(r for r in p.runs if r["run_id"] == run_id)
    try:
        kept = [{**{k: c[k] for k in ("checkpoint_id", "event_id", "classification", "phase", "attempt", "created_at", "gates")}, "head_sha": c["git"]["head_sha"], **{k: c["git"]["uncommitted"][k] for k in ("changed_files", "untracked_files")}, "pending_criteria": c["work"]["pending_criteria"]}
                for c in checkpoints.of(store, r, r["made"])]
    except registry.RegistryError:
        kept = None
    worktree = store.db.execute("SELECT status FROM worktree_events WHERE run_id = ? ORDER BY seq DESC LIMIT 1", (run_id,)).fetchone()
    return {**p.run(r), "damaged": False, "base_commit": r["base_commit"], "spec_hash": r["spec_hash"], "config_hash": r["effective_config_hash"], "criteria": r["criteria"],
            "worktree": worktree and worktree[0], "timeout_s": r["rec"]["limits"]["task_timeout_s"], "checkpoints": kept, "verifications": _verifications(store, run_id),
            "sessions": [{"number": a["number"], "provider": a["provider"], "started_at": a["started_at"], "timeout_s": a["timeout_s"], "allowed_tokens": a["tokens"], "allowed_cents": a["cents"],
                          **{k: a["end"] and a["end"][k] for k in ("outcome", "recorded_at", "exit", "duration_ms", "usage")}, "work": a["end"] and a["end"]["work"] and {k: a["end"]["work"][k] for k in ("commits", "changed", "added")}} for a in r["made"]],
            "budgets": _budgets(r["rec"]["limits"], r["rec"]["agents"]["implementer"], r, r["made"], [a for other in p.runs if other["ticket_approval"] == r["ticket_approval"] for a in other["made"] if a["provider"] == r["rec"]["agents"]["implementer"]]),
            "events": events(store, {"run": run_id, "limit": 500})["events"]}


def events(store, q) -> dict:
    """The newest first, unless they are asked for from a cursor on (`after`)."""
    limit = q.get("limit", 100)
    found = store and journal.read(store.db, store.validator, after=q.get("after", 0), before=q.get("before"), limit=limit + 1, newest="after" not in q, project_id=q.get("project"), run_id=q.get("run"), kinds=q.get("type"), since=q.get("since"), until=q.get("until")) or []
    return {"events": found[:limit], "next": found[limit - 1]["event_id"] if len(found) > limit else None}


def usage(store, q) -> dict:
    every = _projects(store, q.get("project")) if store else []
    sessions = _sessions(every, q)

    def by(what):
        groups = collections.defaultdict(list)
        for p, r, a in sessions:
            groups[what(p, a)].append(a)
        return groups
    return {"total": _total([a for *_, a in sessions]), "days": _days(sessions, q), "damaged": sum(p.runs is None for p in every),
            "projects": [{"project_id": i, "alias": alias, **_total(made)} for (alias, i), made in sorted(by(lambda p, a: (p.alias, p.project_id)).items())],
            "providers": [{"provider": n, **_total(made)} for n, made in sorted(by(lambda _, a: a["provider"]).items())],
            "models": [{"provider": n, "model": m, **_total(made)} for (n, m), made in sorted(by(lambda _, a: (a["provider"], a["end"]["usage"]["model"] if a["end"] else None)).items(), key=repr)],
            "sessions": [{**p.whose(), "run_id": r["run_id"], "issue": r["issue"], "number": a["number"], "provider": a["provider"], "started_at": a["started_at"], "outcome": a["end"] and a["end"]["outcome"], "usage": a["end"] and a["end"]["usage"]}
                         for p, r, a in sorted(sessions, key=lambda x: -x[2]["seq"])[:q.get("limit", 100)]]}


ANSWERS = {"/api/summary": (summary, ("project", "since", "until", "tz")), "/api/projects": (projects, ("project", "lifecycle", "provider")), "/api/runs": (runs, ("project", "state", "provider", "since", "until", "before", "limit")),
           "/api/events": (events, ("project", "run", "type", "since", "until", "after", "before", "limit")), "/api/usage": (usage, ("project", "provider", "since", "until", "tz", "limit"))}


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
            if journal.name(store.db) is None or not store.db.execute("SELECT 1 FROM sqlite_master WHERE name = 'verification_ends'").fetchone():  # it gets its new tables, and a name, from any command that opens it to write. This one never does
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
