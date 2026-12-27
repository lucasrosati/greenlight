"""What was seen of Issues and pull requests on GitHub, and when (C4; docs/dashboard.md; docs/adr/0014-*).

It is for whoever looks. The core decides nothing by it: whether a ticket can be worked on, whether a dependency is met and whether something was merged is asked anew each time (spec v1 §5, §7).
So it can be old, and says how old it is. There is no title, no text and no name in it: numbers, known words and a commit.

Nothing in Greenlight asks GitHub for this yet, and no command writes it down. Whoever does so brings what they saw.
"""
from __future__ import annotations

from . import ids, journal, registry, strictjson

STATES = {"issue": ("open", "completed", "not planned"), "pull": ("draft", "open", "merged", "closed")}
CHECKS = ("pass", "fail", "pending")
_KEYS = ("kind", "number", "issue", "state", "checks", "commit")


def _sound(x) -> bool:
    """An Issue is its own, and has neither checks nor a commit. A pull request has the commit that it asks to merge, and is for another number."""
    return strictjson.fits(x, {"kind": str, "number": int, "issue": int, "state": str, "checks": (str, type(None)), "commit": (str, type(None))}) and 0 < x["number"] < 2 ** 53 and 0 < x["issue"] < 2 ** 53 and x["state"] in STATES.get(x["kind"], ()) \
        and ((x["checks"], x["commit"], x["issue"]) == (None, None, x["number"]) if x["kind"] == "issue" else x["checks"] in (None, *CHECKS) and x["commit"] is not None and journal.COMMIT.fullmatch(x["commit"]) is not None and x["issue"] != x["number"])


def _both(issues, pulls, x) -> bool:
    """Whether a number would be an Issue and a pull request."""
    return x["issue"] in pulls or x["kind"] == "pull" and x["number"] in issues


def _known(conn, project_id, there, runs=()) -> tuple[set, set]:
    """(the numbers that are Issues, those that are pull requests) of a project, without these runs. What there was a run for is an Issue, and what a pull request is for, also if nobody looked at it."""
    return {n for n, run_id in conn.execute("SELECT issue, run_id FROM claims WHERE project_id = ?", (project_id,)) if run_id not in runs} | {x["issue"] for x in there.values()}, {n for kind, n in there if kind == "pull"}


def seen(store, ref, what) -> dict:
    """Write down that this was seen now, and return it. The Journal tells of it if it is not what was seen last.

    `what`: {kind: issue | pull, number, issue: of which Issue it is, state, checks: pass | fail | pending | None, commit}. What GitHub does not say of checks is None.
    """
    if not _sound(what):
        raise ValueError("this is not what can be seen of an Issue or of a pull request")
    with store.tx():
        project_id = store.get(ref)["project_id"]
        there = of(store.db, project_id)
        if _both(*_known(store.db, project_id, there), what):
            raise registry.Conflict(f"#{what['number']}, or the Issue that it is for, was seen as something else: a number cannot be both an Issue and a pull request")
        last = there.get((what["kind"], what["number"]))
        if last and last["issue"] != what["issue"]:
            raise registry.Conflict(f"pull request #{what['number']} is of another Issue, #{last['issue']}")
        at = ids.now()
        same = last is not None and all(last[k] == what[k] for k in _KEYS)
        previous = store.db.execute("SELECT max(seq) FROM sightings WHERE project_id = ? AND kind = ? AND number = ?", (project_id, what["kind"], what["number"])).fetchone()[0] if same else None
        row = store.db.execute("INSERT INTO sightings VALUES (NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", (project_id, *(what[k] for k in _KEYS), at, journal.following(store.db) - 1, previous)).lastrowid
        if not same:
            journal.append(store, "github.observed", _payload(what), project_id, f"sighting-{row}", at=at)
        return of(store.db, project_id)[what["kind"], what["number"]]


def _payload(x) -> dict:
    """What the Journal tells of it."""
    return {k: x[k] for k in (("number", "state") if x["kind"] == "issue" else ("number", "issue", "state", "checks", "commit"))}


def looked(conn, project_id, since="", until="9", strange={}, runs=()) -> set:
    """The Issues of a project that somebody looked at in that time, also if nothing was new. Of the same rows as of()."""
    return {x["issue"] for _, x, at, _, _ in _rows(conn, project_id, strange, runs) if since <= at < until}


def _has(conn, project_id, says) -> bool:
    """Whether a project still has the row that this event of it tells of."""
    n, at, payload = says
    return any(_payload(dict(zip(_KEYS, x))) == payload for x in conn.execute("SELECT kind, number, issue, state, checks, commit_id FROM sightings WHERE project_id = ? AND after = ? AND seen_at = ?", (project_id, n - 1, at)))


def _rows(conn, project_id, strange, runs):
    """(its number, what was seen, when, after which event, whether the same was seen before) of each row of a project, in their order. Only if all of it adds up.

    `runs`: those that are not of it, whatever their claim says (leases.strangers()). `strange`: {number of a row: {another project: (id, when, payload) of its event that tells of a row with that number}}. The event of a row comes right after the one that the row names, at the same time, and says the same: such a row is of that other project, wherever it is now, unless that one has its own."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'sightings'").fetchone():  # a registry from before there were any, for whoever only reads
        return
    there = {}
    issues, pulls = _known(conn, project_id, there, runs)
    linked = "repeat_of" in {c[1] for c in conn.execute("PRAGMA table_info(sightings)")}
    previous = {}
    for seq, *values, at, after, repeat in conn.execute(f"SELECT seq, kind, number, issue, state, checks, commit_id, seen_at, after, {'repeat_of' if linked else 'NULL'} FROM sightings WHERE project_id = ? ORDER BY seq", (project_id,)):
        x = dict(zip(_KEYS, values))
        last = there.get((x["kind"], x["number"]))
        if repeat is not None:
            # An unchanged observation has no event. Its predecessor binds it to a project
            # even if the other project saw the very same Issue, state and commit.
            if conn.execute("SELECT 1 FROM sightings WHERE seq = ? AND project_id <> ?", (repeat, project_id)).fetchone():
                continue
            if repeat != previous.get((x["kind"], x["number"])) or last != x:
                raise registry.InconsistentRecord("a repeated observation does not match its predecessor")
        if strictjson.fits(after, int) and seq in strange and _sound(x) and any(says == (after + 1, at, _payload(x)) and not _has(conn, p, says) for p, says in strange[seq].items()):
            continue
        if not _sound(x) or not journal.a_time(at) or not strictjson.fits(after, int) or last and last["issue"] != x["issue"] or _both(issues, pulls, x):  # as seen() refuses them
            raise registry.InconsistentRecord("what was seen on GitHub does not add up")
        issues.add(x["issue"])
        if x["kind"] == "pull":
            pulls.add(x["number"])
        previous[x["kind"], x["number"]] = seq
        there[x["kind"], x["number"]] = x
        yield seq, x, at, after, last == x


def of(conn, project_id, strange={}, runs=()) -> dict:
    """{(kind, number): what was seen last, when (`seen_at`), after which event (`after`), and since when it looks like that (`since`)} of one project. Only if all of it adds up. `strange`, `runs`: as for _rows()."""
    out = {}
    for _, x, at, after, same in _rows(conn, project_id, strange, runs):
        out[x["kind"], x["number"]] = {**x, "seen_at": at, "after": after, "since": out[x["kind"], x["number"]]["since"] if same else at}
    return out


def news(conn, project_id, strange={}, runs=()) -> dict:
    """{number of a row: (the id of the event that has to tell of it, when, and what)} of all that was new when it was seen. Of the others the Journal tells nothing."""
    return {seq: (after + 1, at, _payload(x)) for seq, x, at, after, same in _rows(conn, project_id, strange, runs) if not same}
