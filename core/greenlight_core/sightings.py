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


def _known(conn, project_id, there) -> tuple[set, set]:
    """(the numbers that are Issues, those that are pull requests) of a project. What there was a run for is an Issue, and what a pull request is for, also if nobody looked at it."""
    return {n for n, in conn.execute("SELECT issue FROM claims WHERE project_id = ?", (project_id,))} | {x["issue"] for x in there.values()}, {n for kind, n in there if kind == "pull"}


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
        row = store.db.execute("INSERT INTO sightings VALUES (NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?)", (project_id, *(what[k] for k in _KEYS), at, journal.following(store.db) - 1)).lastrowid
        if last is None or any(last[k] != what[k] for k in _KEYS):
            payload = {k: what[k] for k in (("number", "state") if what["kind"] == "issue" else ("number", "issue", "state", "checks", "commit"))}
            journal.append(store, "github.observed", payload, project_id, f"sighting-{row}")
        return of(store.db, project_id)[what["kind"], what["number"]]


def looked(conn, project_id, since="", until="9") -> set:
    """The Issues of a project that somebody looked at in that time, also if nothing was new."""
    return {n for n, in conn.execute("SELECT DISTINCT issue FROM sightings WHERE project_id = ? AND seen_at >= ? AND seen_at < ?", (project_id, since, until))}


def of(conn, project_id) -> dict:
    """{(kind, number): what was seen last, when (`seen_at`), after which event (`after`), and since when it looks like that (`since`)} of one project. Only if all of it adds up."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'sightings'").fetchone():  # a registry from before there were any, for whoever only reads
        return {}
    out = {}
    issues, pulls = _known(conn, project_id, out)
    for *values, at, after in conn.execute("SELECT kind, number, issue, state, checks, commit_id, seen_at, after FROM sightings WHERE project_id = ? ORDER BY seq", (project_id,)):
        x = dict(zip(_KEYS, values))
        last = out.get((x["kind"], x["number"]))
        if not _sound(x) or not journal.a_time(at) or not strictjson.fits(after, int) or last and last["issue"] != x["issue"] or _both(issues, pulls, x):  # as seen() refuses them
            raise registry.InconsistentRecord("what was seen on GitHub does not add up")
        issues.add(x["issue"])
        if x["kind"] == "pull":
            pulls.add(x["number"])
        out[x["kind"], x["number"]] = {**x, "seen_at": at, "after": after, "since": last["since"] if last and all(last[k] == x[k] for k in _KEYS) else at}
    return out
