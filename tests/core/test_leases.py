"""B2: who may work on a ticket now, and what became of every claim (spec v1 §5, §7, §9.4, §10; #42).

Everything is synthetic, and nothing has an effect outside of a temporary directory. The projects are records without a checkout, the
clock is a number of the test, and what is asked before work is taken is answered by the test. `Whole` asks the real questions, with
the synthetic GitHub, ledger and keys of test_tickets. A process that is gone is a `with` that ended, or a process that was killed.
"""
import contextlib
import dataclasses
import functools
import importlib
import json
import os
import re
import shutil
import signal
import sqlite3
import tempfile
import time
import unittest
import unittest.mock
import pathlib

from greenlight_core import approvals, cli, eligibility, identity, ids, intake, leases, policy, registry, verification
from support import ROOT, discard
from test_integrity import VALIDATOR
from test_approval_model import BASE, LEDGER as LEDGER_NODE
from test_tickets import BODY, CLOSED, NODE, Case as TicketCase, body, issue, reopened

ALIASES = ("api", "tool", "web")
START = 1_800_000_000
COMMIT, LEDGER, LEDGER_COMMIT = "c" * 40, "R_synthetic_ledger", "1" * 40
OTHER = "sha256:" + "f" * 64


def stamp(seconds):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(seconds))


def project(alias):
    return {"schema_version": 1, "project_id": ids.new_project_id(), "revision": 1, "alias": alias, "lifecycle": "REGISTERED",
            "repo": {"host": "github.com", "node_id": f"R_{alias}", "owner": "synthetic", "name": alias, "canonical_remote": f"github.com/synthetic/{alias}", "provisional": False},
            "base_branch": "main", "checkout_root": f"/nonexistent/{alias}", **policy.unconfigured(),
            "onboarding": {"state": "none", "plan_hash": None, "doctor": {"status": "ok", "observed_at": stamp(START), "reasons": []}},
            "blocked_reasons": [], "created_at": stamp(START), "updated_at": stamp(START)}


class Host(unittest.TestCase):
    """Three projects in one Registry. No test has it open while it starts a process: SQLite does not survive a fork."""
    shows = {}  # {criterion: the checks that show it}, as the tickets say it

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="greenlight-core-")).resolve()
        self.addCleanup(discard, self.tmp)
        self.db = self.tmp / "state" / "greenlight.db"
        self.clock = START
        p = unittest.mock.patch.object(ids, "lasting", lambda seconds: (stamp(self.clock), stamp(self.clock + seconds)))
        p.start()
        self.addCleanup(p.stop)
        self.enterContext(unittest.mock.patch.dict(leases._UNRECORDED, clear=True))  # it is of the process, and another test can have ended with something in it
        self.wrong = {}  # {alias: what is not as it was when the project was approved}
        self.over = {}  # {hash: why} of the approvals that are found to have ended
        self.ledger, self.heads = LEDGER, (LEDGER_COMMIT, COMMIT)  # its repository, and the commits of the ledger and of the base branch
        self.proved = ("ledger", "base branch")  # which of them are protected and whole
        self.during = lambda: None  # what happens while a question is being answered
        self.reread = ([], [])  # what the policy and the overrides say when they are read again
        self.asked = []
        with contextlib.closing(registry.Store(self.db, VALIDATOR)) as s:
            for alias in ALIASES:
                s.register(self.record(alias))
                s.apply_config(alias, self.shipped(), None)
            self.ids = {r["alias"]: r["project_id"] for r in s.list()}

    # ---------------------------------------------------------------- what is registered: other modules say more of it
    record = staticmethod(project)

    @staticmethod
    def shipped():
        return policy.read(VALIDATOR, cli.POLICY, "generic", 1)

    # ---------------------------------------------------------------- what is asked, and answered
    @staticmethod
    def approval(kind, alias, issue=0):
        return policy.digest([kind, alias, issue])

    def asking(self, store):
        def ask(project_id, issue, going_on=False):
            rec = store.get(project_id)
            alias = rec["alias"]
            self.asked.append((alias, issue, going_on))
            wrong = self.wrong.get(alias, {})
            if isinstance(wrong, Exception):
                raise wrong
            approvals = {"project": self.approval("project", alias), "ticket": self.approval("ticket", alias, issue)}
            states = dict.fromkeys(eligibility.REQUIREMENTS, "met")
            for what, now in wrong.items():
                if what in approvals:
                    state, approvals[what] = now if isinstance(now, tuple) else ("met", now)
                    states[f"{what}-approval"] = state
                else:
                    states[what] = now
            self.during()
            return rec, {"eligible": set(states.values()) == {"met"}, "commit": self.heads[1], "ledger": {"node_id": self.ledger, "commit": self.heads[0]}, "approvals": approvals, "ended": dict(self.over), "seen": {b: [self.ledger if b == "ledger" else f"R_{alias}", self.heads[b != "ledger"]] for b in self.proved},
                         "ticket": {"specification": {"hash": policy.digest(["text", alias, issue])}, "acceptance_criteria": {"ids": ["AC1", "AC2"]}, "verification": [{"criterion": c, "checks": list(self.shows.get(c, ()))} for c in ("AC1", "AC2")]},
                         "requirements": [{"requirement": r, "state": s, "reasons": [] if s == "met" else [f"synthetic {s}"]} for r, s in states.items()]}, lambda: self.reread
        return ask

    # ---------------------------------------------------------------- who works
    @contextlib.contextmanager
    def store(self):
        with contextlib.closing(registry.Store(self.db, VALIDATOR, create=False)) as s:
            yield s

    @contextlib.contextmanager
    def at(self, alias):
        """Somebody at work on a project. When it ends, that process is gone."""
        with self.store() as s, leases.holding(s, alias, self.asking(s)) as h:
            yield h

    def reconcile(self):
        with self.store() as s:
            out = leases.reconcile(s)
        return {a: out[self.ids[a]] for a in ALIASES if self.ids[a] in out}

    def claimed(self, alias="web", issue=12):
        """A run whose process is gone."""
        run_id = ids.new_run_id()
        with self.at(alias) as h:
            self.assertEqual(h.claim(run_id, issue)[0], "claimed")
        return run_id

    def interrupted(self, alias="web", issue=12):
        run_id = self.claimed(alias, issue)
        self.assertEqual(self.reconcile()[alias], "interrupted")
        return run_id

    # ---------------------------------------------------------------- what is stored
    def sql(self, statement, *args):
        with contextlib.closing(sqlite3.connect(self.db, isolation_level=None)) as c:
            return c.execute(statement, args).fetchall()

    def runs(self, alias="web"):
        with contextlib.closing(sqlite3.connect(self.db)) as c:
            return leases.history(c, self.ids[alias])

    def run_(self, run_id, alias="web"):
        return next(r for r in self.runs(alias) if r["run_id"] == run_id)

    def story(self, run_id, alias="web"):
        return [e["status"] for e in self.run_(run_id, alias)["events"]]

    def rows(self, project_id=None):
        """Every row of every table, or those of one project."""
        out = {}
        with contextlib.closing(sqlite3.connect(self.db)) as c:
            for t, in c.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'").fetchall():
                columns = [d[1] for d in c.execute(f"PRAGMA table_info({t})")]
                if project_id is None or "project_id" in columns:
                    out[t] = c.execute(f"SELECT * FROM {t}" + (" WHERE project_id = ?" if project_id else ""), (project_id,) if project_id else ()).fetchall()
        return out

    @contextlib.contextmanager
    def nothing(self):
        before = self.rows()
        yield
        self.assertEqual(self.rows(), before)

    @contextlib.contextmanager
    def only(self, alias):
        """AC10: nothing that belongs to another project changes."""
        before = {a: self.rows(self.ids[a]) for a in ALIASES if a != alias}
        yield
        self.assertEqual({a: self.rows(self.ids[a]) for a in before}, before)

    @contextlib.contextmanager
    def refused(self, words, kind=registry.RegistryError):
        """Nothing of the claims changes. What was found out besides can be new."""
        def rows():
            return {t: [x for x in r if t != "events" or x[2] != "github.observed"] for t, r in self.rows().items() if t not in ("seen_commits", "approval_ends")}
        before = rows()
        with self.assertRaises(kind) as ctx:
            yield ctx
        self.assertEqual(rows(), before)
        self.assertIn(words, str(ctx.exception))

    # ---------------------------------------------------------------- processes
    def process(self, work):
        """Start another process that does work() and stays. Returns (its pid, what it returned); the pid is None if it died."""
        out, says = os.pipe()
        pid = os.fork()
        if pid == 0:
            try:
                os.close(out)
                result = work()
                os.write(says, json.dumps(result).encode())
                os.close(says)
                signal.pause()
            except BaseException as e:  # noqa: BLE001 — the parent looks at it
                os.write(says, json.dumps({"error": f"{type(e).__name__}: {e}"}).encode())
            finally:
                os._exit(1)
        os.close(says)
        self.addCleanup(self.end, pid)
        with os.fdopen(out, "rb") as f:
            said = f.read()
        return pid, json.loads(said) if said else None

    def end(self, pid):
        with contextlib.suppress(ChildProcessError):  # it ended before, and the number can be of somebody else now
            if os.waitpid(pid, os.WNOHANG) == (0, 0):
                os.kill(pid, signal.SIGKILL)
                os.waitpid(pid, 0)


class Claim(Host):
    def test_what_a_claim_records(self):
        run_id = ids.new_run_id()
        with self.only("web"), self.at("web") as h:
            action, run = h.claim(run_id, 12)
            rec = h.store.get("web")
            self.assertEqual(action, "claimed")
            self.assertEqual(run, self.run_(run_id))
        self.assertEqual({k: v for k, v in run.items() if k not in ("events", "lease", "seq", "actor")}, {
            "run_id": run_id, "project_id": self.ids["web"], "repository": "R_web", "issue": 12, "revision": rec["revision"], "base_commit": COMMIT, "spec_hash": policy.digest(["text", "web", 12]),
            "effective_config_hash": rec["config"]["effective_config_hash"], "policy_hash": rec["policy"]["policy_hash"], "project_approval": self.approval("project", "web"),
            "ticket_approval": self.approval("ticket", "web", 12), "ledger": LEDGER, "ledger_commit": LEDGER_COMMIT, "claimed_at": stamp(START), "state": "active"})
        self.assertEqual((run["lease"]["pid"], run["lease"]["heartbeat_at"], run["lease"]["expires_at"], run["lease"]["slot"]), (os.getpid(), stamp(START), stamp(START + leases.SECONDS), 1))
        self.assertEqual([(e["status"], e["recorded_at"]) for e in run["events"]], [("claimed", stamp(START))])
        self.assertEqual(VALIDATOR.errors("event", {**json.loads((ROOT / "schemas/v1/examples/event.example.json").read_text()), "run_id": run_id}), [])  # an id that the contracts accept

    def test_it_records_what_shows_each_criterion(self):
        """C2.1: as the approved ticket says it. What a ticket says later, or another one, does not change that."""
        saw = []
        for alias, issue, shows in (("web", 12, {"AC1": ["types", "unit"]}), ("web", 13, {"AC2": ["unit"]}), ("api", 12, {})):
            self.shows = shows
            run_id = self.claimed(alias, issue)
            self.shows = {"AC1": ["other"], "AC2": ["other"]}
            with self.at(alias) as h:
                h.reconcile()
                h.go_on(run_id)
                saw.append((run_id, shows))
                for its_id, its in saw:
                    self.assertEqual(verification.shown_by(h.store, its_id), its)
                h.release(run_id, "abandoned")
        for statement in ("UPDATE claim_checks SET check_id = 'x'", "DELETE FROM claim_checks", f"INSERT OR REPLACE INTO claim_checks VALUES (1, '{saw[0][0]}', 'AC1', 'x')", f"INSERT OR REPLACE INTO claim_checks VALUES (NULL, '{saw[0][0]}', 'AC1', 'unit')"):
            with self.subTest(statement), self.assertRaisesRegex(sqlite3.IntegrityError, "append-only"):
                self.sql(statement)
        with contextlib.closing(sqlite3.connect(self.db)) as c, self.assertRaisesRegex(sqlite3.IntegrityError, "FOREIGN KEY"):  # of no claim, and of no criterion of one
            c.execute("PRAGMA foreign_keys = ON")
            c.execute("INSERT INTO claim_checks VALUES (NULL, ?, 'AC9', 'unit')", (saw[0][0],))

    def test_a_claim_from_before_tickets_said_what_shows_a_criterion(self):
        """Its registry has no place for that, and gets one. Nothing is made up for the claim."""
        self.shows = {"AC1": ["unit"]}
        run_id = self.claimed()
        self.sql("DROP TABLE claim_checks")
        with self.at("web") as h:
            self.assertEqual(verification.shown_by(h.store, run_id), {})
            h.reconcile()
            h.go_on(run_id)
            h.release(run_id, "abandoned")
        self.assertEqual({t for t, in self.sql("SELECT name FROM sqlite_master WHERE type = 'trigger' AND tbl_name = 'claim_checks'")}, {f"claim_checks_no_{what}" for what in ("update", "delete", "replace")})

    def test_of_many_processes_one_gets_it(self):
        """AC1, AC3: all at once, for the same ticket and for others, with the lock of the project and with the database alone."""
        def attempt(alias, issue, locked, gate):
            os.read(gate, 1)  # until the parent closes it: all of them at the same moment
            with contextlib.ExitStack() as stack:
                if not locked:
                    stack.enter_context(unittest.mock.patch.object(leases.fcntl, "flock"))
                try:
                    h = stack.enter_context(self.at(alias))
                    return h.claim(ids.new_run_id(), issue)[0]
                except leases.Held:
                    return "held"
                finally:
                    self.keep = stack.pop_all()  # it stays at work
        for what, tickets in (("the same ticket", [("web", 12)] * 8), ("tickets of one project", [("web", n) for n in range(1, 9)]), ("projects", [(a, 12) for a in ALIASES] * 3)):
            for locked in (True, False):
                with self.subTest(what, locked=locked):
                    pids, pipes = [], []
                    gate, opens = os.pipe()
                    for alias, issue in tickets:
                        out, says = os.pipe()
                        pid = os.fork()
                        if pid == 0:
                            said = "crashed"
                            try:
                                os.close(opens)
                                said = attempt(alias, issue, locked, gate)
                            except BaseException as e:  # noqa: BLE001
                                said = repr(e)
                            finally:
                                os.write(says, said.encode())
                                os.close(says)
                                signal.pause()
                                os._exit(0)
                        self.addCleanup(self.end, pid)
                        os.close(says)
                        pids.append(pid)
                        pipes.append(out)
                    os.close(gate)
                    os.close(opens)
                    said = []
                    for p in pipes:
                        with os.fdopen(p, "rb") as f:
                            said.append(f.read().decode())
                    self.assertEqual(sorted(said), ["claimed"] + ["held"] * (len(tickets) - 1))
                    self.assertEqual([len(self.sql(f"SELECT * FROM {t}")) for t in ("claims", "claim_events", "leases")], [1, 1, 1])
                    for pid in pids:
                        self.end(pid)
                    self.assertEqual(list(self.reconcile().values()), ["interrupted"])
                    (run_id, pid), = self.sql("SELECT run_id, project_id FROM leases")
                    with self.at(pid) as h:
                        h.release(run_id, "abandoned")
                    for t in ("claims", "claim_events"):  # the next round begins with an empty ledger
                        self.sql(f"DROP TRIGGER {t}_no_delete")
                    self.sql("DELETE FROM claim_events")
                    self.sql("DELETE FROM claims")
                    with self.store():
                        pass  # puts the triggers back

    def test_the_database_alone_keeps_one_lease_for_each_repository_and_one_implementation(self):
        run_id = self.claimed()
        lease = dict(zip(("run_id", "project_id", "repository", "slot", "holder", "pid", "heartbeat_at", "expires_at"), self.sql("SELECT run_id, project_id, repository, slot, holder, pid, heartbeat_at, expires_at FROM leases")[0]))
        free = {"run_id": "run_other", "project_id": self.ids["api"], "repository": "R_api", "slot": None, "holder": None, "pid": None}
        for what, row in (("the repository", {"repository": "R_web"}), ("the project", {"project_id": self.ids["web"]}), ("the run", {"run_id": run_id}), ("the host", {"slot": 1, "holder": "x", "pid": 1}),
                          ("a second place on the host", {"slot": 2, "holder": "x", "pid": 1}), ("a holder without a place", {"holder": "x", "pid": 1}), ("a place without a holder", {"slot": 1, "pid": 1}), ("a pid without a holder", {"pid": 1})):
            for insert in ("INSERT", "INSERT OR REPLACE", "INSERT OR IGNORE"):
                new = {**lease, **free, **row}
                with self.subTest(what, insert=insert), self.nothing():
                    with contextlib.suppress(sqlite3.IntegrityError):
                        self.sql(f"{insert} INTO leases ({', '.join(new)}) VALUES ({', '.join('?' * len(new))})", *new.values())
        self.sql(f"INSERT INTO leases ({', '.join({**lease, **free})}) VALUES (?, ?, ?, ?, ?, ?, ?, ?)", *{**lease, **free}.values())  # nothing is wrong with the rest of that row
        self.assertEqual(len(self.sql("SELECT * FROM leases")), 2)
        self.sql("UPDATE leases SET slot = NULL, holder = NULL, pid = NULL")
        for change in ("slot = 1, holder = 'x'", "holder = 'x', pid = 1", "slot = 1, pid = 1"):  # all of it, or nothing
            with self.nothing(), self.assertRaisesRegex(sqlite3.IntegrityError, "CHECK"):
                self.sql(f"UPDATE leases SET {change} WHERE run_id = 'run_other'")
        self.sql("UPDATE leases SET slot = 1, holder = 'x', pid = 1 WHERE run_id = ?", run_id)
        for change in ("slot = 1, holder = 'x', pid = 1", "repository = 'R_web'", f"project_id = '{self.ids['web']}'"):
            with self.nothing(), self.assertRaisesRegex(sqlite3.IntegrityError, "UNIQUE"):
                self.sql(f"UPDATE leases SET {change} WHERE run_id = 'run_other'")

    def test_the_ledger_is_append_only(self):
        self.claimed()
        with self.at("web") as h, h.store.tx():
            h._remember({"ended": {OTHER: "synthetic"}, "seen": {}}, h._mark())
        for t in ("claims", "claim_events", "approval_ends", "seen_commits"):
            for change in (f"UPDATE {t} SET project_id = 'x'", f"DELETE FROM {t}", f"INSERT OR REPLACE INTO {t} SELECT * FROM {t}"):
                with self.subTest(change), self.nothing(), self.assertRaisesRegex(sqlite3.IntegrityError, "append-only"):
                    self.sql(change)

    def test_the_same_run_is_claimed_once(self):
        """AC7: whoever does not know whether a claim was made repeats it. Nobody is asked, and nothing is written."""
        run_id = ids.new_run_id()
        with self.at("web") as h:
            h.claim(run_id, 12)
            self.asked.clear()
            with self.nothing():
                self.assertEqual(h.claim(run_id, 12), ("unchanged", self.run_(run_id)))
        with self.nothing(), self.at("web") as h:
            self.assertEqual(h.claim(run_id, 12)[1]["state"], "active")  # what was recorded: it says nothing about who is at work
        self.assertEqual(self.asked, [])
        with self.at("web") as h, self.refused("is another claim", registry.Conflict):
            h.claim(run_id, 13)
        with self.at("api") as h, self.refused("is another claim", registry.Conflict):
            h.claim(run_id, 12)
        for wrong in ("", "run_x", run_id + "\n", run_id.upper(), self.ids["web"]):
            with self.at("web") as h, self.refused("not a run id", ValueError):
                h.claim(wrong, 12)

    def test_what_is_not_eligible_is_not_claimed(self):
        for requirement in eligibility.REQUIREMENTS:
            for state in ("failed", "unproved"):
                with self.subTest(requirement, state=state):
                    self.wrong = {"web": {requirement: state}}
                    self.proved = ()
                    with self.at("web") as h, self.refused(f"{requirement}: synthetic {state}"):
                        h.claim(ids.new_run_id(), 12)
        self.wrong = {"web": identity.Unverified("no answer")}
        with self.at("web") as h, self.nothing(), self.assertRaises(identity.Unverified):
            h.claim(ids.new_run_id(), 12)

    def test_what_changes_while_it_is_evaluated(self):
        """Spec §5: the record at the revision that was evaluated, and the files right before the transaction."""
        def blocked():
            with self.store() as s:
                s.record_doctor(s.get("web"), ["synthetic"])
        for what, during, reread, words in (("the record, by a command that does not take the lock", blocked, ([], []), "changed while"), ("the policy", lambda: None, (["policy: drift"], []), "policy: drift"),
                                            ("a file that cannot be read", lambda: None, ([], ["cannot be read"]), "cannot be read")):
            with self.subTest(what):
                self.during, self.reread = during, reread
                with self.at("web") as h, self.assertRaisesRegex(registry.RegistryError, words):
                    h.claim(ids.new_run_id(), 12)
                self.assertEqual([self.sql(f"SELECT * FROM {t}") for t in ("claims", "claim_events", "leases")], [[], [], []])

    def test_what_is_read_when_nobody_else_can_write(self):
        """The files, and what every project has used until then; and the clock after that, so a lease is never born late."""
        def reread():
            self.assertTrue(h.store.db.in_transaction)
            self.clock += 2 * leases.SECONDS
            return [], []
        run_id = ids.new_run_id()
        with self.at("web") as h:
            h.ask = lambda *a, ask=h.ask: (*ask(*a)[:2], reread)
            h.claim(run_id, 12)
            self.assertEqual((self.run_(run_id)["lease"]["heartbeat_at"], self.run_(run_id)["lease"]["expires_at"]), (stamp(self.clock), stamp(self.clock + leases.SECONDS)))
            h.beat(run_id)

    def test_the_project_is_locked_while_it_is_evaluated(self):
        def operation():
            with self.assertRaisesRegex(registry.RegistryError, "another operation"), registry.project_lock(self.db.parent, self.ids["web"]):
                pass
            with registry.project_lock(self.db.parent, self.ids["api"]):  # and no other project
                pass
        self.during = operation
        run_id = self.claimed()
        with self.at("web") as h:
            h.reconcile()
            h.go_on(run_id)
        self.assertEqual(len(self.asked), 2)
        with registry.project_lock(self.db.parent, self.ids["web"]), self.at("web") as h, unittest.mock.patch.object(registry, "PATIENCE", 0):
            with self.refused("another operation"):
                h.claim(ids.new_run_id(), 13)
            with self.refused("another operation"):  # nobody was asked: that is no answer about the approvals
                h.go_on(run_id)
        self.assertEqual(self.run_(run_id)["state"], "active")

    def test_work_that_was_finished_is_not_taken_again(self):
        run_id = ids.new_run_id()
        with self.at("web") as h:
            h.claim(run_id, 12)
            h.release(run_id, "finished")
            with self.refused(f"{run_id} finished"):
                h.claim(ids.new_run_id(), 12)
            other = ids.new_run_id()
            h.claim(other, 13)  # another ticket
            h.release(other, "abandoned")
            again = ids.new_run_id()
            self.assertEqual(h.claim(again, 13)[0], "claimed")  # that work was not done
            h.release(again, "abandoned")
            self.wrong = {"web": {"ticket": OTHER}}  # signed again
            self.assertEqual(h.claim(ids.new_run_id(), 12)[0], "claimed")
        self.assertEqual([r["state"] for r in self.runs()], ["finished", "abandoned", "abandoned", "active"])
        self.sql("DROP TRIGGER claims_no_update")
        self.sql("UPDATE claims SET ticket_approval = ? WHERE ticket_approval = ?", self.approval("ticket", "web", 12), OTHER)
        with self.assertRaisesRegex(registry.InconsistentRecord, "does not add up"):  # nor is a ledger believed in which it was
            self.runs()


class OnePlace(Host):
    """AC3, AC10: one implementation on the host, and each repository with its own lease."""

    def test_one_implementation_at_a_time(self):
        with self.at("web") as web, self.at("api") as api:
            first, second = ids.new_run_id(), ids.new_run_id()
            web.claim(first, 12)
            with self.refused("another run is at work on this host", leases.Held):
                api.claim(second, 12)
            self.clock += 10 * leases.SECONDS
            with self.refused("another run is at work on this host", leases.Held):  # that it is late does not make room
                api.claim(second, 12)
            web.reconcile()
            web.go_on(first)
            web.release(first, "finished")
            self.assertEqual(api.claim(second, 12)[0], "claimed")

    def test_an_interrupted_run_keeps_its_repository_and_not_the_host(self):
        first = self.interrupted("web")
        with self.at("api") as api:
            second = ids.new_run_id()
            with self.only("api"):
                api.claim(second, 12)  # the same number, of another repository
            with self.at("web") as web:
                for issue in (12, 13):
                    with self.refused(f"{first} has the lease of this repository", leases.Held):
                        web.claim(ids.new_run_id(), issue)
                with self.refused("another run is at work on this host", leases.Held) as said:  # to go on it needs the place again
                    web.go_on(first)
                for theirs in (second, self.ids["api"], "api"):  # nor does it say whose it is
                    self.assertNotIn(theirs, str(said.exception))
                self.assertEqual(self.run_(first)["state"], "interrupted")
                api.release(second, "abandoned")
                self.assertEqual(web.go_on(first), LEDGER_COMMIT)
                with self.refused("another run is at work on this host", leases.Held):
                    api.claim(ids.new_run_id(), 12)

    def test_a_run_is_of_one_project(self):
        """AC2."""
        run_id = self.interrupted("web")
        with self.at("api") as h:
            for do in (h.go_on, h.beat, lambda r: h.release(r, "abandoned")):
                with self.refused("no run", registry.NotFound):
                    do(run_id)
            self.assertIsNone(h.reconcile())
        self.assertEqual(self.runs("api"), [])
        with self.at("web") as h, self.refused("no run", registry.NotFound):
            h.go_on(ids.new_run_id())
        with self.store() as s, self.assertRaises(registry.NotFound), leases.holding(s, "synthetic/web", None):
            pass


class Lease(Host):
    """AC4: heartbeat, expiry, release."""

    def test_a_heartbeat_in_time_renews_it(self):
        with self.at("web") as h:
            run_id = ids.new_run_id()
            h.claim(run_id, 12)
            for _ in range(3):
                self.clock += leases.SECONDS - 1
                with self.only("web"):
                    h.beat(run_id)
                lease = self.run_(run_id)["lease"]
                self.assertEqual((lease["heartbeat_at"], lease["expires_at"]), (stamp(self.clock), stamp(self.clock + leases.SECONDS)))
            self.assertEqual(self.story(run_id), ["claimed"])
            self.clock += leases.SECONDS  # to the second
            for do in (h.beat, h.go_on, lambda r: h.release(r, "finished")):
                with self.refused("expired", leases.Stale):
                    do(run_id)
            self.assertEqual(len(self.asked), 1)  # nor is anybody asked

    def test_only_its_holder_renews_it(self):
        run_id = self.claimed()
        with self.at("web") as h:  # another process, before the lease expired
            for do in (h.beat, h.go_on, lambda r: h.release(r, "finished"), lambda r: h.release(r, "abandoned")):
                with self.refused("reconcile", leases.Stale):
                    do(run_id)
            h.reconcile()
            with self.refused("interrupted", leases.Stale):  # it has no holder: to have one again it has to go on
                h.beat(run_id)

    def test_whoever_is_at_work_keeps_the_others_out(self):
        def work():
            self.keep = contextlib.ExitStack()
            return self.keep.enter_context(self.at("web")).claim(run_id, 12)[1]["lease"]["pid"]
        run_id = ids.new_run_id()
        pid, said = self.process(work)
        self.assertEqual(said, pid)
        self.clock += 10 * leases.SECONDS  # late, and alive: it could be in the middle of something
        with self.at("api"), self.assertRaises(leases.Held), self.at("api"):  # nor can one process be two holders
            pass
        with self.nothing():
            self.assertEqual(self.reconcile(), {"web": "held"})
            with self.assertRaisesRegex(leases.Held, "at work on this project"), self.at("web"):
                pass
        self.end(pid)
        self.assertEqual(self.reconcile(), {"web": "interrupted"})

    def test_a_child_is_not_the_holder(self):
        """It inherits everything, the lock too: that keeps the others out as long as it lives, and gives it no right to go on."""
        run_id = ids.new_run_id()
        with self.at("web") as h:
            h.claim(run_id, 12)
            out, says = os.pipe()
            pid = os.fork()
            if pid == 0:
                said = []
                try:
                    for do in (h.beat, h.go_on, lambda r: h.release(r, "abandoned"), lambda r: h.claim(r, 12), lambda r: h.claim(ids.new_run_id(), 12), lambda _: h.reconcile()):
                        try:
                            do(run_id)
                            said.append("done")
                        except registry.RegistryError as e:
                            said.append(str(e))
                finally:
                    os.write(says, json.dumps(said).encode())
                    os.close(says)
                    signal.pause()
                    os._exit(0)
            self.addCleanup(self.end, pid)
            os.close(says)
            with os.fdopen(out, "rb") as f:
                said = json.loads(f.read())
            self.assertEqual((len(said), {"the lock of this lease" in s for s in said}), (6, {True}), said)
            self.assertEqual(h.go_on(run_id), LEDGER_COMMIT)
        self.assertEqual(self.reconcile(), {"web": "held"})  # this process let go of it, and the child did not
        self.end(pid)
        self.assertEqual(self.reconcile(), {"web": "interrupted"})

    def test_a_holder_whose_lock_is_gone_does_nothing(self):
        run_id = ids.new_run_id()
        with self.store() as s:
            with leases.holding(s, "web", self.asking(s)) as h:
                h.claim(run_id, 12)
            for do in (h.beat, h.go_on, lambda r: h.release(r, "abandoned"), lambda r: h.claim(r, 12), lambda r: h.claim(ids.new_run_id(), 12), lambda _: h.reconcile()):
                with self.refused("lock"):
                    do(run_id)

    def test_release(self):
        for status in ("finished", "abandoned"):
            with self.subTest(status), self.at("web") as h:
                run_id = ids.new_run_id()
                h.claim(run_id, {"finished": 1, "abandoned": 2}[status])
                self.clock += 5
                with self.only("web"):
                    action, run = h.release(run_id, status)
                self.assertEqual((action, run["state"], run["lease"], [e["status"] for e in run["events"]]), ("released", status, None, ["claimed", status]))
                with self.nothing():
                    self.assertEqual(h.release(run_id, status), ("unchanged", run))
                with self.refused(f"is {status}"):
                    h.release(run_id, {"finished": "abandoned", "abandoned": "finished"}[status])
                for do in (h.beat, h.go_on):
                    with self.refused(f"is {status}"):
                        do(run_id)
                self.assertIsNone(h.reconcile())
        self.assertEqual(self.sql("SELECT * FROM leases"), [])
        with self.at("web") as h:
            run_id = ids.new_run_id()
            h.claim(run_id, 4)
            self.clock += leases.SECONDS
            self.assertEqual(h.release(run_id, "abandoned")[0], "released")  # to close is always allowed, also late
            run_id = ids.new_run_id()
            h.claim(run_id, 3)
            for wrong in ("blocked", "claimed", "resumed", ""):
                with self.refused("released as one of", ValueError):
                    h.release(run_id, wrong)

    def test_a_run_that_was_interrupted_did_not_finish(self):
        run_id = self.interrupted()
        with self.at("web") as h:
            with self.refused("interrupted", leases.Stale):
                h.release(run_id, "finished")
            self.assertEqual(h.release(run_id, "abandoned")[1]["state"], "abandoned")
        self.assertEqual(self.story(run_id), ["claimed", "interrupted", "abandoned"])


class Reconciliation(Host):
    """AC5."""

    def test_a_holder_that_is_gone(self):
        run_id = self.claimed()
        before = self.run_(run_id)["lease"]
        self.clock += 1  # long before it expires: the lock proves it, the clock does not
        with self.only("web"):
            self.assertEqual(self.reconcile(), {"web": "interrupted"})
        run = self.run_(run_id)
        self.assertEqual((run["state"], self.story(run_id)), ("interrupted", ["claimed", "interrupted"]))
        self.assertEqual(run["lease"], {**before, "slot": None, "holder": None, "pid": None})  # when it last gave a sign stays
        self.assertIn(str(os.getpid()), run["events"][-1]["reason"])
        self.clock += 10 * leases.SECONDS
        with self.nothing():
            self.assertEqual(self.reconcile(), {"web": "interrupted"})

    def test_nothing_takes_an_expired_lease_over(self):
        """Not even when its holder is gone: that has to be reconciled first, by whoever wants it, and the run goes on or is given up."""
        run_id = self.claimed()
        self.clock += 100 * leases.SECONDS
        with self.at("web") as h:
            for issue in (12, 13):
                with self.refused(f"{run_id} has the lease of this repository", leases.Held):
                    h.claim(ids.new_run_id(), issue)
            h.reconcile()
            for issue in (12, 13):
                with self.refused(f"{run_id} has the lease of this repository", leases.Held):
                    h.claim(ids.new_run_id(), issue)
            h.release(run_id, "abandoned")
            self.assertEqual(h.claim(ids.new_run_id(), 12)[0], "claimed")

    def test_a_failure_to_record_does_not_stop_the_others(self):
        """The database refuses to write about one of them."""
        self.interrupted("api")
        web = self.claimed("web")
        real = leases.Holder.reconcile

        for error in (sqlite3.OperationalError("I/O error"), OSError("I/O error")):
            def reconcile(h, error=error):
                if h.project_id == min(self.ids["api"], self.ids["web"]):
                    raise error
                return real(h)
            with unittest.mock.patch.object(leases.Holder, "reconcile", reconcile), self.store() as s:
                out = leases.reconcile(s)
            self.assertEqual(sorted(out.values()), ["I/O error", "interrupted"])
        self.assertEqual(self.reconcile()["web"], "interrupted")
        self.assertEqual(self.story(web), ["claimed", "interrupted"])

    def test_a_holder_that_was_late(self):
        """A computer that slept. The process is there, and has to ask again like any other."""
        with self.at("web") as h:
            run_id = ids.new_run_id()
            h.claim(run_id, 12)
            with self.nothing():
                self.assertEqual(h.reconcile()["state"], "active")  # in time: there is nothing to reconcile
            self.clock += leases.SECONDS
            self.assertEqual(h.reconcile()["state"], "interrupted")
            self.assertIn("expired", self.run_(run_id)["events"][-1]["reason"])
            h.go_on(run_id)
            self.assertEqual((self.story(run_id), self.run_(run_id)["lease"]["expires_at"]), (["claimed", "interrupted", "resumed"], stamp(self.clock + leases.SECONDS)))
            h.beat(run_id)

    def test_a_blocked_run_stays_blocked(self):
        run_id = ids.new_run_id()
        with self.at("web") as h:
            h.claim(run_id, 12)
            self.wrong = {"web": {"ticket": ("unproved", None)}}
            with self.assertRaises(leases.Blocked):
                h.go_on(run_id)
        self.wrong = {}
        self.assertEqual(self.reconcile(), {"web": "blocked"})
        self.assertEqual((self.story(run_id), self.run_(run_id)["lease"]["slot"]), (["claimed", "blocked", "interrupted"], None))  # the host is free again
        with self.at("web") as h:
            with self.refused("blocked", leases.Blocked):
                h.go_on(run_id)
            with self.refused("cannot be finished", leases.Blocked):
                h.release(run_id, "finished")
            self.assertEqual(h.release(run_id, "abandoned")[1]["state"], "abandoned")

    def test_one_that_cannot_be_reconciled_does_not_stop_the_others(self):
        runs = {}
        for alias in ("api", "tool"):
            runs[alias] = self.interrupted(alias)
        runs["web"] = self.claimed("web")
        self.sql("DROP TRIGGER claim_events_no_delete")
        self.sql("DELETE FROM claim_events WHERE run_id = ? AND status = 'claimed'", runs["api"])
        out = self.reconcile()
        self.assertIn("inconsistent", out.pop("api"))
        self.assertEqual(out, {"tool": "interrupted", "web": "interrupted"})
        with self.store() as s:
            os.chmod(self.tmp / "state" / f"lease-{self.ids['tool']}.lock", 0)
            out = leases.reconcile(s)
            self.assertIn("could not be opened", out[self.ids["tool"]])
            self.assertEqual(out[self.ids["web"]], "interrupted")


    def test_a_project_whose_record_is_damaged_does_not_keep_the_host(self):
        run_id = self.claimed("web")
        self.sql("UPDATE projects SET record_json = '{}' WHERE alias = 'web'")
        with self.at("api") as h, self.refused("is at work on this host", leases.Held):
            h.claim(ids.new_run_id(), 12)
        self.assertEqual(self.reconcile()["web"], "interrupted")
        with self.at("api") as h:
            self.assertEqual(h.claim(ids.new_run_id(), 12)[0], "claimed")
        with self.assertRaises(registry.InconsistentRecord), self.at("web"):
            pass
        self.assertEqual(self.story(run_id), ["claimed", "interrupted"])


class Approvals(Host):
    """AC8."""

    def test_the_same_approvals(self):
        with self.at("web") as h:
            run_id = ids.new_run_id()
            h.claim(run_id, 12)
            self.clock += 30
            self.wrong = {"web": {"issue": "failed", "dependencies": "unproved"}}  # its own pull request closed the Issue: the approvals decide
            with self.only("web"):
                self.assertEqual(h.go_on(run_id), LEDGER_COMMIT)
            self.assertEqual((self.story(run_id), self.run_(run_id)["lease"]["heartbeat_at"]), (["claimed"], stamp(self.clock)))  # and it is a sign of life
            self.assertEqual(self.asked, [("web", 12, False), ("web", 12, True)])

    def test_any_other_answer_blocks_it_for_good(self):
        """Also one that is good again later, a newer approval, and no answer at all (spec §5, "During a run")."""
        for n, (what, wrong, words, over) in enumerate((
                ("a newer approval of the project", {"project": OTHER}, "of the project: another one is in force", ["project"]), ("a newer approval of the ticket", {"ticket": OTHER}, "of the ticket: another one is in force", ["ticket"]),
                ("the project's has ended", {"project": ("failed", None)}, "of the project: synthetic failed", ["project"]), ("the ticket's has ended", {"ticket": ("failed", None)}, "of the ticket: synthetic failed", ["ticket"]),
                ("both", {"project": ("failed", None), "ticket": ("failed", None)}, "of the ticket", ["project", "ticket"]), ("one ended, the other is not proved", {"project": ("unproved", None), "ticket": ("failed", None)}, "of the project: synthetic unproved", ["ticket"]),
                ("the project's cannot be used now", {"project": ("unproved", None)}, "synthetic unproved", []), ("the ticket's cannot be used now", {"ticket": ("unproved", None)}, "synthetic unproved", []),
                ("the identity could not be asked", identity.Unverified("no answer"), "no answer", []), ("a record that does not add up", registry.InconsistentRecord("inconsistent"), "inconsistent", []), ("the disk", OSError(5, "I/O error"), "I/O error", [])), 1):
            for resumed in (False, True):
                with self.subTest(what, resumed=resumed), self.at("web") as h:
                    issue = 2 * n + resumed
                    run_id = ids.new_run_id()
                    h.claim(run_id, issue)
                    if resumed:
                        self.clock += leases.SECONDS
                        h.reconcile()
                    self.wrong = {"web": wrong}
                    before = leases.ended(h.store.db, self.ids["web"])
                    with self.only("web"), self.assertRaisesRegex(leases.Blocked, words):
                        h.go_on(run_id)
                    self.wrong = {}
                    self.asked.clear()
                    with self.refused(words, leases.Blocked):
                        h.go_on(run_id)
                    self.assertEqual(self.asked, [])  # nobody is asked again
                    run = self.run_(run_id)
                    self.assertEqual((run["state"], run["events"][-1]["status"], run["project_approval"], run["ticket_approval"]), ("blocked", "blocked", self.approval("project", "web"), self.approval("ticket", "web", issue)))
                    self.assertEqual(leases.ended(h.store.db, self.ids["web"]), before | {run[f"{k}_approval"] for k in over})
                    with self.refused("cannot be finished"):
                        h.release(run_id, "finished")
                    if not resumed:
                        h.beat(run_id)  # closing takes time too
                    h.release(run_id, "abandoned")

    def test_every_failure_of_the_core_is_no_answer(self):
        modules = [importlib.import_module(f"greenlight_core.{p.stem}") for p in (ROOT / "core/greenlight_core").glob("*.py") if p.stem != "__init__"]
        errors = {c for m in modules for c in vars(m).values() if isinstance(c, type) and issubclass(c, Exception) and c.__module__.startswith("greenlight_core") and c.__name__[0] != "_"}
        inside = {approvals.Unusable, approvals.Ended}  # like those with an underscore, they do not leave their module
        self.assertGreater(len(errors), 15)
        self.assertEqual({c for c in errors if not issubclass(c, (ValueError, RuntimeError, OSError, sqlite3.Error))} - inside, set())

    def test_another_ledger_says_nothing_about_an_approval_of_the_first(self):
        """The run stops, but nothing follows its approvals: they are in another chain, and could be used again with their own ledger."""
        for issue, theirs in ((1, {"project": OTHER, "ticket": OTHER}), (2, {"project": ("failed", None), "ticket": ("failed", None)})):
            run_id = ids.new_run_id()
            with self.subTest(theirs), self.at("web") as h:
                h.claim(run_id, issue)
                self.ledger, self.wrong = "R_another_ledger", {"web": theirs}
                with self.assertRaises(leases.Blocked):
                    h.go_on(run_id)
                h.release(run_id, "abandoned")
                self.assertEqual(leases.ended(h.store.db, self.ids["web"]), frozenset())
                self.ledger, self.wrong = LEDGER, {}
                again = ids.new_run_id()
                self.assertEqual(h.claim(again, issue)[0], "claimed")
                h.release(again, "abandoned")

    def test_an_end_that_a_run_saw_is_remembered(self):
        """Spec §5: from then on that approval is over on this host, whatever is found later."""
        with self.at("web") as h:
            run_id = ids.new_run_id()
            h.claim(run_id, 12)
            self.assertEqual(leases.ended(h.store.db, self.ids["web"]), frozenset())
            self.wrong, self.over = {"web": {"ticket": ("failed", None), "project": ("unproved", None)}}, {OTHER: "a newer one, that ended too"}
            with self.assertRaises(leases.Blocked):
                h.go_on(run_id)
            h.release(run_id, "abandoned")
            self.assertEqual(leases.ended(h.store.db, self.ids["web"]), {self.approval("ticket", "web", 12), OTHER})
            self.assertEqual(leases.ended(h.store.db, self.ids["api"]), frozenset())
            self.over = {self.approval("ticket", "web", 13): "synthetic", self.approval("ticket", "web", 12): "synthetic"}  # also one that a claim saw
            for _ in range(2):
                with self.only("web"), self.assertRaisesRegex(registry.RegistryError, "not eligible"):
                    h.claim(ids.new_run_id(), 13)
                self.assertEqual([r[2] for r in self.rows(self.ids["web"])["approval_ends"]], [OTHER, *(self.approval("ticket", "web", n) for n in (12, 13))])  # each of them once
            self.assertEqual(len(self.runs()), 1)

    def test_an_answer_that_could_not_be_recorded(self):
        """The run does not go on after it, also if the approvals can be used again when it is repeated."""
        run_id = ids.new_run_id()
        with self.at("web") as h:
            h.claim(run_id, 12)
            self.wrong = {"web": {"ticket": ("failed", None)}}
            with unittest.mock.patch.object(leases.Holder, "_event", side_effect=sqlite3.OperationalError("disk I/O error")), self.assertRaises(sqlite3.OperationalError):
                h.go_on(run_id)
            self.assertEqual(self.run_(run_id)["state"], "active")
            self.assertEqual(leases.ended(h.store.db, self.ids["web"]), {self.approval("ticket", "web", 12)})  # what it proved does not wait for that
            self.wrong = {}
            self.asked.clear()
            with self.refused("cannot be finished", leases.Blocked):
                h.release(run_id, "finished")
        with self.at("web") as h:  # the same process, as another holder
            h.reconcile()
            with self.assertRaisesRegex(leases.Blocked, "synthetic failed"):
                h.go_on(run_id)
            self.assertEqual((self.asked, self.story(run_id), leases.ended(h.store.db, self.ids["web"])), ([], ["claimed", "interrupted", "blocked"], {self.approval("ticket", "web", 12)}))
        self.assertEqual(leases._UNRECORDED, {})

    def test_an_answer_that_could_not_be_recorded_and_a_run_that_is_given_up(self):
        """What it proved is not lost with the run. Nor does it take back what another process has seen since."""
        def fail(h, run_id):
            self.wrong, self.heads = {"web": {"ticket": ("failed", None)}}, (str(issue + 1) * 40, "d" * 40)
            with unittest.mock.patch.object(leases.Holder, "_remember", side_effect=sqlite3.OperationalError("disk I/O error")), self.nothing(), self.assertRaises(sqlite3.OperationalError):
                h.go_on(run_id)
            self.wrong = {}

        def seen():
            with contextlib.closing(sqlite3.connect(self.db)) as c:
                return leases.seen(c, self.ids["web"], LEDGER)
        for issue, meanwhile in ((1, False), (2, True)):
            run_id = ids.new_run_id()
            with self.subTest(meanwhile=meanwhile), self.at("web") as h:
                h.claim(run_id, issue)
                fail(h, run_id)
                if meanwhile:
                    with h.store.tx():
                        h._remember({"ended": {}, "seen": {"base branch": ["R_web", "e" * 40]}}, h._mark())
                with self.at("api") as other, self.refused("no run", registry.NotFound):  # it is nobody else's
                    other.release(run_id, "abandoned")
                self.assertEqual(leases.ended(h.store.db, self.ids["api"]), frozenset())
                with unittest.mock.patch.object(leases.Holder, "_event", side_effect=sqlite3.OperationalError("disk I/O error")), self.assertRaises(sqlite3.OperationalError):
                    h.release(run_id, "abandoned")
                self.assertIn(self.approval("ticket", "web", issue), leases.ended(h.store.db, self.ids["web"]))
                self.assertIn(run_id, leases._UNRECORDED)
                self.assertEqual(h.release(run_id, "abandoned")[0], "released")
                self.assertEqual((self.story(run_id), seen()), (["claimed", "blocked", "abandoned"], ([str(issue + 1) * 40], [("e" if meanwhile else "d") * 40])))  # of the other branch it still counts
                self.assertIn(self.approval("ticket", "web", issue), leases.ended(h.store.db, self.ids["web"]))
                self.assertEqual(leases._UNRECORDED, {})

    def test_a_record_of_the_answer_that_only_looked_like_a_failure(self):
        real, run_id = registry.Store.tx, ids.new_run_id()

        @contextlib.contextmanager
        def tx(store):
            with real(store):
                yield
            if self.story(run_id)[-1] == "blocked":
                raise sqlite3.OperationalError("disk I/O error")
        with self.at("web") as h:
            h.claim(run_id, 12)
            self.wrong = {"web": {"ticket": ("failed", None)}}
            with unittest.mock.patch.object(registry.Store, "tx", tx), self.assertRaises(sqlite3.OperationalError):
                h.go_on(run_id)
            self.assertIn(run_id, leases._UNRECORDED)
            with self.refused("synthetic failed", leases.Blocked):
                h.go_on(run_id)
            h.release(run_id, "abandoned")
        self.assertEqual((self.story(run_id), leases._UNRECORDED), (["claimed", "blocked", "abandoned"], {}))

    def test_how_far_the_branches_were_seen(self):
        """Spec §5: neither goes back behind the last commit of it that this host has seen, also when the answer was not good."""
        def seen(alias, ledger=LEDGER):
            with contextlib.closing(sqlite3.connect(self.db)) as c:
                return leases.seen(c, self.ids[alias], ledger)
        self.assertEqual(seen("web"), ([], []))
        run_id = ids.new_run_id()
        with self.at("web") as h:
            h.claim(run_id, 12)
            self.assertEqual(seen("web"), ([LEDGER_COMMIT], [COMMIT]))
            for self.heads in (("2" * 40, COMMIT), ("2" * 40, "d" * 40)):
                for _ in range(2):
                    self.assertEqual(h.go_on(run_id), "2" * 40)
                self.assertEqual(seen("web"), (["2" * 40], [self.heads[1]]))
            self.assertEqual(len(self.rows(self.ids["web"])["seen_commits"]), 4)  # each of them once
            self.assertEqual(self.story(run_id), ["claimed"])
            self.assertEqual(seen("api"), (["2" * 40], []))  # the ledger is of the whole host, the base branch is not
            self.heads, self.wrong = ("3" * 40, "e" * 40), {"web": {"ticket": ("unproved", None)}}
            with self.assertRaises(leases.Blocked):
                h.go_on(run_id)
            self.assertEqual(seen("web"), (["3" * 40], ["e" * 40]))
            h.release(run_id, "abandoned")
            self.heads, self.proved = ("4" * 40, "f" * 40), ("ledger",)
            for _ in range(2):
                with self.assertRaisesRegex(registry.RegistryError, "not eligible"):
                    h.claim(ids.new_run_id(), 12)
            self.assertEqual((seen("web"), len(self.runs()), len(self.rows(self.ids["web"])["seen_commits"])), ((["4" * 40], ["e" * 40]), 1, 7))
        self.heads, self.wrong, self.proved = ("5" * 40, "a" * 40), {}, ("ledger", "base branch")
        with self.at("api") as h:
            h.claim(ids.new_run_id(), 12)
        self.assertEqual((seen("web"), seen("api")), ((["4" * 40, "5" * 40], ["e" * 40]), (["4" * 40, "5" * 40], ["a" * 40])))
        with self.at("web") as h, h.store.tx():
            h._remember({"ended": {}, "seen": {"ledger": ["R_another_ledger", "6" * 40]}}, h._mark())
            rows = len(self.sql("SELECT * FROM seen_commits"))
            h._remember({"ended": {}, "seen": {"ledger": [LEDGER, "4" * 40]}}, h._mark())  # back to the first one, that is where it was
            self.assertEqual(len(h.store.db.execute("SELECT * FROM seen_commits").fetchall()), rows + 1)
        self.assertEqual((seen("web", "R_another_ledger"), seen("web")), ((["6" * 40], ["e" * 40]), (["4" * 40, "5" * 40], ["e" * 40])))

    def test_what_was_found_out_stays_whatever_comes_of_it(self):
        """A good answer that is of no use, because the place is taken, the project changed or it came too late, has still seen what it has seen."""
        def seen():
            with contextlib.closing(sqlite3.connect(self.db)) as c:
                return leases.seen(c, self.ids["web"], LEDGER)

        def changed():
            with self.store() as s:
                s.record_doctor(s.get("web"), [])

        def late():
            self.clock += leases.SECONDS
        first = self.interrupted("web")
        with self.at("api") as api, self.at("web") as h:
            run_id = ids.new_run_id()
            self.heads = "a" * 40, "a" * 40
            api.claim(run_id, 12)
            for n, (what, words, during) in enumerate((("the place is taken", "at work on this host", lambda: None), ("the project changed", "changed while", changed)), 2):
                self.heads, self.during = (str(n) * 40, str(n) * 40), during
                with self.subTest(what), self.assertRaisesRegex(registry.RegistryError, words):
                    h.go_on(first)
                self.assertEqual(seen(), ([str(n) * 40, "a" * 40], [str(n) * 40]))
            self.during = lambda: None
            h.release(first, "abandoned")
            self.heads = "4" * 40, "4" * 40
            with self.refused("at work on this host", leases.Held):
                h.claim(ids.new_run_id(), 12)
            self.assertEqual(seen(), (["4" * 40, "a" * 40], ["4" * 40]))
            api.release(run_id, "abandoned")
            second = ids.new_run_id()
            h.claim(second, 12)
            self.heads, self.during = ("5" * 40, "5" * 40), late
            with self.refused("expired", leases.Stale):
                h.go_on(second)
            self.assertEqual(seen(), (["5" * 40, "a" * 40], ["5" * 40]))

    def test_another_project_that_sees_a_newer_ledger_meanwhile(self):
        """The answer was not compared with it, so it is no answer."""
        first, newer = self.interrupted("web"), iter("23")

        def another():
            self.during, before = lambda: None, self.heads
            self.heads = next(newer) * 40, COMMIT
            with self.at("api") as h:
                run_id = ids.new_run_id()
                h.claim(run_id, 12)
                h.release(run_id, "abandoned")
            self.heads = before
        with self.at("web") as h:
            self.during = another
            with self.assertRaisesRegex(registry.RegistryError, "changed while"):
                h.go_on(first)
            self.assertEqual(self.story(first), ["claimed", "interrupted"])
            h.release(first, "abandoned")
            self.during = another
            with self.assertRaisesRegex(registry.RegistryError, "changed while"):
                h.claim(ids.new_run_id(), 12)
            self.assertEqual(len(self.runs()), 1)

            def the_same():
                with self.at("api") as h:
                    self.during = lambda: None
                    self.assertRaises(registry.RegistryError, h.claim, ids.new_run_id(), 12)

            def another_ledger():
                with self.store() as s, leases.holding(s, "api", None) as api, s.tx():
                    api._remember({"ended": {}, "seen": {"ledger": ["R_another_ledger", "9" * 40]}}, api._mark())
            for self.during in (the_same, another_ledger):  # it was compared with the first one, and the other is none of its own
                self.heads, self.wrong = ("7" * 40, COMMIT), {"api": {"issue": "failed"}}
                run_id = ids.new_run_id()
                self.assertEqual(h.claim(run_id, 14)[0], "claimed")
                h.release(run_id, "abandoned")

            def its_own_branch():
                with self.store() as s, leases.holding(s, "api", None) as api, s.tx():
                    api._remember({"ended": {}, "seen": {"base branch": [LEDGER, "d" * 40]}}, api._mark())
            self.during = its_own_branch  # that is nobody else's, not even if it is another branch of the repository of the ledger
            self.assertEqual(h.claim(ids.new_run_id(), 12)[0], "claimed")

    def test_a_run_that_goes_on(self):
        run_id = self.interrupted()
        with self.only("web"), self.at("web") as h:
            self.assertEqual(h.go_on(run_id), LEDGER_COMMIT)
            lease = self.run_(run_id)["lease"]
            self.assertEqual((self.run_(run_id)["state"], self.story(run_id), lease["slot"], lease["pid"], lease["holder"]), ("active", ["claimed", "interrupted", "resumed"], 1, os.getpid(), h.token))
            h.go_on(run_id)  # it is at work already: only asked again
            self.assertEqual(self.story(run_id), ["claimed", "interrupted", "resumed"])
            h.release(run_id, "finished")
        self.assertEqual(len(self.runs()), 1)

    def test_what_changes_while_it_is_asked(self):
        """That is no answer: nothing is recorded, and it can be asked again."""
        run_id = self.interrupted()

        def late():
            self.clock += leases.SECONDS

        def changed():
            with self.store() as s:
                s.record_doctor(s.get("web"), [])
        with self.at("web") as h:
            self.reread = (["policy: drift"], [])
            with self.refused("policy: drift"):
                h.go_on(run_id)
            self.reread, self.during = ([], []), changed
            with self.assertRaisesRegex(registry.RegistryError, "changed while"):
                h.go_on(run_id)
            self.assertEqual(self.story(run_id), ["claimed", "interrupted"])
            self.during = lambda: None
            h.go_on(run_id)
            self.during = late
            with self.refused("expired", leases.Stale):
                h.go_on(run_id)
            h.reconcile()
            self.during = lambda: None
            h.go_on(run_id)
            self.during, self.wrong = late, {"web": {"ticket": ("failed", None)}}
            with self.assertRaises(leases.Blocked):  # but what was found out is not forgotten, however late
                h.go_on(run_id)
        self.assertEqual(self.run_(run_id)["state"], "blocked")


class Ledger(Host):
    """AC6: what is stored is believed only if it tells one story."""

    def test_a_lease_without_a_time(self):
        run_id = self.claimed()
        for column in ("heartbeat_at", "expires_at"):
            for wrong in ("invalid", "", stamp(START) + "\n", "2027-01-15 08:00:00", 1_800_000_000):  # as text, some of them are never over
                with self.subTest(column, wrong=wrong):
                    (good,), = self.sql(f"SELECT {column} FROM leases")
                    self.sql(f"UPDATE leases SET {column} = ?", wrong)
                    with self.assertRaisesRegex(registry.InconsistentRecord, run_id):
                        self.runs()
                    self.sql(f"UPDATE leases SET {column} = ?", good)
        self.assertEqual(self.runs()[0]["state"], "active")

    def test_every_order_of_events(self):
        """Exactly the stories that can happen are read, up to five events."""
        run_id = self.claimed()
        self.sql("DROP TRIGGER claim_events_no_delete")
        # the states, with "blocked" told apart by whether somebody still holds the lease
        steps = {None: {"claimed": "active"}, "active": {"interrupted": "interrupted", "blocked": "blocked, held", "finished": "finished", "abandoned": "abandoned"},
                 "interrupted": {"resumed": "active", "blocked": "blocked", "abandoned": "abandoned"}, "blocked, held": {"interrupted": "blocked", "abandoned": "abandoned"}, "blocked": {"abandoned": "abandoned"}, "finished": {}, "abandoned": {}}
        statuses = ("claimed", "interrupted", "resumed", "blocked", "finished", "abandoned")
        stories = {(): None}
        for _ in range(5):
            stories.update({(*s, e): steps[state][e] for s, state in list(stories.items()) for e in steps[state]})
        del stories[()]
        holds = {"active": True, "blocked, held": True, "interrupted": False, "blocked": False, "finished": None, "abandoned": None}
        lease = self.sql("SELECT * FROM leases")[0]
        with contextlib.closing(sqlite3.connect(self.db, isolation_level=None)) as c:
            def tell(story, held):
                c.execute("DELETE FROM claim_events")
                c.execute("DELETE FROM leases")
                for e in story:
                    c.execute("INSERT INTO claim_events VALUES (NULL, ?, ?, ?, '', ?)", (run_id, self.ids["web"], e, stamp(START)))
                if held is not None:
                    c.execute(f"INSERT INTO leases VALUES ({', '.join('?' * len(lease))})", lease)
                    held or c.execute("UPDATE leases SET slot = NULL, holder = NULL, pid = NULL")
                try:
                    return leases.history(c, self.ids["web"])[0]["state"]
                except registry.InconsistentRecord:
                    return "inconsistent"

            for story, state in stories.items():
                for held in (True, False, None):
                    with self.subTest(story, held=held):
                        self.assertEqual(tell(story, held), state.split(",")[0] if held is holds[state] else "inconsistent")
                for e in statuses:
                    if e not in steps[state]:
                        self.assertEqual({tell((*story, e), held) for held in (True, False, None)}, {"inconsistent"}, (story, e))
            for e in statuses[1:]:
                self.assertEqual({tell((e,), held) for held in (True, False, None)}, {"inconsistent"})
            self.assertEqual(tell((), True), "inconsistent")

    def test_it_is_read_at_one_moment(self):
        """What somebody else writes between two of the tables is not a history that does not add up."""
        real, runs = leases._rows, []

        def rows(conn, table, project_id):
            out = real(conn, table, project_id)
            if not runs:
                runs.append(None)
                runs[0] = self.claimed()
            return out
        with unittest.mock.patch.object(leases, "_rows", rows):
            self.assertEqual(self.runs(), [])  # as it was when the reading began
        self.assertEqual([r["run_id"] for r in self.runs()], runs)

    def test_the_documents_say_the_same(self):
        text = (ROOT / "docs/leases.md").read_text(encoding="utf-8")
        self.assertIn(f"{leases.SECONDS} seconds after that heartbeat", text)
        rows = {r[1].strip(" `"): (re.findall(r"`(\w+)`", r[2].split(":")[0]), re.findall(r"`(\w+)`", r[4].replace("(it stays `blocked`)", ""))) for r in (line.split("|") for line in text[text.index("| State |"):].split("\n\n")[0].splitlines()[2:])}
        reached = {s: {e for after in leases._AFTER.values() for e, state in after.items() if state == s and (s, e) != ("blocked", "interrupted")} for s in rows}
        self.assertEqual({s: (set(by), set(then)) for s, (by, then) in rows.items()}, {s: (reached[s], set(leases._AFTER.get(s, ()))) for s in (*filter(None, leases._AFTER), *leases.CLOSED)})
        for name in ("claim", "go_on", "beat", "release", "reconcile"):
            self.assertIn(f"| `{name}(", text)
            self.assertTrue(hasattr(leases.Holder, name))

    def test_two_claims_at_the_same_time(self):
        """Each of them a good story, and together none: the first one still had the repository."""
        first, second = ids.new_run_id(), ids.new_run_id()
        with self.at("web") as h:
            for run_id in (first, second):
                h.claim(run_id, 12)
                h.release(run_id, "abandoned")
        self.assertEqual([r["state"] for r in self.runs()], ["abandoned", "abandoned"])
        (a, b, c, d) = [r[0] for r in self.sql("SELECT seq FROM claim_events ORDER BY seq")]
        self.sql("DROP TRIGGER claim_events_no_update")
        self.sql("UPDATE claim_events SET status = 'interrupted' WHERE seq = ?", b)  # it never ended
        self.sql("INSERT INTO leases VALUES (?, ?, 'R_web', NULL, NULL, NULL, ?, ?)", first, self.ids["web"], stamp(START), stamp(START + 1))
        with self.assertRaisesRegex(registry.InconsistentRecord, second):
            self.runs()
        self.sql("DELETE FROM leases")
        self.sql("UPDATE claim_events SET status = 'abandoned' WHERE seq = ?", b)
        self.assertEqual(len(self.runs()), 2)
        for seq, now in ((b, -1), (c, b), (-1, c)):  # the end of the first one, after the second one was claimed
            self.sql("UPDATE claim_events SET seq = ? WHERE seq = ?", now, seq)
        with self.assertRaisesRegex(registry.InconsistentRecord, second):
            self.runs()
        self.sql("DROP TRIGGER claim_events_no_delete")
        self.sql("DELETE FROM claim_events WHERE run_id = ?", second)
        with self.assertRaisesRegex(registry.InconsistentRecord, second):
            self.runs()

    def test_rows_of_another(self):
        """A claim, an event or a lease that says it is of another project or repository, or that is not there."""
        web, api = self.interrupted("web"), self.interrupted("api")
        saved = self.tmp / "saved"
        shutil.copytree(self.tmp / "state", saved)
        moved = [f"UPDATE {t} SET project_id = '{self.ids['tool']}' WHERE run_id = '{web}'" for t in ("claims", "claim_events", "leases")]
        for what, changes in (("the claim", moved[:1]), ("its events", moved[1:2]), ("the lease", moved[2:]), ("all of it", moved), ("the lease, of another repository", [f"UPDATE leases SET repository = 'R_other' WHERE run_id = '{web}'"]),
                              ("the claim, of another repository", [f"UPDATE claims SET repository = 'R_other' WHERE run_id = '{web}'"]), ("both, of another repository", [f"UPDATE {t} SET repository = 'R_other' WHERE run_id = '{web}'" for t in ("claims", "leases")]),
                              ("no lease", [f"DELETE FROM leases WHERE run_id = '{web}'"])):
            with self.subTest(what):
                shutil.rmtree(self.tmp / "state")
                shutil.copytree(saved, self.tmp / "state")
                for t in ("claims", "claim_events"):
                    self.sql(f"DROP TRIGGER {t}_no_update")
                for change in changes:
                    self.sql(change)
                self.assertEqual(self.runs("api")[0]["run_id"], api)
                for alias in ("web", "tool") if changes[0] in moved else ("web",):
                    if (what, alias) != ("all of it", "web"):  # nothing is left there
                        with self.assertRaises(registry.InconsistentRecord):
                            self.runs(alias)
                        with self.at(alias) as h, self.nothing():
                            for do in (h.go_on, h.beat, lambda r: h.release(r, "abandoned"), lambda _: h.reconcile(), lambda _: h.claim(ids.new_run_id(), 13)):
                                self.assertRaises(registry.InconsistentRecord, do, web)

    def test_a_registry_from_before(self):
        """The first command that opens it adds the tables, and changes no row."""
        new = ("leases", "claim_events", "claims", "approval_ends", "seen_commits")
        for t in new:
            self.sql(f"DROP TABLE {t}")
        before = self.rows()
        with self.store() as s:
            self.assertEqual(leases.history(s.db, self.ids["web"]), [])
        after = self.rows()
        self.assertEqual({t: after.pop(t) for t in new}, {t: [] for t in new})
        self.assertEqual(after, before)


TOLD = {"claimed": ["run.started", "lease.acquired", "phase.transition"], "interrupted": ["lease.expired"], "resumed": ["lease.acquired"], "blocked": ["phase.transition"], **dict.fromkeys(("finished", "abandoned"), ["lease.released", "run.finished"])}


class Interrupted(Host):
    """AC9: every write of every operation, killed or failing, before and after it had its effect. Then what the documents say to do."""

    def operations(self):
        """{name: (what comes before, the operation, the story it has to tell when nothing goes wrong)}. All of them in one process."""
        def claim(h, run_id):
            h.claim(run_id, 12)

        def late(h, run_id):
            claim(h, run_id)
            self.clock += leases.SECONDS

        def interrupted(h, run_id):
            late(h, run_id)
            h.reconcile()

        def refuse(h, run_id):
            claim(h, run_id)
            self.wrong = {"web": {"ticket": ("failed", None)}}

        def go_on(h, run_id):
            self.heads = "2" * 40, COMMIT
            with contextlib.suppress(leases.Blocked):
                h.go_on(run_id)
        return {"claim": (lambda h, r: None, claim, ["claimed"]), "beat": (claim, lambda h, r: h.beat(r), ["claimed"]), "ask": (claim, go_on, ["claimed"]), "resume": (interrupted, go_on, ["claimed", "interrupted", "resumed"]),
                "block": (refuse, go_on, ["claimed", "blocked"]), "reconcile": (late, lambda h, r: h.reconcile(), ["claimed", "interrupted"]),
                "finish": (claim, lambda h, r: h.release(r, "finished"), ["claimed", "finished"]), "abandon": (interrupted, lambda h, r: h.release(r, "abandoned"), ["claimed", "interrupted", "abandoned"])}

    def child(self, name, action, n, again):
        """Carry out one operation in another process where `action` happens at its n-th point. Returns what became of it, and its points."""
        before, do, _ = self.operations()[name]
        run_id = self.run_id
        real, count, commits = sqlite3.connect, [None], []

        def point():
            if count[0] is not None:
                count[0] += 1
                if count[0] == n:
                    if action == "kill":
                        os.kill(os.getpid(), signal.SIGKILL)
                    raise sqlite3.OperationalError("disk I/O error")

        class Connection(sqlite3.Connection):
            def execute(self, sql, *a):
                if sql.startswith("SELECT") or sql in ("BEGIN", "ROLLBACK", "BEGIN IMMEDIATE"):
                    return super().execute(sql, *a)
                if sql == "COMMIT":
                    commits.append(sql)
                    point()
                out = super().execute(sql, *a)
                point()
                return out

        def work():
            with unittest.mock.patch.object(registry.sqlite3, "connect", lambda *a, **kw: real(*a, factory=Connection, **kw)), self.at("web") as h:
                before(h, run_id)
                count[0] = 0
                commits.clear()
                failed = None
                try:
                    do(h, run_id)
                except sqlite3.OperationalError as e:
                    failed = str(e)
                    if again:
                        do(h, run_id)  # in the same process, with the same lock
                return [failed, count[0], len(commits)]
        pid, said = self.process(work)
        self.end(pid)
        return said

    def test_at_every_write(self):
        points = {}
        for name, (_, _, story) in self.operations().items():
            for action, again in (("kill", False), ("error", False), ("error", True)):
                n = 0
                while True:
                    n += 1
                    shutil.rmtree(self.tmp / "state")
                    Host.setUp(self)
                    self.run_id = ids.new_run_id()
                    others = {a: self.rows(self.ids[a]) for a in ("api", "tool")}
                    said = self.child(name, action, n, again)
                    if said is not None and said[0] is None:
                        self.assertEqual(said[1:], [n - 1, 2 if name in ("claim", "ask", "resume", "block") else 1])  # every point was one round; what was found out is written before the rest
                        break
                    with self.subTest(name, action=action, n=n, again=again):
                        self.assertEqual(said and said[0], None if action == "kill" else "disk I/O error")
                        self.recover(story, again)
                        self.assertEqual({a: self.rows(self.ids[a]) for a in others}, others)
                        with self.at("api") as h:  # and the host has its place again
                            self.assertEqual(h.claim(ids.new_run_id(), 1)[0], "claimed")
                points[name] = n - 1
        self.assertEqual(points, {"claim": 12, "beat": 3, "ask": 6, "resume": 8, "block": 9, "reconcile": 5, "finish": 6, "abandon": 6})  # after each statement, before and after the commit

    def recover(self, story, again):
        """What is there is the state before the operation or the one after it, and it can be brought to its end from both."""
        runs = self.runs()
        said = [e["status"] for r in runs for e in r["events"]]
        self.assertIn(said, (story, story[:-1]))
        self.assertEqual([k for k, in self.sql("SELECT type FROM events WHERE run_id IS NOT NULL ORDER BY event_id")], [k for status in said for k in TOLD[status]])  # the Journal has what the ledger has, and no more
        if again:
            self.assertEqual(said, story)  # repeated by whoever saw it fail: as if nothing had happened
        self.clock += 3 * leases.SECONDS
        self.wrong = {}
        state = self.reconcile().get("web")
        with self.nothing():
            self.assertEqual(self.reconcile().get("web"), state)
        with self.at("web") as h:
            if not runs:
                self.assertEqual(state, None)
                h.claim(self.run_id, 12)
            else:
                with self.nothing():
                    self.assertEqual(h.claim(self.run_id, 12)[0], "unchanged")  # the claim is never made twice
            state = self.run_(self.run_id)["state"]
            if state == "interrupted":
                h.go_on(self.run_id)
            if state in ("interrupted", "active"):
                h.release(self.run_id, "finished")
            elif state == "blocked":
                self.assertRaises(leases.Blocked, h.go_on, self.run_id)
                h.release(self.run_id, "abandoned")
        self.assertEqual(len(self.runs()), 1)
        self.assertEqual(self.sql("SELECT * FROM leases"), [])


class Whole(TicketCase):
    """The real questions, about a project and a ticket that only this test approved."""

    def setUp(self):
        super().setUp()
        self.given = self.everything_approved()
        self.home = self.w.ghome

    @contextlib.contextmanager
    def at(self, sources=..., ready=...):
        real = registry.load_one

        def load(*a):
            rec, inputs = real(*a)
            return {**rec, "lifecycle": "READY", "config": {**rec["config"], "approved_hash": self.given["ready"] if ready is ... else ready}}, inputs
        env = self.w.env(SHIM_GITHUB=str(self.file))
        given = self.sources() if sources is ... else sources
        with contextlib.closing(registry.Store(self.db, VALIDATOR, create=False)) as s, unittest.mock.patch.object(registry, "load_one", load), \
                unittest.mock.patch.object(eligibility, "sources", lambda: given):
            ask = functools.partial(cli._evaluate, s.db, self.home, VALIDATOR, cli.load_roots(self.home, env), env)
            with leases.holding(s, "alpha", ask) as h:
                yield h

    def runs(self):
        with contextlib.closing(sqlite3.connect(self.db)) as c:
            return leases.history(c, self.a)

    def test_from_the_claim_to_the_release(self):
        run_id = ids.new_run_id()
        with self.at() as h:
            _, run = h.claim(run_id, 12)
            self.assertEqual((run["project_approval"], run["ticket_approval"], run["spec_hash"], run["repository"]), (self.given["ready"], self.given["ticket"], self.ticket_facts()["specification"]["hash"], "R_syntha"))
            self.assertEqual((run["ledger"], run["ledger_commit"], run["base_commit"]), (LEDGER_NODE, self.head(self.approvals), self.head()))
        after = self.commit("an entry about something else", self.approvals)
        self.say(**CLOSED)  # its own pull request was merged, and the process died before it knew
        with self.at() as h:
            h.reconcile()
            self.assertEqual(h.go_on(run_id), after)
            h.release(run_id, "finished")
        self.assertEqual([e["status"] for e in self.runs()[0]["events"]], ["claimed", "interrupted", "resumed", "finished"])

    def test_what_shows_a_criterion_is_what_was_signed(self):
        """C2.1, from the text of the Issue to the record of the claim: read, signed, compared, and written down."""
        (self.home / f"overrides-{self.a}.json").write_text(json.dumps({"schema_version": 1, "project_id": self.a, "restrict": {"add_verification": [{"id": n, "adapter": "command", "argv": ["true"], "cwd": ".", "timeout_s": 60} for n in ("types", "unit")]}}))
        profile = self.record()["config"]["profile"]
        self.w.run("config", "apply", "--project", "alpha", "--profile", f"{profile['name']}@{profile['version']}", check=True)
        self.do(h=self.hash())
        self.assertTrue(self.verified())
        self.commit("bootstrap again")
        self.w.git("update-ref", "refs/remotes/origin/main", "HEAD", cwd=self.repo)
        self.given["ready"] = self.publish(self.draft(2, self.given["ready"]))
        self.say(body=BODY.replace("AC1 none", "AC1 unit, types"), userContentEdits={"totalCount": 1})
        signed = self.ticket_draft(2, self.given["ticket"])
        with self.at() as h, self.assertRaisesRegex(registry.RegistryError, "ticket-approval: the Issue was edited since"):
            h.claim(ids.new_run_id(), 12)
        wrong = self.publish_ticket({**signed, "verification": [{"criterion": "AC1", "checks": ["unit"]}, signed["verification"][1]]})
        with self.at() as h, self.assertRaisesRegex(registry.RegistryError, "ticket-approval: the list of what shows each criterion is not the approved one"):
            h.claim(ids.new_run_id(), 12)
        signed = {**signed, "sequence": 3, "previous": wrong}
        self.publish_ticket(signed)
        run_id = ids.new_run_id()
        with self.at() as h:
            _, run = h.claim(run_id, 12)
            self.assertEqual((run["ticket_approval"], verification.shown_by(h.store, run_id)), (approvals.record_hash(signed), {"AC1": ["types", "unit"]}))
            h.go_on(run_id)
            h.release(run_id, "abandoned")

    def test_nothing_can_be_claimed_for_real(self):
        with self.at(sources=None) as h, self.assertRaisesRegex(registry.RegistryError, "no ledger, approvers or proof"):
            h.claim(ids.new_run_id(), 12)
        env = self.w.env(SHIM_GITHUB=str(self.file))
        with contextlib.closing(registry.Store(self.db, VALIDATOR, create=False)) as s:
            with leases.holding(s, "alpha", functools.partial(cli._evaluate, s.db, self.home, VALIDATOR, cli.load_roots(self.home, env), env)) as h, self.assertRaisesRegex(registry.RegistryError, "REGISTERED, not READY"):
                h.claim(ids.new_run_id(), 12)
        self.assertEqual(self.runs(), [])

    def test_a_run_does_not_ask_for_its_dependencies_again(self):
        """They decide whether work begins (#41 is about what changes later). A question that is not needed cannot fail either."""
        merged = {"id": "PR_3", "merged": True, "baseRefName": "main", "baseRepository": {"id": NODE}, "mergeCommit": {"oid": self.head()}}
        self.say(issue(3, **{**CLOSED, "closedByPullRequestsReferences": {"totalCount": 1, "nodes": [merged]}}), body=body(depends="- #3"), userContentEdits={"totalCount": 1})
        self.publish_ticket(self.ticket_draft(2, self.given["ticket"]))
        run_id = ids.new_run_id()
        with self.at() as h:
            h.claim(run_id, 12)
            self.say(issue(3))  # open again
            with unittest.mock.patch.object(intake, "dependencies", side_effect=OSError("no more processes")):
                h.go_on(run_id)
            h.release(run_id, "abandoned")
            with self.assertRaisesRegex(registry.RegistryError, "#3 is open"):
                h.claim(ids.new_run_id(), 12)

    def test_an_issue_reopened_while_the_run_was_interrupted(self):
        """#38: what ended the approval is the reopening, and a new one is for a new claim."""
        run_id = ids.new_run_id()
        with self.at() as h:
            h.claim(run_id, 12)
        self.say(**reopened())
        new = self.publish_ticket(self.ticket_draft(2, self.given["ticket"]))
        with self.at() as h:
            h.reconcile()
            with self.assertRaisesRegex(leases.Blocked, "of the ticket: another one is in force"):
                h.go_on(run_id)
            h.release(run_id, "abandoned")
            second = ids.new_run_id()
            self.assertEqual(h.claim(second, 12)[1]["ticket_approval"], new)
            h.release(second, "abandoned")

    def test_an_end_that_github_does_not_show_any_more(self):
        """An older state of the Issue, whole and consistent. The run saw the newer one."""
        run_id = ids.new_run_id()
        with self.at() as h:
            h.claim(run_id, 12)
            self.say(**reopened())
            with self.assertRaisesRegex(leases.Blocked, "closed and reopened since"):
                h.go_on(run_id)
            h.release(run_id, "abandoned")
            self.say(stateReason=None, reopenings={"totalCount": 0, "nodes": []}, lastChange={"nodes": []})
            with self.assertRaisesRegex(registry.RegistryError, "this host has recorded its end"):
                h.claim(ids.new_run_id(), 12)
        rc, out = self.check(self.sources(), self.given["ready"])
        self.assertEqual(rc, 1)
        self.assertStates(out, ticket_approval=("failed", "recorded its end"))
        rc, out = self.check(self.sources(ended=frozenset({self.given["ready"]})), self.given["ready"])  # the ones the host knows of from elsewhere, too
        self.assertStates(out, project_approval=("failed", "recorded its end"), ticket_approval=("failed", "recorded its end"))

    def test_neither_branch_goes_back(self):
        """An older state of the ledger or of the base branch, in which everything is as approved."""
        before = self.head(self.approvals), self.head()
        after = self.commit("an entry about something else", self.approvals), self.commit("the work of others")
        for what, repo, back in (("ledger", self.approvals, 0), ("base branch", self.repo, 1)):
            for claim in (False, True):
                with self.subTest(what, claim=claim):
                    self.w.git("reset", "-q", "--hard", after[back], cwd=repo)
                    self.say()
                    run_id = ids.new_run_id()
                    with self.at() as h:
                        h.claim(run_id, 12)
                        if claim:
                            h.release(run_id, "abandoned")
                    self.w.git("reset", "-q", "--hard", before[back], cwd=repo)
                    self.say()
                    with self.at() as h:
                        if claim:
                            with self.assertRaisesRegex(registry.RegistryError, f"the {what} no longer has a commit this host has seen"):
                                h.claim(ids.new_run_id(), 12)
                        else:
                            h.reconcile()
                            with self.assertRaisesRegex(leases.Blocked, f"the {what} no longer has a commit this host has seen"):
                                h.go_on(run_id)
                            h.release(run_id, "abandoned")
                    self.w.git("reset", "-q", "--hard", after[back], cwd=repo)
        self.say()
        self.assertEqual(self.check(self.sources(), self.given["ready"])[0], 0)
        given, never = self.sources(), ("9" * 40,)  # what the host knows of from elsewhere counts too
        for what, sources in (("ledger", given._replace(ledger=dataclasses.replace(given.ledger, seen=never))), ("base branch", given._replace(base=dataclasses.replace(given.base, seen=never)))):
            self.assertEqual(self.check(sources, self.given["ready"])[0], 2, what)

    def test_a_ledger_that_was_only_seen_by_a_claim_that_was_refused(self):
        """Two approvals and a revocation. The older state, with the first approval alone, is refused although only the second one was seen to end."""
        before = self.head(self.approvals)
        new = self.publish_ticket(self.ticket_draft(2, self.given["ticket"]))
        self.publish_ticket(self.ticket_revocation(3, new))
        with self.at() as h, self.assertRaisesRegex(registry.RegistryError, "revoked"):
            h.claim(ids.new_run_id(), 12)
        self.empty(before)
        with self.at() as h, self.assertRaisesRegex(registry.RegistryError, "the ledger no longer has a commit this host has seen"):
            h.claim(ids.new_run_id(), 12)
        self.assertEqual(self.runs(), [])

    def test_an_end_that_only_a_claim_saw(self):
        with self.at() as h:
            self.say(**reopened())
            with self.assertRaisesRegex(registry.RegistryError, "closed and reopened since"):
                h.claim(ids.new_run_id(), 12)
            self.say(stateReason=None, reopenings={"totalCount": 0, "nodes": []}, lastChange={"nodes": []})
            with self.assertRaisesRegex(registry.RegistryError, "this host has recorded its end"):
                h.claim(ids.new_run_id(), 12)
            self.assertEqual(leases.ended(h.store.db, self.a), {self.given["ticket"]})
            self.publish(self.revocation(2, self.given["ready"]))
        with self.at() as h, self.assertRaisesRegex(registry.RegistryError, "revoked"):
            h.claim(ids.new_run_id(), 12)
        with contextlib.closing(sqlite3.connect(self.db)) as c:
            self.assertEqual(leases.ended(c, self.a), {self.given["ticket"], self.given["ready"]})
        self.assertEqual(self.runs(), [])

    def test_how_far_a_branch_is_does_not_depend_on_the_approvals(self):
        """Nor does one branch on the other. Nothing is said of one that GitHub does not give, protect or have whole."""
        given, both = self.sources(), {"ledger": [LEDGER_NODE, self.head(self.approvals)], "base branch": [NODE, self.head()]}
        base = dataclasses.replace(given.base, repo=self.repo, head=self.head())

        def seen(ledger={}, own={}, node_id=NODE):
            return approvals.seen(dataclasses.replace(given.ledger, **ledger), dataclasses.replace(base, **own), node_id, self.w.env())
        self.assertEqual(seen(), both)
        for wrong in ({"protection": None}, {"protection": {"rules": ["deletion"], "bypass": []}}, {"seen": ("9" * 40,)}, {"head": None}, {"head": "9" * 40}, {"repo": self.w.tmp}):
            self.assertEqual((seen(ledger=wrong), seen(own=wrong)), ({"base branch": both["base branch"]}, {"ledger": both["ledger"]}), wrong)
        self.assertEqual(seen(ledger={"protection": BASE}), {"base branch": both["base branch"]})  # that is enough for the base branch only
        self.assertEqual(seen(node_id="R_other"), {"ledger": both["ledger"]})
        self.publish(self.revocation(2, self.given["ready"]))
        newer = self.commit("the work of others")
        self.say()
        with self.at() as h:
            with self.assertRaisesRegex(registry.RegistryError, "revoked"):
                h.claim(ids.new_run_id(), 12)
            self.assertEqual(leases.seen(h.store.db, self.a, LEDGER_NODE), ([self.head(self.approvals)], [newer]))

    def test_which_approval_has_ended(self):
        """Never the newer one that took its place, and none when it only cannot be used."""
        project, ticket = self.given["ready"], self.given["ticket"]
        tools = {"env": self.w.env(), "tmp": str(self.w.tmp)}

        def over(kind, facts=None, **changes):
            given, out = self.evidence(project, **changes), {}
            answer = approvals.project(*given, taking_work=True, ended=out, **tools) if kind == "project" else approvals.ticket(given[0], facts or self.ticket_facts(), given[3], given[5], ended=out, **tools)
            self.assertEqual(set(out.values()), {answer[1]} if answer[0] == "ended" else set())
            return answer[0], set(out)
        gone = {"accepted": {}, "removed": self.allowed}
        for kind, h in (("project", project), ("ticket", ticket)):
            self.assertEqual(over(kind), ("usable", set()))
            self.assertEqual(over(kind, host={"isolated": None}), ("unusable", set()))
            self.assertEqual(over(kind, host=gone), ("ended", {h}))
            self.assertEqual(over(kind, host={"ended": frozenset({h})}), ("ended", {h}))
        self.assertEqual(over("ticket", facts={**self.ticket_facts(), "depends_on": [3]}), ("ended", {ticket}))
        new = self.publish(self.draft(2, project)), self.publish_ticket(self.ticket_draft(2, ticket))
        self.assertEqual((over("project"), over("ticket")), (("ended", {project}), ("usable", set())))
        self.publish(self.revocation(3, new[0]))
        self.publish_ticket(self.ticket_revocation(3, new[1]))
        self.assertEqual((over("project"), over("ticket")), (("ended", {new[0]}), ("ended", {new[1]})))

    def test_another_configuration_during_a_run(self):
        run_id = ids.new_run_id()
        with self.at() as h:
            h.claim(run_id, 12)
        self.overrides(self.a, limits={"max_attempts": 1})
        with self.at() as h:
            h.reconcile()
            with self.assertRaisesRegex(leases.Blocked, "of the project: the onboarding is not verified now"):
                h.go_on(run_id)

    def test_files_that_change_right_before_the_claim(self):
        real = leases.Holder._still

        def late(h, *a):
            self.overrides(self.a, limits={"max_attempts": 1})
            return real(h, *a)
        with self.at() as h, unittest.mock.patch.object(leases.Holder, "_still", late), self.assertRaisesRegex(registry.RegistryError, "overrides"):
            h.claim(ids.new_run_id(), 12)
        self.assertEqual(self.runs(), [])


del TicketCase

if __name__ == "__main__":
    unittest.main()
