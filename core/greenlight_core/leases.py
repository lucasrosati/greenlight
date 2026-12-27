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

from . import ids, journal, registry, statefiles, supervisor

SECONDS = 120  # how long a lease lasts without a sign of its holder
CLOSED = ("finished", "abandoned")
_AFTER = {  # state -> {what can happen to the claim then: its state after it}
    None: {"claimed": "active"},
    "active": {"interrupted": "interrupted", "blocked": "blocked", "finished": "finished", "abandoned": "abandoned"},
    "interrupted": {"resumed": "active", "blocked": "blocked", "abandoned": "abandoned"},
    "blocked": {"interrupted": "blocked", "abandoned": "abandoned"},  # whatever happens, it does not go on
}
_RUN_ID = re.compile(r"run_[0-9a-hjkmnp-tv-z]{26}")  # as in schemas/v1/common.schema.json
_TIME = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")  # what ids.lasting() gives: only so can two of them be compared as text


class Held(registry.Conflict):
    """Somebody else is at work, or has the lease."""


class Alive(Held):
    """Something that the run started is alive, or nothing proves that all of it has ended. The run keeps its lease, and its place on the host."""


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


def strangers(conn) -> dict:
    """{project: the runs that a row says are of it, while most of what is recorded of them says that they are of another one}. For who only shows what there is: nobody who decides goes on with such a registry."""
    whose, out = {}, {}
    for table in ("claims", "claim_events", "claim_criteria", "worktree_events", "attempts", "leases"):
        for run_id, project_id, n in conn.execute(f"SELECT run_id, project_id, count(*) FROM {table} GROUP BY run_id, project_id"):
            its = whose.setdefault(run_id, {})
            its[project_id] = its.get(project_id, 0) + n
    for run_id, its in whose.items():
        for project_id in its.keys() - {max(its, key=its.get)}:
            out.setdefault(project_id, set()).add(run_id)
    return out


def history(conn, project_id, strange=()) -> list[dict]:
    """Every claim of a project, oldest first, with its state, its events and its lease or None. Only if all of it tells one story. `strange`: the runs that are left out of it, for who only shows it (strangers())."""
    with _one_moment(conn):
        owner = conn.execute("SELECT node_id FROM projects WHERE project_id = ?", (project_id,)).fetchone()
        claims, said, held_by = ([r for r in _rows(conn, t, project_id) if r["run_id"] not in strange] for t in ("claims", "claim_events", "leases"))
    held_by, events, done, out = {r["run_id"]: r for r in held_by}, {}, set(), []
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
        fits = lease is None if run["state"] in CLOSED else lease is not None and lease["repository"] == run["repository"] and (lease["holder"] is not None) == held \
            and all(_TIME.fullmatch(lease[t]) for t in ("heartbeat_at", "expires_at"))
        if not (run["state"] and fits and (run["repository"],) == owner and run["ticket_approval"] not in done and (not out or out[-1]["state"] in CLOSED and out[-1]["events"][-1]["seq"] < run["events"][0]["seq"])):  # one at a time
            raise registry.InconsistentRecord(f"the claims of {project_id} are inconsistent: {run['run_id']} does not add up")
        done |= {run["ticket_approval"]} if run["state"] == "finished" else set()
        out.append(run)
    if held_by or events:
        raise registry.InconsistentRecord(f"the claims of {project_id} are inconsistent: something is recorded of a run that nobody claimed")
    return out


def ended(conn, project_id) -> frozenset:
    """The approvals of a project that a claim or a run found to have ended. They are over on this host, whatever is found later (spec §5)."""
    return frozenset(h for (h,) in conn.execute("SELECT approval FROM approval_ends WHERE project_id = ?", (project_id,)))


def seen(conn, project_id, ledger) -> tuple[list, list]:
    """(commits of this ledger, commits of the base branch of this project) behind which neither branch goes back on this host (spec §5).

    The ledger is of the whole host. The last commit for each project is enough, because each was only accepted as a descendant of the one before.
    """
    last = conn.execute("SELECT project_id, branch, repository, commit_id, max(seq) FROM seen_commits GROUP BY project_id, branch, repository").fetchall()
    return sorted({c for _, branch, its, c, _ in last if (branch, its) == ("ledger", ledger)}), [c for its, branch, _, c, _ in last if (branch, its) == ("base branch", project_id)]


_UNRECORDED = {}  # run_id -> (why it is blocked, the answer, _mark() before it), when that could not be recorded yet: this process does not go on, whoever asks


# ------------------------------------------------------------------------------------------ the lease
@contextlib.contextmanager
def holding(store, ref, ask):
    """Be the one process at work on a project, or Held. Leaving it without a release() is what a crash is: an interruption. Whoever makes a prompt does so in here, where nobody gets a
    copy of the memory of this process.

    `ask(project_id, issue, going_on)` gives (record, answer, reread) as cli._evaluate() does.
    """
    supervisor.private()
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
        holder = Holder(store, project_id, ask, fd)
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
        except Alive as e:
            out[project_id] = str(e)
        except Held:
            out[project_id] = "held"
        except (registry.RegistryError, statefiles.StateError, sqlite3.Error, OSError) as e:
            out[project_id] = str(e)
    return out


class Holder:
    """What the process at work on one project may do. Made by holding()."""

    def __init__(self, store, project_id, ask, lock):
        self.store, self.project_id, self.ask = store, project_id, ask
        self.lock = lock  # its descriptor: what a run starts inherits it
        self.token = os.urandom(16).hex()  # a pid is used again, and one process can hold a lease twice
        self.pid = os.getpid()

    # ---------------------------------------------------------------- what is there
    def _here(self):
        """Every operation begins with this."""
        if self.token is None or os.getpid() != self.pid:  # a child inherits the lock, and is somebody else
            raise registry.RegistryError("the lock of this lease was let go, or is of another process; nothing was written")

    def _tx(self):
        self._here()
        return self.store.tx()

    def _runs(self) -> list[dict]:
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

    def at_work(self, run_id) -> dict:
        """The run, only if this process holds its lease now and in time, and nothing blocked it."""
        self._here()
        run = self._able(run_id, ids.now())
        if run["state"] != "active":
            raise Stale(f"{run_id} was interrupted: it has to go on first")
        return run

    def run(self, run_id) -> dict:
        """A run of this project, whatever became of it. Nobody else can change that meanwhile."""
        self._here()
        return self._run(run_id)

    def _doubts(self, run_id) -> tuple[set, dict]:
        """(processes that are alive, {session: why nothing proves that all of it has ended}), of the sessions of a run that have no end in the ledger, and that nobody confirmed."""
        where, alive, doubts, db = self.store.path.parent / "artifacts" / self.project_id / run_id, set(), {}, self.store.db
        made = {str(n): outcome for n, outcome in db.execute("SELECT number, outcome FROM attempts LEFT JOIN attempt_ends USING (run_id, number) WHERE run_id = ?", (run_id,))} \
            | {session: status for session, status in db.execute("SELECT session, status FROM verifications LEFT JOIN verification_ends USING (run_id, number) WHERE run_id = ?", (run_id,))} \
            | {session: status for session, status in db.execute("SELECT session, status FROM reviews LEFT JOIN review_ends USING (run_id, number) WHERE run_id = ?", (run_id,))}
        sure = {n for n, outcome in made.items() if outcome} | {s for (s,) in db.execute("SELECT session FROM confirmations WHERE run_id = ?", (run_id,))}
        try:
            there = {n.removesuffix(".processes") for n in os.listdir(where) if n.endswith(".processes")} if os.path.lexists(where) else set()
        except OSError as e:
            raise Alive(f"what {run_id} started cannot be told ({e}): a person has to look") from None
        for session in sorted((there | made.keys()) - sure):
            try:
                known = supervisor.read(statefiles.read(where / f"{session}.processes").decode())
                if supervisor.proved(known):
                    continue
                alive |= supervisor.left(known).keys()
                doubts[session] = f"nobody saw everything end that {run_id} started"
            except (LookupError, TypeError, ValueError, AttributeError, OSError, RuntimeError) as e:  # that nothing is known is not that nothing is left
                doubts[session] = f"what {run_id} started cannot be told ({e})"
        return alive, doubts

    def quiet(self, run_id):
        """Refuse unless it is proved that nothing is left of what the run started, or a person confirmed it. Its lease, and the place on the host, stay taken until then."""
        alive, doubts = self._doubts(run_id)
        if alive:
            raise Alive(f"{run_id} started something that is still alive (process {', '.join(map(str, sorted(alive)))}): nothing goes on until it has ended")
        if doubts:
            raise Alive(f"{'; '.join(dict.fromkeys(doubts.values()))}: a person has to look, and to confirm that nothing is left")

    def confirm(self, run_id, reason) -> list:
        """A person looked, and says that nothing is left of what the run started. Returns the sessions that this was needed for.

        Nothing in the core calls this, and nothing that works by itself may. It settles a doubt, and not a fact: while a process is known to be alive it is refused.
        """
        if not reason.strip() or len(reason) > 500 or not reason.isprintable():
            raise ValueError("a confirmation says in one line what was looked at")
        with self._tx():
            self._run(run_id)
            alive, doubts = self._doubts(run_id)
            if alive:
                raise Alive(f"{run_id} started something that is still alive (process {', '.join(map(str, sorted(alive)))}): that cannot be confirmed away")
            for session in doubts:
                self.store.db.execute("INSERT INTO confirmations VALUES (NULL, ?, ?, ?, ?, ?, ?)", (run_id, self.project_id, session, reason, registry._actor(), ids.now()))
        return list(doubts)

    # ---------------------------------------------------------------- inside a transaction
    def _event(self, run_id, status, reason="", **told):
        """What happened to a claim, and what the Journal says of it: never the reason, which can name anything."""
        db = self.store.db
        seq = str(db.execute("INSERT INTO claim_events VALUES (NULL, ?, ?, ?, ?, ?)", (run_id, self.project_id, status, reason, ids.now())).lastrowid)
        run = dict(zip(("run_id", "project_id", "issue", "spec_hash", "base_commit"), db.execute("SELECT run_id, project_id, issue, spec_hash, base_commit FROM claims WHERE run_id = ?", (run_id,)).fetchone()))
        if status == "claimed":
            self._tell("run.started", {"base_commit": run["base_commit"]}, run, seq, "CLAIMED")
        if status in ("claimed", "resumed"):
            self._tell("lease.acquired", {**told, "resumed": status == "resumed"}, run, seq, "CLAIMED" if status == "claimed" else None)
        if status == "claimed":
            journal.moved(self.store, run, "CLAIMED", "it was claimed", seq)
        elif status == "interrupted":
            self._tell("lease.expired", told, run, seq)
        elif status == "blocked" and journal.phase_of(db, run_id) != "BLOCKED":  # it can say so already only if an event is damaged, and that keeps no repository
            journal.moved(self.store, run, "BLOCKED", "an approval of the claim could not be used", seq)
        elif status in CLOSED:
            self._tell("lease.released", {}, run, seq)
            self._tell("run.finished", {"outcome": status}, run, seq)

    def _tell(self, kind, payload, run, fact, phase=None):
        journal.append(self.store, kind, payload, self.project_id, fact, run, phase)

    def _renew(self, run_id, now, until):
        self.store.db.execute("UPDATE leases SET slot = 1, holder = ?, pid = ?, heartbeat_at = ?, expires_at = ? WHERE run_id = ?", (self.token, os.getpid(), now, until, run_id))

    def _remember(self, answer, mark):
        """What was found out besides, whatever is made of the answer: the approvals that have ended, and how far the two branches are. Only what is new.

        `mark` is what _mark() gave before the question. Of a branch that another process has seen since, this answer says nothing new.
        """
        db, mine = self.store.db, self.project_id
        for h, why in answer["ended"].items():
            if h not in ended(db, mine):
                db.execute("INSERT INTO approval_ends VALUES (NULL, ?, ?, ?, ?)", (mine, h, why, ids.now()))
                journal.append(self.store, "github.observed", {"found": "an approval has ended", "approval": h}, mine, h)
        for branch, (repository, commit) in answer["seen"].items():
            last = db.execute("SELECT commit_id, seq FROM seen_commits WHERE (project_id, branch, repository) = (?, ?, ?) ORDER BY seq DESC LIMIT 1", (mine, branch, repository)).fetchone()
            if last is None or last[0] != commit and last[1] <= mark:
                db.execute("INSERT INTO seen_commits VALUES (NULL, ?, ?, ?, ?, ?)", (mine, branch, repository, commit, ids.now()))

    def _free(self, repository=None):
        """Refuse when another run has this repository, or the place on the host. Of another project, it says no more than that."""
        for run_id, its_repository in self.store.db.execute("SELECT run_id, repository FROM leases WHERE repository = ? OR slot = 1 ORDER BY repository = ? DESC", (repository, repository)):
            raise Held(f"{run_id} has the lease of this repository, whoever holds it: reconcile it, and let it go on or abandon it" if its_repository == repository else
                       "another run is at work on this host, and only one can be: wait for it, or reconcile the leases of the host if its process is gone")

    def _mark(self) -> int:
        return self.store.db.execute("SELECT coalesce(max(seq), 0) FROM seen_commits").fetchone()[0]

    def _nothing_new(self, answer, mark):
        """Refuse an answer that was not compared with what another project has seen of the ledger meanwhile."""
        if self.store.db.execute("SELECT 1 FROM seen_commits WHERE seq > ? AND branch = 'ledger' AND repository = ? AND commit_id <> ?",
                                 (mark, answer["ledger"]["node_id"], answer["ledger"]["commit"])).fetchone():
            raise registry.RegistryError("what this host has seen of the ledger changed while it was evaluated; nothing was written")

    @contextlib.contextmanager
    def _still(self, rec, reread):
        """A transaction in which the project is as it was when it was evaluated (spec §5). The files cannot be part of it: they are read once more when nobody else can write."""
        with self._tx():
            wrong, unknown = reread()
            if wrong or unknown:
                raise registry.RegistryError(f"the configuration changed while it was evaluated ({'; '.join([*wrong, *unknown])}); nothing was written")
            if not registry._same_json(registry.load_one(self.store.db, self.store.validator, self.project_id)[0], rec):
                raise registry.RegistryError("the project changed while it was evaluated; nothing was written")
            yield

    def _alone(self):
        """No other operation on the project while it is evaluated."""
        self._here()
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
            mark = self._mark()
            rec, answer, reread = self.ask(self.project_id, issue, False)
            with self._tx():
                self._remember(answer, mark)
            if not answer["eligible"]:
                raise registry.RegistryError(f"#{issue} of '{rec['alias']}' is not eligible: " + "; ".join(
                    f"{r['requirement']}: {', '.join(r['reasons'])}" for r in answer["requirements"] if r["state"] != "met"))
            its, db = answer["approvals"], self.store.db
            with self._still(rec, reread):
                now, until = ids.lasting(SECONDS)
                self._free(rec["repo"]["node_id"])
                self._nothing_new(answer, mark)
                done = db.execute("SELECT run_id FROM claims JOIN claim_events USING (run_id, project_id) WHERE project_id = ? AND ticket_approval = ? AND status = 'finished'", (self.project_id, its["ticket"])).fetchone()
                if done:
                    raise registry.Conflict(f"{done[0]} finished the work of this approval: to do it again, it has to be approved again")
                db.execute("INSERT INTO claims VALUES (NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                           (run_id, self.project_id, rec["repo"]["node_id"], issue, rec["revision"], answer["commit"], answer["ticket"]["specification"]["hash"], rec["config"]["effective_config_hash"],
                            rec["policy"]["policy_hash"], its["project"], its["ticket"], answer["ledger"]["node_id"], answer["ledger"]["commit"], registry._actor(), now))
                db.execute("INSERT INTO leases VALUES (?, ?, ?, 1, ?, ?, ?, ?)", (run_id, self.project_id, rec["repo"]["node_id"], self.token, os.getpid(), now, until))
                db.executemany("INSERT INTO claim_criteria VALUES (NULL, ?, ?, ?)", [(run_id, self.project_id, c) for c in answer["ticket"]["acceptance_criteria"]["ids"]])
                db.executemany("INSERT INTO claim_checks VALUES (NULL, ?, ?, ?)", [(run_id, v["criterion"], n) for v in answer["ticket"]["verification"] for n in v["checks"]])
                self._event(run_id, "claimed", expires_at=until)
            return "claimed", self._run(run_id)

    def go_on(self, run_id) -> str:
        """Ask for the approvals of this claim again: before each effect, and to go on after an interruption (spec §5, §9.4).

        Returns the commit of the ledger they were found in. If they, and no others, cannot be used now, the run is Blocked for good.
        """
        with self._alone():
            run, mark = self._able(run_id, ids.now()), self._mark()
            if run_id not in _UNRECORDED:
                try:
                    rec, answer, reread = self.ask(self.project_id, run["issue"], True)
                except (ValueError, RuntimeError, OSError, sqlite3.Error) as e:  # every refusal and failure of the core is one of these
                    why, answer = [f"it could not be asked ({e})"], {"ended": {}, "seen": {}}
                else:
                    why = self._refusal(run, answer)
                if why:  # also if the project or the clock went on meanwhile: what was found out does not depend on that
                    _UNRECORDED[run_id] = "; ".join(why), answer, mark
            unrecorded = _UNRECORDED.get(run_id)
            with self._tx():
                self._remember(*(unrecorded[1:] if unrecorded else (answer, mark)))
            if unrecorded:
                with self._tx():
                    self._open(run_id)
                    self._event(run_id, "blocked", unrecorded[0])
                del _UNRECORDED[run_id]
                raise Blocked(f"{run_id} is blocked: {unrecorded[0]}")
            with self._still(rec, reread):
                now, until = ids.lasting(SECONDS)
                resumed = self._able(run_id, now)["state"] == "interrupted"
                if resumed:
                    self._free()
                self._nothing_new(answer, mark)
                if resumed:
                    self._event(run_id, "resumed", expires_at=until)
                self._renew(run_id, now, until)
            self._found = rec, reread, answer, mark
            return answer["ledger"]["commit"]

    @contextlib.contextmanager
    def as_found(self):
        """A transaction in which all is as the last go_on() found it, for what has to be looked at in between and takes its time."""
        rec, reread, answer, mark = self._found
        with self._still(rec, reread):
            self._nothing_new(answer, mark)
            yield

    @staticmethod
    def _refusal(run, answer) -> list[str]:
        """Why the approvals of this claim cannot be used now. A newer one is not the one of the claim, and says that it has ended."""
        why, found = [], {r["requirement"]: r for r in answer["requirements"]}
        for kind in ("project", "ticket"):
            its, now = run[f"{kind}_approval"], found[f"{kind}-approval"]
            if answer["approvals"][kind] != its:
                said = "; ".join(now["reasons"]) or "another one is in force"
                why.append(f"the approval of the {kind}: {said}")
                if now["state"] != "unproved" and answer["ledger"]["node_id"] == run["ledger"]:  # it ended, or another one follows it in its chain
                    answer["ended"].setdefault(its, said)
        return why

    def beat(self, run_id):
        """The sign of the holder. Only in time: whoever was late has to reconcile, and to ask again."""
        with self._tx():
            now, until = ids.lasting(SECONDS)
            self._in_time(self._open(run_id), now)
            self._renew(run_id, now, until)

    def release(self, run_id, status) -> tuple[str, dict]:
        """("released", run), or ("unchanged", run) when it was already. `finished`: the work of this approval is done. `abandoned`: it is not."""
        if status not in CLOSED:
            raise ValueError(f"a run is released as one of {', '.join(CLOSED)}")
        unrecorded = _UNRECORDED.get(run_id)
        if unrecorded:  # what it proves does not go with the run
            with self._tx():
                self._run(run_id)
                self._remember(*unrecorded[1:])
        with self._tx():
            if (run := self._run(run_id))["state"] == status:
                return "unchanged", run
            run = self._open(run_id)
            self.quiet(run_id)
            if self.store.db.execute("SELECT 1 FROM attempts LEFT JOIN attempt_ends USING (run_id, number) WHERE run_id = ? AND outcome IS NULL", (run_id,)).fetchone():
                raise registry.RegistryError(f"an attempt of {run_id} has no end: settle it first")
            if self.store.db.execute("SELECT 1 FROM verifications LEFT JOIN verification_ends USING (run_id, number) WHERE run_id = ? AND status IS NULL", (run_id,)).fetchone():
                raise registry.RegistryError(f"a verification of {run_id} has no end: settle it first")
            if self.store.db.execute("SELECT 1 FROM reviews LEFT JOIN review_ends USING (run_id, number) WHERE run_id = ? AND status IS NULL", (run_id,)).fetchone():
                raise registry.RegistryError(f"a review of {run_id} has no end: settle it first")
            if status == "finished":
                if run["state"] == "blocked" or unrecorded:
                    raise Blocked(f"{run_id} is blocked: it cannot be finished")
                self._in_time(run, ids.now())
            elif unrecorded and run["state"] != "blocked":
                self._event(run_id, "blocked", unrecorded[0])
            self._event(run_id, status)
            self.store.db.execute("DELETE FROM leases WHERE run_id = ?", (run_id,))
            run = self._run(run_id)
        _UNRECORDED.pop(run_id, None)
        return "released", run

    def reconcile(self) -> dict | None:
        """The open run of this project, or None. If its holder is gone, or was late, that is recorded, and its place on the host is free. The repository stays its own."""
        with self._tx():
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
            self.quiet(run_id)
            self._event(run_id, "interrupted", why, why="its holder is gone" if lease["holder"] != self.token else "it was late", last_sign=lease["heartbeat_at"])
            self.store.db.execute("UPDATE leases SET slot = NULL, holder = NULL, pid = NULL WHERE run_id = ?", (run_id,))
            return self._run(run_id)
