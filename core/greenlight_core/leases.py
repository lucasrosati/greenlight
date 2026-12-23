"""Who may work on a ticket now, and what became of every claim (B2; spec v1 §5, §7, §9.4, §10; docs/leases.md).

A lease is one row with unique keys: one for each repository, and one place on the host for whoever implements. What a claim was
made of, and what happened to it, is only added (claims, claim_events in registry.py), and its state is read from there.

Whoever works on a project holds its lease lock meanwhile, and the kernel lets go of it when that process ends, however it ends. So
to have the lock is the proof that any other holder written in the lease is gone. That a lease expired is no proof of that: it only
says that its holder gave no sign. Nothing here takes a lease from anybody because it is late.

No command uses this yet: nothing is eligible (eligibility.sources()), and what a run does is a later phase.
"""
from __future__ import annotations

import contextlib
import fcntl
import os
import re
import sqlite3

from . import ids, registry, statefiles

SECONDS = 120  # how long a lease lasts without a sign of its holder
CLOSED = ("finished", "abandoned")
_AFTER = {  # state -> {what can happen to the claim then: its state after it}
    None: {"claimed": "active"},
    "active": {"confirmed": "active", "interrupted": "interrupted", "blocked": "blocked", "finished": "finished", "abandoned": "abandoned"},
    "interrupted": {"resumed": "active", "blocked": "blocked", "abandoned": "abandoned"},
    "blocked": {"interrupted": "blocked", "abandoned": "abandoned"},  # whatever happens, it does not go on
}
_RUN_ID = re.compile(r"run_[0-9a-hjkmnp-tv-z]{26}")  # as in schemas/v1/common.schema.json


class Held(registry.Conflict):
    """Somebody else is at work, or has the lease."""


class Stale(registry.RegistryError):
    """Whoever held the lease is gone or was late: it has to be reconciled, and the run has to go on, before anything else."""


class Blocked(registry.RegistryError):
    """An approval of the claim could not be used. The run does nothing more, for good; it can only be abandoned."""


# ------------------------------------------------------------------------------------------ the ledger
def _rows(conn, table, project_id) -> list[dict]:
    found = conn.execute(f"SELECT * FROM {table} WHERE project_id = ? ORDER BY rowid", (project_id,))
    names = [c[0] for c in found.description]
    return [dict(zip(names, row)) for row in found]


@contextlib.contextmanager
def _one_moment(conn):
    """What is read in it is all of the same moment, whoever writes meanwhile."""
    if conn.in_transaction:
        yield
        return
    conn.execute("BEGIN")
    try:
        yield
    finally:
        conn.execute("ROLLBACK")


def history(conn, project_id) -> list[dict]:
    """Every claim of a project, oldest first, with its state, its events and its lease or None. Only if all of it tells one story."""
    with _one_moment(conn):
        owner = conn.execute("SELECT node_id FROM projects WHERE project_id = ?", (project_id,)).fetchone()
        claims, said, held_by = (_rows(conn, t, project_id) for t in ("claims", "claim_events", "leases"))
    held_by, events, out = {r["run_id"]: r for r in held_by}, {}, []
    for e in said:
        events.setdefault(e["run_id"], []).append(e)
    for claim in claims:
        run = {**claim, "state": None, "events": events.pop(claim["run_id"], []), "lease": held_by.pop(claim["run_id"], None)}
        held = good = True
        for e in run["events"]:
            good = good and e["status"] in _AFTER.get(run["state"], ()) and (held or e["status"] != "interrupted")
            run["state"] = _AFTER[run["state"]][e["status"]] if good else None
            held = {"interrupted": False, "resumed": True}.get(e["status"], held)
        lease = run["lease"]
        fits = lease is None if run["state"] in CLOSED else lease is not None and lease["repository"] == run["repository"] and (lease["holder"] is not None) == held
        if not (run["state"] and fits and (run["repository"],) == owner):
            raise registry.InconsistentRecord(f"the claims of {project_id} are inconsistent: {run['run_id']} does not add up")
        out.append(run)
    if held_by or events:
        raise registry.InconsistentRecord(f"the claims of {project_id} are inconsistent: something is recorded of a run that nobody claimed")
    return out


def ended(conn, project_id) -> frozenset:
    """The approvals of a project that a claim or a run found to have ended. They are over on this host, whatever is found later (spec §5)."""
    return frozenset(h for (h,) in conn.execute("SELECT approval FROM approval_ends WHERE project_id = ?", (project_id,)))


def seen(conn, project_id, ledger) -> tuple[list, list]:
    """(commits of this ledger, commits of the base branch of this project) that approvals were last found in: neither branch goes back behind them (spec §5).

    The ledger is of the whole host. One commit for each project is enough, because each was only accepted as a descendant of the one before.
    """
    last = conn.execute("SELECT project_id, ledger, ledger_commit, base_commit, max(seq) FROM claim_events WHERE ledger IS NOT NULL GROUP BY project_id").fetchall()
    return sorted({commit for _, its, commit, *_ in last if its == ledger}), [base for its, _, _, base, _ in last if its == project_id]


_FOUND = ("ledger", "ledger_commit", "base_commit")


def _found(answer) -> tuple:
    return answer["ledger"]["node_id"], answer["ledger"]["commit"], answer["commit"]


# ------------------------------------------------------------------------------------------ the lease
@contextlib.contextmanager
def holding(store, ref, ask):
    """Be the one process at work on a project, or Held. Leaving it without a release() is what a crash is: an interruption.

    `ask(project_id, issue)` gives (record, answer, reread) as cli._evaluate() does.
    """
    with _locked(store, store.get(ref)["project_id"], ask) as holder:
        yield holder


@contextlib.contextmanager
def _locked(store, project_id, ask=None):
    fd = statefiles.open_checked(store.path.with_name(f"lease-{project_id}.lock"), os.O_CREAT | os.O_RDWR)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Held("a process is at work on this project; nothing was written") from None
        holder = Holder(store, project_id, ask)
        try:
            yield holder
        finally:
            holder.token = None
    finally:
        os.close(fd)  # releases the lock


def reconcile(store) -> dict:
    """{project_id: state of its open run}, once every lease of the host whose holder is gone says so. One that cannot be looked at stops no other."""
    out = {}
    for (project_id,) in store.db.execute("SELECT project_id FROM leases ORDER BY project_id").fetchall():
        try:
            with _locked(store, project_id) as h:  # not by its record, which could be damaged: its place on the host is of all
                run = h.reconcile()
                out[project_id] = run and run["state"]
        except Held:
            out[project_id] = "held"
        except (registry.RegistryError, statefiles.StateError) as e:
            out[project_id] = str(e)
    return out


class Holder:
    """What the process at work on one project may do. Made by holding()."""

    def __init__(self, store, project_id, ask):
        self.store, self.project_id, self.ask = store, project_id, ask
        self.token = os.urandom(16).hex()  # a pid is used again, and one process can hold a lease twice
        self.refused = {}  # run_id -> an answer that blocks it and could not be recorded yet

    # ---------------------------------------------------------------- what is there
    def _runs(self) -> list[dict]:
        if self.token is None:
            raise registry.RegistryError("the lock of this lease was let go; nothing was written")
        return history(self.store.db, self.project_id)

    def _run(self, run_id) -> dict:
        for run in self._runs():
            if run["run_id"] == run_id:
                return run
        raise registry.NotFound(f"no run {run_id!r} of this project")

    def _open(self, run_id) -> dict:
        """The run, if its lease is of this process or of nobody."""
        run = self._run(run_id)
        if run["state"] in CLOSED:
            raise registry.RegistryError(f"{run_id} is {run['state']}")
        if run["lease"]["holder"] not in (None, self.token):
            raise Stale(f"the process that held {run_id} is gone: reconcile it first")
        return run

    def _in_time(self, run, now) -> dict:
        if run["lease"]["holder"] is None:
            raise Stale(f"{run['run_id']} was interrupted: it has to go on first")
        if run["lease"]["expires_at"] <= now:
            raise Stale(f"the lease of {run['run_id']} expired at {run['lease']['expires_at']}: reconcile it first")
        return run

    def _able(self, run_id, now) -> dict:
        """The run, if it can go on: at work and in time, or interrupted."""
        run = self._open(run_id)
        if run["state"] == "blocked":
            raise Blocked(f"{run_id} is blocked: {next(e['reason'] for e in run['events'] if e['status'] == 'blocked')}")
        return run if run["state"] == "interrupted" else self._in_time(run, now)

    # ---------------------------------------------------------------- inside a transaction
    def _event(self, run_id, status, reason="", found=(None, None, None)):
        self.store.db.execute("INSERT INTO claim_events VALUES (NULL, ?, ?, ?, ?, ?, ?, ?, ?)", (run_id, self.project_id, status, reason, *found, ids.now()))

    def _renew(self, run_id, now, until):
        self.store.db.execute("UPDATE leases SET slot = 1, holder = ?, pid = ?, heartbeat_at = ?, expires_at = ? WHERE run_id = ?", (self.token, os.getpid(), now, until, run_id))

    def _remember(self, over):
        """{hash: why} of approvals that have ended."""
        for h, why in over.items():
            self.store.db.execute("INSERT INTO approval_ends SELECT NULL, ?, ?, ?, ? WHERE NOT EXISTS (SELECT 1 FROM approval_ends WHERE project_id = ? AND approval = ?)",
                                  (self.project_id, h, why, ids.now(), self.project_id, h))

    def _free(self, repository=None):
        """Refuse when another run has this repository, or the place on the host. Of another project, it says no more than that."""
        for run_id, its_repository in self.store.db.execute("SELECT run_id, repository FROM leases WHERE repository = ? OR slot = 1 ORDER BY repository = ? DESC", (repository, repository)):
            raise Held(f"{run_id} has the lease of this repository, whoever holds it: reconcile it, and let it go on or abandon it" if its_repository == repository else
                       "another run is at work on this host, and only one can be: wait for it, or reconcile the leases of the host if its process is gone")

    def _last_seen(self):
        """The last answer that let a run go on, of any project: every later one is compared with its commits (see seen())."""
        return self.store.db.execute("SELECT max(seq) FROM claim_events WHERE ledger IS NOT NULL").fetchone()

    def _nothing_new(self, last_seen):
        if self._last_seen() != last_seen:
            raise registry.RegistryError("what this host has seen of the ledger changed while it was evaluated; nothing was written")

    @contextlib.contextmanager
    def _still(self, rec, reread):
        """A transaction in which the project is as it was when it was evaluated (spec §5). The files are not in it: they are read once more right before."""
        wrong, unknown = reread()
        if wrong or unknown:
            raise registry.RegistryError(f"the configuration changed while it was evaluated ({'; '.join([*wrong, *unknown])}); nothing was written")
        with self.store.tx():
            if not registry._same_json(registry.load_one(self.store.db, self.store.validator, self.project_id)[0], rec):
                raise registry.RegistryError("the project changed while it was evaluated; nothing was written")
            yield

    def _alone(self):
        """No other operation on the project while it is evaluated."""
        return registry.project_lock(self.store.path.parent, self.project_id, registry.PATIENCE)

    # ---------------------------------------------------------------- the operations
    def claim(self, run_id, issue) -> tuple[str, dict]:
        """("claimed", run), or ("unchanged", run) when this run_id has made this claim before, whatever became of it.

        The caller chooses the run_id (ids.new_run_id()), and repeats it when it does not know whether the claim was made.
        """
        if not _RUN_ID.fullmatch(run_id):
            raise ValueError(f"not a run id: {run_id!r}")
        with self._alone():
            before = self.store.db.execute("SELECT project_id, issue FROM claims WHERE run_id = ?", (run_id,)).fetchone()
            if before == (self.project_id, issue):
                return "unchanged", self._run(run_id)
            if before:
                raise registry.Conflict(f"{run_id} is another claim")
            self._runs()  # what is there has to add up
            last_seen = self._last_seen()
            rec, answer, reread = self.ask(self.project_id, issue)
            if not answer["eligible"]:
                if answer["ended"]:
                    with self.store.tx():
                        self._remember(answer["ended"])
                raise registry.RegistryError(f"#{issue} of '{rec['alias']}' is not eligible: " + "; ".join(
                    f"{r['requirement']}: {', '.join(r['reasons'])}" for r in answer["requirements"] if r["state"] != "met"))
            its, db, (now, until) = answer["approvals"], self.store.db, ids.lasting(SECONDS)
            with self._still(rec, reread):
                self._free(rec["repo"]["node_id"])
                self._nothing_new(last_seen)
                done = db.execute("SELECT run_id FROM claims JOIN claim_events USING (run_id, project_id) WHERE project_id = ? AND ticket_approval = ? AND status = 'finished'", (self.project_id, its["ticket"])).fetchone()
                if done:
                    raise registry.Conflict(f"{done[0]} finished the work of this approval: to do it again, it has to be approved again")
                db.execute("INSERT INTO claims VALUES (NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                           (run_id, self.project_id, rec["repo"]["node_id"], issue, rec["revision"], answer["ticket"]["specification"]["hash"], rec["config"]["effective_config_hash"],
                            rec["policy"]["policy_hash"], its["project"], its["ticket"], registry._actor(), now))
                db.execute("INSERT INTO leases VALUES (?, ?, ?, 1, ?, ?, ?, ?)", (run_id, self.project_id, rec["repo"]["node_id"], self.token, os.getpid(), now, until))
                self._event(run_id, "claimed", found=_found(answer))
            return "claimed", self._run(run_id)

    def go_on(self, run_id) -> str:
        """Ask for the approvals of this claim again: before each effect, and to go on after an interruption (spec §5, §9.4).

        Returns the commit of the ledger they were found in. If they, and no others, cannot be used now, the run is Blocked for good.
        """
        with self._alone():
            run = self._able(run_id, ids.now())
            (why, over), last_seen = self.refused.get(run_id, ([], {})), self._last_seen()
            if not why:
                try:
                    rec, answer, reread = self.ask(self.project_id, run["issue"])
                except (ValueError, RuntimeError, OSError, sqlite3.Error) as e:  # every refusal and failure of the core is one of these
                    why = [f"it could not be asked ({e})"]
                else:
                    why, over = self._refusal(run, answer)
            if why:  # also if the project or the clock went on meanwhile: what was found out does not depend on that
                self.refused[run_id] = why, over
                with self.store.tx():
                    self._open(run_id)
                    self._remember(over)
                    self._event(run_id, "blocked", "; ".join(why))
                raise Blocked(f"{run_id} is blocked: {'; '.join(why)}")
            with self._still(rec, reread):
                now, until = ids.lasting(SECONDS)
                run, found = self._able(run_id, now), _found(answer)
                resumed = run["state"] == "interrupted"
                if resumed:
                    self._free()
                self._nothing_new(last_seen)
                if resumed or found != next(tuple(e[k] for k in _FOUND) for e in reversed(run["events"]) if e["ledger"]):
                    self._event(run_id, "resumed" if resumed else "confirmed", found=found)
                self._renew(run_id, now, until)
            return answer["ledger"]["commit"]

    @staticmethod
    def _refusal(run, answer) -> tuple[list, dict]:
        """(why the approvals of this claim cannot be used now, {hash: why} of those that have ended). A newer one is not the one of the claim."""
        why, over, found = [], dict(answer["ended"]), {r["requirement"]: r for r in answer["requirements"]}
        for kind in ("project", "ticket"):
            its, now = run[f"{kind}_approval"], found[f"{kind}-approval"]
            if answer["approvals"][kind] != its:
                said = "; ".join(now["reasons"]) or "another one is in force"
                why.append(f"the approval of the {kind}: {said}")
                if now["state"] != "unproved":  # it ended, or another one follows it
                    over.setdefault(its, said)
        return why, over

    def beat(self, run_id):
        """The sign of the holder. Only in time: whoever was late has to reconcile, and to ask again."""
        with self.store.tx():
            now, until = ids.lasting(SECONDS)
            self._in_time(self._open(run_id), now)
            self._renew(run_id, now, until)

    def release(self, run_id, status) -> tuple[str, dict]:
        """("released", run), or ("unchanged", run) when it was already. `finished`: the work of this approval is done. `abandoned`: it is not."""
        if status not in CLOSED:
            raise ValueError(f"a run is released as one of {', '.join(CLOSED)}")
        with self.store.tx():
            if (run := self._run(run_id))["state"] == status:
                return "unchanged", run
            run = self._open(run_id)
            if status == "finished":
                if run["state"] == "blocked" or run_id in self.refused:
                    raise Blocked(f"{run_id} is blocked: it cannot be finished")
                self._in_time(run, ids.now())
            self._event(run_id, status)
            self.store.db.execute("DELETE FROM leases WHERE run_id = ?", (run_id,))
            return "released", self._run(run_id)

    def reconcile(self) -> dict | None:
        """The open run of this project, or None. If its holder is gone, or was late, that is recorded, and its place on the host is free. The repository stays its own."""
        with self.store.tx():
            run = next((r for r in self._runs() if r["lease"]), None)
            if run is None or run["lease"]["holder"] is None:
                return run
            lease, run_id = run["lease"], run["run_id"]
            if lease["holder"] != self.token:
                why = f"process {lease['pid']} is gone and had not released it; its last sign was at {lease['heartbeat_at']}"
            elif lease["expires_at"] <= ids.now():
                why = f"it expired at {lease['expires_at']}, and process {lease['pid']} was late"
            else:
                return run
            self._event(run_id, "interrupted", why)
            self.store.db.execute("UPDATE leases SET slot = NULL, holder = NULL, pid = NULL WHERE run_id = ?", (run_id,))
            return self._run(run_id)
