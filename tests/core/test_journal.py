"""B5: what happened, in the order in which the core wrote it down (spec v1 §8; #54; docs/journal.md).

The projects, the runs and the provider are the synthetic ones of the other modules, and the operations are the real ones.
"""
import contextlib
import json
import os
import re
import sqlite3
import unittest
import unittest.mock
import zlib

from greenlight_core import attempts, checkpoints, ids, journal, leases, policy, providers, registry, strictjson, worktrees
from support import ROOT
from test_checkpoints import WORK, Runs
from test_integrity import VALIDATOR
from test_leases import ALIASES, START, Host, project, stamp

HASH = "sha256:" + "a" * 64
SPEC = (ROOT / "docs/spec/v1.md").read_text(encoding="utf-8")
RUN = {"run_id": "run_" + "0" * 26, "issue": 12, "spec_hash": HASH}


class Events(Host):
    def told(self, alias="web", after=0, **which):
        """[(type, phase, payload)] of a project."""
        with self.store() as s:
            found = journal.read(s.db, VALIDATOR, after=after, project_id=self.ids[alias], limit=1000, **which)
        self.assertEqual([e for e in found if e["event"] is None], [])
        return [(e["event"]["type"], e["event"]["phase"], e["event"]["payload"]) for e in found]

    def last(self):
        return self.sql("SELECT coalesce(max(event_id), 0) FROM events")[0][0]

    def add(self, s, kind="registry.updated", payload=None, fact="revision-9", alias="web", **more):
        with s.tx():
            return journal.append(s, kind, {"revision": 9, "lifecycle": "REGISTERED", "onboarding": "none", "configuration": None} if payload is None else payload, self.ids[alias], fact, **more)

    @staticmethod
    def fact(word):
        """A fact has the form that the core gives it. The same word is the same one."""
        return f"found-{zlib.crc32(word.encode())}"


class Append(Events):
    def test_ids_only_grow_and_the_same_event_twice_is_the_first(self):
        """AC2."""
        with self.store() as s:
            last = self.last()
            one, two = self.add(s), self.add(s, fact="revision-10")
            self.assertEqual([one["event_id"], two["event_id"]], [last + 1, last + 2])
            self.clock += 60
            with self.nothing():
                self.assertEqual(self.add(s), one)  # with the time of the first
            self.assertEqual(self.add(s, fact="revision-11")["event_id"], last + 3)
            self.assertEqual(one, {"schema_version": 1, "event_id": last + 1, "idempotency_key": f"{self.ids['web']}:-:registry.updated:revision-9", "type": "registry.updated", "occurred_at": stamp(START), "recorded_at": stamp(START),
                                   "project_id": self.ids["web"], "repo": "github.com/synthetic/web", "run_id": None, "ticket": None, "phase": None, "source": {"source": "core", "actor": "greenlight-core"}, "severity": "info",
                                   "payload_schema": "registry.revision/1", "payload": {"revision": 9, "lifecycle": "REGISTERED", "onboarding": "none", "configuration": None}, "sanitized": True})
            self.assertEqual(VALIDATOR.errors("event", one), [])

    def test_what_is_told_of_a_review(self):
        """C3: the same two types, each with a contract of its own for that. Neither passes for the other, and nothing that a reviewer wrote can be in one."""
        usage = {"provider": "codex", "duration_ms": 5, "model": None, "quality": "unknown", "input_tokens": None, "output_tokens": None, "source": None, "cost_quality": "unknown", "cost_usd": None, "cost_source": None}
        decided = {"gate": "review", "mode": "shadow", "number": 1, "status": "fail", "manifest": "sha256:" + "0" * 64, "critical": 1, "high": 0, "medium": 0, "low": 2}
        with self.at("web") as h:
            s, of_run = h.store, {"run": h.claim(ids.new_run_id(), 12)[1], "phase": "REVIEWING"}
            for kind, payload, contract in (("gate.decision", decided, "gate.decision.review/1"), ("usage.observed", {"review": 1, "status": "fail", **usage}, "usage.observed.review/1"), ("usage.observed", {"attempt": 1, "outcome": "done", **usage}, "usage.observed/1"),
                                            ("gate.decision", {**{k: decided[k] for k in ("mode", "number", "status", "manifest")}, "gate": "verification", "passed": 0, "failed": 1, "unknown": 0, "skipped": 0}, "gate.decision/1")):
                e = self.add(s, kind, payload, fact=self.fact(contract), **of_run)
                self.assertEqual((e["payload_schema"], VALIDATOR.errors("event", e)), (contract, []))
                self.assertEqual(journal.read(s.db, VALIDATOR, after=e["event_id"] - 1)[0]["event"], e)
            for what, kind, payload in (("a finding", "gate.decision", {**decided, "title": "x"}), ("another gate", "gate.decision", {**decided, "gate": "verification"}), ("one that decides", "gate.decision", {**decided, "mode": "enforced"}), ("skipped", "gate.decision", {**decided, "status": "skip"}),
                                        ("no count", "gate.decision", {**decided, "high": "1"}), ("both of them", "usage.observed", {"review": 1, "attempt": 1, "status": "fail", "outcome": "done", **usage}), ("an outcome", "usage.observed", {"review": 1, "status": "done", **usage}), ("a model that nobody knows", "usage.observed", {"review": 1, "status": "fail", **usage, "model": "canary"})):
                with self.subTest(what), self.nothing(), self.assertRaises(ValueError):
                    self.add(s, kind, payload, fact=self.fact(what), **of_run)

    def test_the_same_key_for_something_else(self):
        """It would be lost without a word."""
        with self.store() as s:
            self.add(s)
            with self.nothing(), self.assertRaisesRegex(registry.Conflict, "another event"):
                self.add(s, payload={"revision": 9, "lifecycle": "BLOCKED", "onboarding": "none", "configuration": None})

    def test_told_again_after_the_run_went_on(self):
        """AC2: it is the same fact, whatever phase the run is in by now."""
        run_id = ids.new_run_id()
        with self.at("web") as h:
            run = h.claim(run_id, 12)[1]
            with h.store.tx():
                first = self.add_(h.store, run)
                journal.moved(h.store, run, "IMPLEMENTING", "its worktree is ready")
            with self.nothing(), h.store.tx():
                self.assertEqual(self.add_(h.store, run), first)
        self.assertEqual(first["phase"], "CLAIMED")

    def test_a_transition_told_again(self):
        """AC2: with the phase that it began in then, whatever the run did since."""
        run_id = ids.new_run_id()
        with self.at("web") as h:
            run = h.claim(run_id, 12)[1]
            for reason in ("its worktree is ready", "attempt 1 began"):
                with h.store.tx():
                    journal.moved(h.store, run, "IMPLEMENTING", reason, "attempt-1" if "attempt" in reason else "found-5")
            with self.nothing(), h.store.tx():
                journal.moved(h.store, run, "IMPLEMENTING", "its worktree is ready", "found-5")
            with self.nothing(), self.assertRaises(registry.Conflict), h.store.tx():
                journal.moved(h.store, run, "BLOCKED", "an approval of the claim could not be used", "found-5")
            h.release(run_id, "abandoned")
            with self.nothing(), h.store.tx():  # also after its end: nothing is added
                journal.moved(h.store, run, "IMPLEMENTING", "its worktree is ready", "found-5")

    def test_what_a_session_used_is_one_thing(self):
        """AC9: a number is known with its source, or not known and not there. Nothing between."""
        good = {"attempt": 1, "outcome": "done", "duration_ms": 5, **providers.usage("claude", "claude-opus-5-6", (1, 2), 0.5)}
        unknown = {**good, **providers.usage("claude")}
        with self.store() as s:
            for what, payload in {"one number is missing": {**good, "input_tokens": None}, "no source": {**good, "source": None}, "unknown, and 0": {**unknown, "input_tokens": 0, "output_tokens": 0}, "unknown, with a source": {**unknown, "source": good["source"]}, "a cost that is unknown": {**good, "cost_quality": "unknown"},
                                  "an unknown cost of 0": {**unknown, "cost_usd": 0}, "a cost without its quality": {**unknown, "cost_quality": "estimated"}, "the source of another provider": {**good, "provider": "codex"}, "estimated tokens": {**good, "quality": "estimated"},
                                  "a cost that Codex does not say": {**good, **providers.usage("codex", None, (1, 2), 0.5)}, "a model that Codex does not say": {**good, **providers.usage("codex", "claude-opus-5-6", (1, 2))}}.items():
                with self.subTest(what), self.nothing(), self.assertRaises(ValueError):
                    self.add(s, "usage.observed", payload, fact="attempt-1")

    def add_(self, s, run):
        return journal.append(s, "lease.acquired", {"expires_at": stamp(START), "resumed": True}, self.ids["web"], "7", run=run)

    def test_only_with_what_it_tells_of(self):
        """AC1: not on its own, and gone if that did not happen."""
        with self.store() as s, self.nothing():
            with self.assertRaisesRegex(RuntimeError, "in the transaction"):
                journal.append(s, "run.finished", {"outcome": "finished"}, self.ids["web"], "x")
            with self.assertRaises(KeyboardInterrupt), s.tx():
                journal.append(s, "registry.updated", {"revision": 9, "lifecycle": "REGISTERED", "onboarding": "none", "configuration": None}, self.ids["web"], "1")
                raise KeyboardInterrupt

    def test_only_what_is_known(self):
        """AC3: whatever somebody passes on by mistake, there is no place in an event where a text could go."""
        good = {"revision": 9, "lifecycle": "REGISTERED", "onboarding": "none", "configuration": None}
        usage = {"attempt": 1, "provider": "codex", "outcome": "done", "duration_ms": 5, "model": None, "quality": "unknown", "input_tokens": None, "output_tokens": None, "source": None, "cost_quality": "unknown", "cost_usd": None, "cost_source": None}
        with self.store() as s:
            self.add(s, "usage.observed", usage, fact=self.fact("fine"))
            for what, kind, payload in (
                    ("a type that nobody writes yet", "effect.intent", {}), ("a type that is none", "x", {}), ("a key more", "registry.updated", {**good, "reason": "x"}), ("a key less", "registry.updated", {"revision": 9}),
                    ("a secret", "registry.updated", {**good, "token": "sk-ant-x"}), ("a key with a control character", "registry.updated", {**good, "to\nken": 1}), ("a path", "registry.updated", {**good, "lifecycle": "/home/somebody"}), ("a line more", "registry.updated", {**good, "lifecycle": "REGISTERED\n"}),
                    ("a truth for a number", "registry.updated", {**good, "revision": True}), ("less than nothing", "registry.updated", {**good, "revision": -1}), ("a part of a number", "registry.updated", {**good, "revision": 1.5}), ("a list", "registry.updated", {**good, "onboarding": ["none"]}),
                    ("another model", "usage.observed", {**usage, "model": "canary-1"}), ("another source", "usage.observed", {**usage, "source": "somebody"}), ("a cost that is no number", "usage.observed", {**usage, "cost_usd": "1"}), ("less than no cost", "usage.observed", {**usage, "cost_usd": -1}),
                    ("a reason of somebody", "phase.transition", {"from": "READY", "to": "CLAIMED", "reason": "because of canary"}), ("a phase that is none", "phase.transition", {"from": "READY", "to": "X", "reason": "claimed"})):
                with self.subTest(what), self.nothing(), self.assertRaises(ValueError) as e:
                    self.add(s, kind, payload, fact=self.fact("wrong"))
                for word in ("canary", "somebody", "sk-ant"):
                    self.assertNotIn(word, str(e.exception))
            for fact in ("with a space", "a\nb", "", "/home/canary", "canary", "attempt-canary", "sha256:canary", "7\n", "canary-7"):
                with self.subTest(fact=fact), self.nothing(), self.assertRaises(ValueError):
                    self.add(s, fact=fact)

    def test_what_the_contracts_say(self):
        """The words of the core are those of the contracts, and each type that is written has a payload of its own."""
        types = VALIDATOR.schemas["event"]["properties"]["type"]["enum"]
        self.assertEqual(set(types) - set(journal.PAYLOADS), {"lease.renewed", "effect.intent", "effect.confirmed", "effect.failed", "resource.observed", "runner.heartbeat"})  # docs/journal.md says why
        self.assertLessEqual(set(journal.PAYLOADS), set(types))
        common = VALIDATOR.schemas["common"]["$defs"]
        for words, theirs in ((journal.PHASES, common["ticket_state"]["enum"]), (journal.LIFECYCLES, common["project_lifecycle"]["enum"]), (journal.ONBOARDING, VALIDATOR.schemas["project"]["properties"]["onboarding"]["properties"]["state"]["enum"])):
            self.assertEqual(sorted(words), sorted(theirs))
        self.assertEqual({p for p in providers.ADAPTERS}, set(journal.PROVIDERS))
        with self.store() as s:  # what an adapter can say of its usage, the Journal can too
            for n, u in enumerate((providers.usage("claude", "claude-opus-5-6", (1, 2), 0.5), providers.usage("codex", None, (1, 2)), providers.usage("claude"), providers.usage("claude", None, None, 0))):
                self.add(s, "usage.observed", {"attempt": 1, "outcome": "done", "duration_ms": None, **u}, fact=self.fact(f"u{n}"))

    def test_of_its_own_project(self):
        """AC4: by the core, and by the database if the core were wrong."""
        run_id = self.claimed("api")
        with self.store() as s:
            for whose, run in (("web", {**RUN, "run_id": run_id}), ("web", RUN)):
                with self.nothing(), self.assertRaisesRegex(sqlite3.IntegrityError, "of its own project"):
                    self.add(s, "run.finished", {"outcome": "finished"}, alias=whose, run=run, fact=self.fact("x"))
            self.ids["none"] = ids.new_project_id()
            with self.nothing(), self.assertRaisesRegex(registry.InconsistentRecord, "no project"):
                self.add(s, alias="none")
        row = self.sql("SELECT * FROM events WHERE run_id = ? LIMIT 1", run_id)[0]
        for what, new in (("another project", (999, "k", row[2], self.ids["web"], *row[4:])), ("a project that is not there", (999, "k", row[2], ids.new_project_id(), None, *row[5:])), ("a run and no project", (999, "k", row[2], None, *row[4:]))):
            with self.subTest(what), self.nothing(), self.assertRaisesRegex(sqlite3.IntegrityError, "of its own project"):
                self.sql("INSERT INTO events VALUES (?, ?, ?, ?, ?, ?, ?)", *new)

    def test_append_only(self):
        """AC2: also an id between two others."""
        with self.store() as s:
            self.add(s)
        for change in ("UPDATE events SET recorded_at = 'x'", "DELETE FROM events", "INSERT OR REPLACE INTO events SELECT * FROM events", "INSERT INTO events SELECT 0, 'k', type, project_id, run_id, record_json, recorded_at FROM events LIMIT 1",
                       "INSERT INTO events SELECT max(event_id), 'k', type, project_id, run_id, record_json, recorded_at FROM events"):
            with self.subTest(change), self.nothing(), self.assertRaisesRegex(sqlite3.IntegrityError, "append-only"):
                self.sql(change)

    def test_many_at_once(self):
        """AC2: real processes that write in the Journal at the same time. No id is lost, given twice or out of order."""
        first, pids = self.last(), []
        gate, opens = os.pipe()
        for n in range(6):
            pid = os.fork()
            if pid == 0:
                code = 1
                try:
                    os.close(opens)
                    os.read(gate, 1)
                    with self.store() as s:
                        for k in range(10):
                            self.add(s, fact=self.fact(f"p{n}-{k}"), alias=ALIASES[n % 3])
                            self.add(s, fact=self.fact(f"all-{k}"), alias="web")  # the same one, of everybody
                    code = 0
                finally:
                    os._exit(code)
            pids.append(pid)
        os.close(gate)
        os.close(opens)
        self.assertEqual([os.waitpid(p, 0)[1] for p in pids], [0] * 6)
        rows = self.sql("SELECT event_id, idempotency_key FROM events WHERE event_id > ? ORDER BY event_id", first)
        self.assertEqual(([i for i, _ in rows], len({k for _, k in rows})), (list(range(first + 1, first + 71)), 70))


class Story(Runs, Events):
    def phases(self, alias="web", after=0):
        return [(p["from"], p["to"], p["reason"]) for k, _, p in self.told(alias, after) if k == "phase.transition"]


class Told(Story):
    """AC1: what each operation of the core writes, and that it is one with it."""

    def kinds(self, after=0, alias="web"):
        return [k for k, _, _ in self.told(alias, after)]

    def test_a_project(self):
        """One event for each revision of a record, and none without one."""
        with self.store() as s:
            rec = s.get("web")
            before = {"revision": 1, "lifecycle": "REGISTERED", "onboarding": "none", "configuration": None}
            now = {**before, "revision": 2, "configuration": rec["config"]["effective_config_hash"]}
            self.assertEqual(self.told(), [("registry.registered", None, before), ("registry.updated", None, now)])
            with self.only("web"):
                s.record_doctor(rec, [])
                s.record_doctor(s.get("web"), ["the reason names /home/canary"])
                with s.tx():
                    s._onboarding(s.get("web"), "planned", HASH, "x")
                    s._onboarding(s.get("web"), "applied", HASH, "x")
                    s._onboarding(s.get("web"), "verified", HASH, "x")
                    s._onboarding(s.get("web"), "applied", HASH, "x")  # what was verified is not any more
                    s._onboarding(s.get("web"), "none", None, "x")
            self.assertEqual([(k, p["revision"], p["lifecycle"], p["onboarding"]) for k, _, p in self.told()[2:]],
                             [("registry.updated", 3, "REGISTERED", "none"), ("registry.lifecycle", 4, "BLOCKED", "none"), ("onboarding.planned", 5, "BLOCKED", "planned"), ("onboarding.applied", 6, "BLOCKED", "applied"),
                              ("onboarding.verified", 7, "BLOCKED", "verified"), ("registry.updated", 8, "BLOCKED", "applied"), ("registry.updated", 9, "BLOCKED", "none")])
            self.assertEqual(len(self.told()), s.get("web")["revision"])
            self.assertNotIn("canary", repr(self.sql("SELECT * FROM events")))
            with self.nothing():
                s.apply_config("web", self.shipped(), None)

    def test_a_run_that_ends_well(self):
        first = self.last()
        with self.only("web"), self.working() as (h, run_id, _):
            self.assertEqual(self.phases(after=first), [("READY", "CLAIMED", "it was claimed"), ("CLAIMED", "IMPLEMENTING", "its worktree is ready")])  # already now, and not only when an attempt begins
            end = self.implement(h, run_id)["end"]
            h.beat(run_id)
            h.release(run_id, "finished")
            with self.nothing():
                h.release(run_id, "finished")
                h.claim(run_id, 12)
        kept = self.sql("SELECT checkpoint_id FROM checkpoints")[0][0]
        used = {k: end["usage"][k] for k in end["usage"]}
        self.assertEqual(self.told(after=first), [
            ("run.started", "CLAIMED", {"base_commit": self.bases["web"]}), ("lease.acquired", "CLAIMED", {"expires_at": stamp(START + leases.SECONDS), "resumed": False}),
            ("phase.transition", "CLAIMED", {"from": "READY", "to": "CLAIMED", "reason": "it was claimed"}),
            ("phase.transition", "IMPLEMENTING", {"from": "CLAIMED", "to": "IMPLEMENTING", "reason": "its worktree is ready"}),
            ("phase.transition", "IMPLEMENTING", {"from": "IMPLEMENTING", "to": "IMPLEMENTING", "reason": "attempt 1 began"}),
            ("usage.observed", "IMPLEMENTING", {"attempt": 1, "outcome": "done", "duration_ms": end["duration_ms"], **used}),
            ("phase.transition", "IMPLEMENTED", {"from": "IMPLEMENTING", "to": "IMPLEMENTED", "reason": "attempt 1 implemented it"}),
            ("checkpoint.written", "IMPLEMENTED", {"checkpoint_id": kept, "classification": "IMPLEMENTED"}),
            ("lease.released", "IMPLEMENTED", {}), ("run.finished", "IMPLEMENTED", {"outcome": "finished"})])
        for text, in self.sql("SELECT record_json FROM events WHERE run_id = ?", run_id):
            event = json.loads(text)
            self.assertEqual((VALIDATOR.errors("event", event), event["ticket"]["issue"], event["repo"]), ([], 12, "github.com/synthetic/web"))

    def test_an_interruption(self):
        run_id = self.crashed(None)
        first = self.last()
        self.assertEqual(self.told(after=first - 1), [("lease.expired", "IMPLEMENTING", {"why": "its holder is gone", "last_sign": stamp(START)})])
        with self.at("web") as h:
            self.next(h, run_id)
            self.assertEqual(self.kinds(first), ["checkpoint.written", "lease.acquired"])
            self.assertEqual(self.told(after=first)[1][2], {"expires_at": stamp(START + leases.SECONDS), "resumed": True})
            with self.nothing():
                self.next(h, run_id)
            self.clock += leases.SECONDS
            h.reconcile()
            self.assertEqual(self.told(after=first)[-1][2], {"why": "it was late", "last_sign": stamp(START)})

    def test_a_block(self):
        """The reason can name anything, so the event has words of its own. That the approval has ended for good is one more."""
        its = self.approval("ticket", "web", 12)
        with self.working() as (h, run_id, _):
            first = self.last()
            self.wrong, self.over = {"web": {"ticket": ("failed", None)}}, {its: "revoked by canary"}
            self.assertEqual(self.next(h, run_id)["next"], "person")
            self.assertEqual([(k, w, p) for k, w, p in self.told(after=first) if k != "checkpoint.written"], [
                ("github.observed", None, {"found": "an approval has ended", "approval": its}), ("phase.transition", "BLOCKED", {"from": "IMPLEMENTING", "to": "BLOCKED", "reason": "an approval of the claim could not be used"})])
            with self.nothing():
                self.next(h, run_id)
            h.release(run_id, "abandoned")
        self.assertEqual(self.told(after=first)[-1], ("run.finished", "BLOCKED", {"outcome": "abandoned"}))
        self.assertNotRegex(repr(self.sql("SELECT * FROM events")), "canary|synthetic failed")

    def test_an_attempt_that_fails(self):
        with self.working() as (h, run_id, _):
            first = self.last()
            self.implement(h, run_id, "exit 3")
            self.next(h, run_id)
            self.implement(h, run_id, number=2)
        self.assertEqual(self.phases(after=first), [("IMPLEMENTING", "IMPLEMENTING", "attempt 1 began"), ("IMPLEMENTING", "IMPLEMENTING", "attempt 2 began"), ("IMPLEMENTING", "IMPLEMENTED", "attempt 2 implemented it")])
        self.assertEqual([(p["attempt"], p["outcome"], p["quality"], p["input_tokens"]) for k, _, p in self.told(after=first) if k == "usage.observed"], [(1, "failed", "unknown", None), (2, "done", "observed", 2220)])  # and not 0

    def test_the_phase_that_is_found_when_a_run_goes_on(self):
        """As docs/checkpoints.md says it: work that somebody changed is implemented again, if there is an attempt left."""
        with self.working() as (h, run_id, where):
            for n in (1, 2):
                self.implement(h, run_id, "exit 3", number=n)
            self.implement(h, run_id, WORK, number=3)
            first, work = self.last(), (where / "code/a.txt").read_text()
            for text in ("by hand\n", work, "by hand\n"):
                (where / "code/a.txt").write_text(text)
                self.next(h, run_id)
                with self.nothing():
                    self.next(h, run_id)
        fails = [("IMPLEMENTED", "IMPLEMENTING", "its work was changed after it was written down"), ("IMPLEMENTING", "FAILED", "no attempt is left")]
        self.assertEqual(self.phases(after=first), [*fails, ("FAILED", "IMPLEMENTED", "its work is as it was written down"), *fails])
        self.reconcile()
        run_id = self.crashed(alias="api")
        first = self.last()
        (self.place(run_id, "api") / "code/a.txt").write_text("by hand\n")
        with self.at("api") as h:
            self.next(h, run_id)
        self.assertEqual(self.phases("api", first), [("IMPLEMENTED", "IMPLEMENTING", "its work was changed after it was written down")])

    def test_both_or_neither(self):
        """AC1: an operation whose event cannot be written did not happen."""
        def operations():
            with self.store() as s:
                rec = s.get("web")
                yield "a revision", lambda: s.record_doctor(rec, []), sqlite3.IntegrityError
            with self.at("web") as h:
                run_id = ids.new_run_id()
                yield "a claim", lambda: h.claim(run_id, 12), sqlite3.IntegrityError
                h.claim(run_id, 12)
                yield "a worktree", lambda: worktrees.create(h, run_id, self.env), sqlite3.IntegrityError
                worktrees.create(h, run_id, self.env)
                yield "an attempt", lambda: self.implement(h, run_id), sqlite3.IntegrityError
                self.implement(h, run_id)
                yield "a release", lambda: h.release(run_id, "finished"), sqlite3.IntegrityError
                self.clock += leases.SECONDS
                yield "what is late", h.reconcile, sqlite3.IntegrityError
                h.reconcile()
                yield "going on", lambda: h.go_on(run_id), sqlite3.IntegrityError
                self.wrong = {"web": {"ticket": ("failed", None)}}
                yield "a block", lambda: h.go_on(run_id), sqlite3.IntegrityError
        kept = ("events", "claims", "claim_events", "leases", "attempts", "attempt_ends", "checkpoints", "projects", "project_revisions")
        for what, do, error in operations():
            with self.subTest(what):
                self.sql("CREATE TRIGGER full BEFORE INSERT ON events BEGIN SELECT RAISE(ABORT, 'no room'); END")
                before = [self.sql(f"SELECT * FROM {t}") for t in kept]
                with self.assertRaisesRegex(error, "no room"):
                    do()
                self.assertEqual([self.sql(f"SELECT * FROM {t}") for t in kept], before)
                self.sql("DROP TRIGGER full")

    def test_a_damaged_event_keeps_nobody_out(self):
        """The last phase is read to say where the next one began. If it cannot be read, the one before it is the last that is known, and the lease is let go of all the same."""
        for what, change in {"no JSON": "record_json = '{'", "another phase": "record_json = replace(record_json, 'IMPLEMENTING', 'CANARY')", "another type": "record_json = replace(record_json, '\"type\"', '\"kind\"')",
                             "its text is no text": "record_json = CAST(X'FF' AS TEXT)", "its time is no text": "recorded_at = CAST(X'FF' AS TEXT)", "a truth that is a number": "record_json = replace(record_json, '\"sanitized\": true', '\"sanitized\": 1')",
                             "it went somewhere else": "record_json = replace(record_json, '\"to\": \"IMPLEMENTING\"', '\"to\": \"FAILED\"')"}.items():
            with self.subTest(what):
                run_id = self.crashed_("api")
                self.sql("DROP TRIGGER events_no_update")
                self.sql(f"UPDATE events SET {change} WHERE run_id = ? AND type = 'phase.transition' AND event_id = (SELECT max(event_id) FROM events WHERE type = 'phase.transition')", run_id)
                self.assertEqual(self.reconcile()["api"], "interrupted")
                (kind, text), = self.sql("SELECT type, record_json FROM events ORDER BY event_id DESC LIMIT 1")
                self.assertEqual((kind, json.loads(text)["phase"]), ("lease.expired", "CLAIMED"))
                with self.at("api") as h:
                    h.release(run_id, "abandoned")

    def test_the_last_phase_is_of_its_own_run(self):
        """An event of one run that was put under another one is not read there, and says nothing of its phase either."""
        other = self.claimed("web")
        self.reconcile()
        run_id = self.crashed_("api")  # its events come after those of the other one
        self.sql("DROP TRIGGER events_no_update")
        self.sql("UPDATE events SET run_id = ? WHERE run_id = ? AND type = 'phase.transition' AND record_json LIKE '%its worktree is ready%'", other, run_id)
        with contextlib.closing(sqlite3.connect(self.db)) as c:
            self.assertEqual((journal.phase_of(c, other), journal.phase_of(c, run_id)), ("CLAIMED", "CLAIMED"))

    def crashed_(self, alias):
        with self.working(alias) as (_, run_id, _):
            return run_id

    def test_a_damaged_project_keeps_nobody_out(self):
        """What it is called is read from its history, which nobody changes: its lease has to be let go of whatever became of its record."""
        run_id = self.claimed("api")
        self.sql("UPDATE projects SET record_json = '{', canonical_remote = 'github.com/synthetic/canary' WHERE alias = 'api'")
        self.assertEqual(self.reconcile()["api"], "interrupted")
        self.assertEqual([(k, r) for k, r in self.sql("SELECT type, run_id FROM events ORDER BY event_id DESC LIMIT 1")], [("lease.expired", run_id)])
        self.assertNotIn("canary", repr(self.sql("SELECT * FROM events")))

    def test_a_name_that_one_place_says_differently(self):
        """A project with one revision only: its row, its record and its history. Any one of them can be damaged, and what was written stays whole."""
        with self.store() as s:
            s.register(project("fresh"))
            its, = [r["project_id"] for r in s.list() if r["alias"] == "fresh"]
        for what, change in {"the column": "UPDATE projects SET canonical_remote = 'github.com/synthetic/canary' WHERE alias = 'fresh'", "the record": "UPDATE projects SET record_json = replace(record_json, 'synthetic/fresh', 'synthetic/canary') WHERE alias = 'fresh'",
                             "the history": "UPDATE project_revisions SET record_json = replace(record_json, 'synthetic/fresh', 'synthetic/canary') WHERE project_id = (SELECT project_id FROM projects WHERE alias = 'fresh')"}.items():
            with self.subTest(what), contextlib.closing(sqlite3.connect(self.db, isolation_level=None)) as c:
                c.execute("BEGIN")
                c.execute("DROP TRIGGER project_revisions_no_update")
                c.execute(change)
                self.assertEqual([e["event"] and e["event"]["repo"] for e in journal.read(c, VALIDATOR, project_id=its)], ["github.com/synthetic/fresh"])
                c.execute("ROLLBACK")

    def test_a_damaged_history_keeps_nobody_out(self):
        """Nor if it is the history that is damaged, and the record is not."""
        for what, change in {"the first revision": "record_json = '{' WHERE revision = 1", "a path in all": "record_json = replace(record_json, 'github.com/synthetic/api', '/home/canary') WHERE 1", "another name in the last": "record_json = replace(record_json, 'github.com/synthetic/api', 'github.com/synthetic/canary') WHERE revision = 2",
                             "a name that no contract allows": "record_json = replace(record_json, 'github.com/synthetic/api', 'github.com/synthetic/api.git') WHERE 1", "another name": "record_json = replace(record_json, 'github.com/synthetic/api', 'github.com/synthetic/canary') WHERE revision = 1", "all of them": "record_json = '{' WHERE 1", "the first is no text": "record_json = CAST(X'FF' AS TEXT) WHERE revision = 1"}.items():
            with self.subTest(what):
                run_id = self.claimed("api")
                self.sql("DROP TRIGGER project_revisions_no_update")
                whole = self.sql("SELECT rowid, record_json FROM project_revisions")
                self.sql(f"UPDATE project_revisions SET {change} AND project_id = ?", self.ids["api"])
                self.assertEqual(self.reconcile()["api"], "interrupted")
                (kind, text), = self.sql("SELECT type, record_json FROM events ORDER BY event_id DESC LIMIT 1")
                self.assertEqual((kind, json.loads(text)["repo"]), ("lease.expired", "github.com/synthetic/api"))
                self.sql("DROP TRIGGER project_revisions_no_update")
                for n, record in whole:
                    self.sql("UPDATE project_revisions SET record_json = ? WHERE rowid = ?", record, n)
                with self.at("api") as h:
                    h.release(run_id, "abandoned")


class Phases(Story):
    """Decision 7 of #55 (ADR-0010, spec §7): history is only added to, the phase of an open run follows its evidence, and an end is an end."""

    CHANGED, RESTORED, LEFT = "its work was changed after it was written down", "its work is as it was written down", "no attempt is left"

    def test_the_spec_and_the_core_have_the_same_transitions(self):
        text = SPEC[SPEC.index("### History, phase and end"):]
        rows = re.findall(r"^\| `([A-Z]+)` \| `([A-Z]+)` \| ([^|]*) \|", text[:text.index("\n### ", 10)], re.M)
        self.assertEqual(sorted((a, b) for a, b, _ in rows), sorted(journal.TRANSITIONS))
        order = {p: n for n, p in enumerate(p for p in journal.PHASES if p not in ("BLOCKED", "FAILED"))}
        back = {(a, b) for a, b in journal.TRANSITIONS if a in order and b in order and order[b] < order[a]}
        self.assertEqual(back, {("IMPLEMENTED", "IMPLEMENTING"), ("VERIFYING", "IMPLEMENTED"), ("VERIFYING", "IMPLEMENTING"), ("REVIEWING", "VERIFYING"), ("REVIEWING", "IMPLEMENTED"), ("REVIEWING", "IMPLEMENTING")})  # the only steps back that are built
        self.assertEqual({(a, b) for a, b, when in rows if "**back**" in when}, back)
        self.assertEqual({b for a, b in journal.TRANSITIONS if a == "FAILED"}, {"IMPLEMENTED", "BLOCKED"})
        for end in ("BLOCKED", "MERGED", "RETRO", "DONE"):
            self.assertEqual([b for a, b in journal.TRANSITIONS if a == end], [], end)

    def test_every_other_transition_is_refused(self):
        """Whatever asks for it, and with whatever reason. Also when it is read: the core did not write that."""
        blocked, run_id = "an approval of the claim could not be used", ids.new_run_id()
        allowed = {("READY", "CLAIMED", "it was claimed"), ("CLAIMED", "IMPLEMENTING", "its worktree is ready"), ("IMPLEMENTING", "IMPLEMENTING", "attempt 1 began"), ("IMPLEMENTING", "IMPLEMENTED", "attempt 1 implemented it"),
                   ("IMPLEMENTING", "IMPLEMENTED", self.RESTORED), ("IMPLEMENTED", "IMPLEMENTING", self.CHANGED), ("IMPLEMENTING", "FAILED", self.LEFT), ("FAILED", "IMPLEMENTED", self.RESTORED),
                   ("CLAIMED", "BLOCKED", blocked), ("IMPLEMENTING", "BLOCKED", blocked), ("IMPLEMENTED", "BLOCKED", blocked), ("FAILED", "BLOCKED", blocked),
                   ("IMPLEMENTED", "VERIFYING", "verification 1 began"), ("IMPLEMENTED", "VERIFYING", "there is a verification of exactly this"), ("VERIFYING", "VERIFYING", "verification 1 began"), ("VERIFYING", "IMPLEMENTED", "its verification does not count any more"),
                   ("VERIFYING", "IMPLEMENTING", self.CHANGED), ("VERIFYING", "BLOCKED", blocked), ("VERIFYING", "REVIEWING", "review 1 began"), ("VERIFYING", "REVIEWING", "there is a review of exactly this"), ("REVIEWING", "REVIEWING", "review 1 began"),
                   ("REVIEWING", "VERIFYING", "its review does not count any more"), ("REVIEWING", "IMPLEMENTED", "its verification does not count any more"), ("REVIEWING", "IMPLEMENTING", self.CHANGED), ("REVIEWING", "BLOCKED", blocked)}
        self.assertEqual({(a, b) for a, b, _ in allowed}, set(journal.TRANSITIONS))
        with self.at("web") as h:
            run = h.claim(run_id, 12)[1]
            with self.nothing():
                for a in journal.PHASES:
                    with unittest.mock.patch.object(journal, "phase_of", lambda *_: a):
                        for b in journal.PHASES:
                            for reason in {why for _, _, why in allowed} | {"attempt 1 began again"}:
                                fine = (a, b, reason) in allowed
                                self.assertEqual(journal._wrong("phase.transition", "phase.transition/1", {"from": a, "to": b, "reason": reason}) is None, fine, (a, b, reason))
                                if not fine:
                                    with self.assertRaises(registry.LifecycleError, msg=(a, b, reason)), h.store.tx():
                                        journal.moved(h.store, run, b, reason)
            self.sql("DROP TRIGGER events_no_update")
            self.sql("UPDATE events SET record_json = replace(record_json, 'READY', 'MERGED') WHERE type = 'phase.transition'")
            self.assertEqual([e["event"] for e in journal.read(h.store.db, VALIDATOR, run_id=run_id, kinds=["phase.transition"])], [None])

    def test_only_evidence_that_is_not_valid_any_more_takes_a_phase_back(self):
        """Not time, not a restart, not another process, and not that somebody asks again."""
        run_id = self.crashed()
        where, first = self.place(run_id), self.last()
        for _ in range(3):
            self.clock += 3 * leases.SECONDS
            self.reconcile()
            with self.at("web") as h:
                self.assertEqual((self.next(h, run_id)["phase"], self.next(h, run_id)["next"]), ("IMPLEMENTED", "verify"))
                with self.assertRaises(registry.Conflict):  # nor whoever wants another attempt
                    self.implement(h, run_id, number=2)
        self.assertEqual(self.phases(after=first), [])
        (where / "code/a.txt").write_text("by hand\n")
        self.reconcile()
        with self.at("web") as h:
            self.assertEqual(self.next(h, run_id)["next"], "implement")
        self.assertEqual(self.phases(after=first), [("IMPLEMENTED", "IMPLEMENTING", self.CHANGED)])

    def test_an_attempt_says_first_why_the_phase_goes_back(self):
        """Also if nobody asked what comes next."""
        with self.working() as (h, run_id, where):
            self.implement(h, run_id)
            first = self.last()
            (where / "code/a.txt").write_text("by hand\n")
            self.implement(h, run_id, "echo more > code/more.txt", number=2)
        self.assertEqual(self.phases(after=first), [("IMPLEMENTED", "IMPLEMENTING", self.CHANGED), ("IMPLEMENTING", "IMPLEMENTING", "attempt 2 began"), ("IMPLEMENTING", "IMPLEMENTED", "attempt 2 implemented it")])

    def test_an_attempt_although_the_event_of_its_worktree_is_damaged(self):
        with self.working() as (h, run_id, _):
            self.sql("DROP TRIGGER events_no_update")
            self.sql("UPDATE events SET record_json = '{' WHERE type = 'phase.transition' AND record_json LIKE '%its worktree is ready%'")
            first = self.last()
            self.implement(h, run_id)
        self.assertEqual(self.phases(after=first), [("CLAIMED", "IMPLEMENTING", "its worktree is ready"), ("IMPLEMENTING", "IMPLEMENTING", "attempt 1 began"), ("IMPLEMENTING", "IMPLEMENTED", "attempt 1 implemented it")])

    @contextlib.contextmanager
    def failed(self, attempts_=3):
        """(the holder, a run whose work was changed after its last attempt, its worktree, what puts the work back)."""
        with self.working() as (h, run_id, where):
            for n in range(1, attempts_):
                self.implement(h, run_id, "exit 3", number=n)
            self.implement(h, run_id, number=attempts_)
            work = (where / "code/a.txt").read_text()
            (where / "code/a.txt").write_text("by hand\n")
            self.assertEqual((self.next(h, run_id)["phase"], self.next(h, run_id)["next"]), ("FAILED", "person"))
            yield h, run_id, where, lambda: (where / "code/a.txt").write_text(work)

    def test_out_of_failed_with_exactly_the_work_that_was_there(self):
        with self.failed() as (h, run_id, where, back):
            first = self.last()
            for what, almost in {"another text": lambda: (where / "code/a.txt").write_text("nearly\n"), "one file more": lambda: (back(), (where / "more.txt").write_text("")), "one that can be executed": lambda: ((where / "more.txt").unlink(), (where / "code/new.txt").chmod(0o755))}.items():
                with self.subTest(what):
                    almost()
                    with self.nothing():
                        self.assertEqual(self.next(h, run_id)["phase"], "FAILED")
            (where / "code/new.txt").chmod(0o644)
            said = self.next(h, run_id)
            self.assertEqual((said["phase"], said["next"], said["checkpoint"]), ("IMPLEMENTED", "verify", self.kept(h, run_id)[-1]["checkpoint_id"]))
            self.assertEqual(self.phases(after=first), [("FAILED", "IMPLEMENTED", self.RESTORED)])

    def test_that_gives_no_attempt_and_no_budget_back(self):
        """A budget that is used up to the last token, with an attempt to spare."""
        self.limit(budget={"claude": {"run": {"tokens": 2 * 2241}}})
        with self.working() as (h, run_id, where):
            for n in (1, 2):
                (where / f"n{n}.txt").write_text("x")
                self.implement(h, run_id, f"echo {n} > code/a.txt", number=n)
            made = self.sql("SELECT * FROM attempts"), self.sql("SELECT * FROM attempt_ends")
            (where / "code/a.txt").write_text("by hand\n")
            self.assertEqual(self.next(h, run_id)["phase"], "FAILED")
            (where / "code/a.txt").write_text("2\n")
            self.assertEqual(self.next(h, run_id)["phase"], "IMPLEMENTED")
            (where / "code/a.txt").write_text("by hand\n")
            with self.assertRaisesRegex(attempts.Exhausted, "the budget of the run is used up: 4482 of 4482 tokens"):  # before and after
                self.implement(h, run_id, number=3)
            self.assertEqual(self.next(h, run_id)["phase"], "FAILED")
            self.assertEqual((self.sql("SELECT * FROM attempts"), self.sql("SELECT * FROM attempt_ends"), h.store.get("web")["limits"]["max_attempts"]), (*made, 3))

    def test_a_ticket_whose_budget_an_earlier_run_used_up(self):
        self.limit(budget={"claude": {"ticket": {"tokens": 2241}}})
        with self.working() as (h, run_id, _):
            self.implement(h, run_id)
            h.release(run_id, "abandoned")
        first = self.last()
        with self.working() as (h, run_id, _):
            self.assertEqual((self.next(h, run_id)["phase"], self.next(h, run_id)["next"]), ("FAILED", "person"))
            self.assertEqual(self.phases(after=first), [("READY", "CLAIMED", "it was claimed"), ("CLAIMED", "IMPLEMENTING", "its worktree is ready"), ("IMPLEMENTING", "FAILED", self.LEFT)])
            self.assertEqual(attempts.of(h.store.db, run_id), [])

    def test_out_of_failed_only_with_the_approvals_of_the_claim(self):
        """They are asked for after the work was looked at, and have to hold still until it is written down."""
        with self.failed() as (h, run_id, _, back):
            back()
            first, clock, real = self.last(), self.clock, leases.Holder.as_found
            for what, change in {"the lease": lambda: setattr(self, "clock", clock + 3 * leases.SECONDS), "the policy": lambda: setattr(self, "reread", (["the policy changed"], [])),
                                 "the ledger": lambda: self.sql("INSERT INTO seen_commits VALUES (NULL, ?, 'ledger', ?, ?, 'x')", self.ids["api"], self.ledger, "5" * 40), "the project": lambda: self.sql("UPDATE projects SET updated_at = 'x' WHERE alias = 'web'")}.items():
                with self.subTest(what):
                    whole = self.sql("SELECT updated_at FROM projects WHERE alias = 'web'")[0]
                    with unittest.mock.patch.object(leases.Holder, "as_found", lambda h: (change(), real(h))[1]), self.assertRaises(registry.RegistryError):
                        self.next(h, run_id)
                    self.assertEqual(self.phases(after=first), [])
                    self.reread, self.clock = ([], []), clock
                    self.sql("UPDATE projects SET updated_at = ? WHERE alias = 'web'", *whole)
            self.heads = "5" * 40, self.heads[1]
            with self.meanwhile(lambda: setattr(self, "wrong", {"web": {"ticket": ("failed", None)}})):  # it was in force when the run was asked for, and is not after its work was looked at
                self.assertEqual(self.next(h, run_id)["phase"], "BLOCKED")
            self.assertEqual(self.phases(after=first), [("FAILED", "BLOCKED", "an approval of the claim could not be used")])
            self.wrong = {}
            with self.nothing():
                self.assertEqual(self.next(h, run_id)["phase"], "BLOCKED")  # and not when they are good again

    @contextlib.contextmanager
    def meanwhile(self, change):
        """Something changes right after the work was looked at for the first time."""
        real, times = checkpoints.observed, []

        def observed(*a):
            seen = real(*a)
            times.append(1)
            if len(times) == 1:
                change()
            return seen
        with unittest.mock.patch.object(checkpoints, "observed", observed):
            yield
        self.assertGreater(len(times), 0)

    def test_what_changes_while_it_is_looked_at_is_not_written_down(self):
        """Neither that the work was put back, nor that it was changed: what is there is something else by then, and whoever asks again gets the answer."""
        with self.failed() as (h, run_id, where, back):
            back()
            with self.nothing(), self.meanwhile(lambda: (where / "code/a.txt").write_text("again\n")), self.assertRaises(worktrees.Unavailable):
                self.next(h, run_id)
            self.assertEqual(self.next(h, run_id)["phase"], "FAILED")
            h.release(run_id, "abandoned")
        self.wrong = {"web": {"ticket": policy.digest("another")}}
        with self.working() as (h, run_id, where):
            self.implement(h, run_id)
            work, first = (where / "code/a.txt").read_text(), self.last()
            (where / "code/a.txt").write_text("by hand\n")
            with self.meanwhile(lambda: (where / "code/a.txt").write_text(work)), self.assertRaises(registry.Conflict):
                self.implement(h, run_id, number=2)
            self.assertEqual((self.next(h, run_id)["phase"], len(attempts.of(h.store.db, run_id)), self.phases(after=first)), ("IMPLEMENTED", 1, []))
            (where / "code/a.txt").write_text("by hand\n")  # and if somebody only asks, both are told as they were found
            with self.meanwhile(lambda: (where / "code/a.txt").write_text(work)):
                self.assertEqual(self.next(h, run_id)["next"], "implement")
            self.assertEqual(self.next(h, run_id)["phase"], "IMPLEMENTED")
            self.assertEqual(self.phases(after=first), [("IMPLEMENTED", "IMPLEMENTING", self.CHANGED), ("IMPLEMENTING", "IMPLEMENTED", self.RESTORED)])

    def test_a_worktree_that_takes_its_time(self):
        """One look can take nearly all of the time that a lease has, and the answer about the approvals the rest; and more than that if nobody goes on with what it finds."""
        real, takes, asked = checkpoints.observed, 100, []
        self.during = lambda: (asked.append(1), setattr(self, "clock", self.clock + 25))

        def observed(*a):
            self.clock += takes
            return real(*a)
        with self.working() as (h, run_id, where):
            for n in (1, 2, 3):
                self.implement(h, run_id, f"echo {n} > code/a.txt", number=n)
                (where / "code/a.txt").write_text("by hand\n")
            with unittest.mock.patch.object(checkpoints, "observed", observed):
                self.assertEqual(self.next(h, run_id)["phase"], "FAILED")
                (where / "code/a.txt").write_text("3\n")
                h.beat(run_id)  # as its holder does between its steps
                self.assertEqual(self.next(h, run_id)["phase"], "IMPLEMENTED")
                h.beat(run_id)
                (where / "code/a.txt").write_text("by hand\n")
                takes = leases.SECONDS + 1
                self.assertEqual(self.next(h, run_id)["phase"], "FAILED")
                (where / "code/a.txt").write_text("3\n")
                first = self.last()
                asked.clear()
                with self.assertRaises(leases.Stale):  # what comes out of FAILED goes on, and needs its lease for that
                    self.next(h, run_id)
                self.assertEqual((self.phases(after=first), len(asked)), ([], 1))  # it was late after the first look, so nobody was asked again

    def test_what_git_ignores_keeps_no_run_from_going_on(self):
        """A directory that nobody can read, for example a cache. It is in no checkpoint."""
        with self.working() as (h, run_id, where):
            self.implement(h, run_id, WORK, "echo cache/ > .gitignore")
            (where / "cache").mkdir()
            (where / "cache").chmod(0)
            self.addCleanup(lambda: (where / "cache").chmod(0o700))
            self.assertEqual(self.next(h, run_id)["phase"], "IMPLEMENTED")
            (where / "code/a.txt").write_text("by hand\n")
            self.assertEqual(self.next(h, run_id)["next"], "implement")

    def test_a_phase_keeps_no_attempt_from_its_end(self):
        """The session was over when its process died, and then the run was blocked, or what the Journal says of it was damaged. How it ended is written down all the same, or nobody could ever let go of the repository."""
        blocked = ("IMPLEMENTING", "BLOCKED", "an approval of the claim could not be used")
        for what, damaged, after in (("damaged", "IMPLEMENTING", [("CLAIMED", "IMPLEMENTING", "its worktree is ready"), ("IMPLEMENTING", "IMPLEMENTED", self.RESTORED)]), ("blocked", None, [blocked]), ("blocked, and that is damaged", "BLOCKED", [None])):
            with self.subTest(what):
                with self.working() as (h, run_id, _), unittest.mock.patch.object(attempts, "settle", lambda *_: None):
                    self.implement(h, run_id)
                self.reconcile()
                first = self.last()
                with self.at("web") as h:
                    if what != "damaged":
                        self.wrong = {"web": {"ticket": ("failed", None)}}
                        with self.assertRaises(leases.Blocked):
                            h.go_on(run_id)
                        self.wrong = {}
                    if damaged:
                        self.sql("DROP TRIGGER events_no_update")
                        self.sql("UPDATE events SET record_json = '{' WHERE run_id = ? AND type = 'phase.transition' AND record_json LIKE ?", run_id, f"%{damaged}%")
                    self.assertEqual(journal.phase_of(h.store.db, run_id), {"IMPLEMENTING": "CLAIMED", "BLOCKED": "IMPLEMENTING", None: "BLOCKED"}[damaged])
                    self.assertEqual(attempts.settle(h, run_id, self.env)["end"]["outcome"], "done")
                    ck = self.kept(h, run_id)[-1]
                    self.assertEqual((ck["classification"], ck["phase"], ck["next_action"], ck["blockers"]), ("IMPLEMENTED", "IMPLEMENTED", "verify the work of attempt 1", []) if what == "damaged" else
                                     ("IMPLEMENTED", "BLOCKED", "a person has to abandon the run: it does not go on", ["an approval of the claim could not be used"]))
                    self.assertEqual(self.next(h, run_id)["next"], "verify" if what == "damaged" else "person")
                    found = [e["event"] and e["event"]["payload"] for e in journal.read(h.store.db, VALIDATOR, after=first) if not e["event"] or e["event"]["type"] == "phase.transition"]
                    self.assertEqual([p and (p["from"], p["to"], p["reason"]) for p in found], after)
                    self.assertEqual(h.release(run_id, "abandoned")[0], "released")
            self.wrong = {"web": {"ticket": policy.digest(["another", what])}}

    def test_a_phase_keeps_no_repository(self):
        """An event was changed into another one that there could be, and the ledger does not say so. The run is blocked and abandoned as always."""
        for to, reason in (("BLOCKED", "an approval of the claim could not be used"), ("FAILED", self.LEFT)):
            with self.subTest(to), self.working() as (h, run_id, _):
                self.sql("DROP TRIGGER events_no_update")
                (n, text), = self.sql("SELECT event_id, record_json FROM events WHERE run_id = ? AND record_json LIKE '%its worktree is ready%'", run_id)
                e = strictjson.loads(text)
                e.update(phase=to, severity="error", payload={"from": "CLAIMED" if to == "BLOCKED" else "IMPLEMENTING", "to": to, "reason": reason})
                self.sql("UPDATE events SET record_json = ? WHERE event_id = ?", strictjson.dumps(e), n)
                self.assertEqual(journal.phase_of(h.store.db, run_id), to)
                self.wrong = {"web": {"ticket": ("failed", None)}}
                with self.assertRaises(leases.Blocked):
                    h.go_on(run_id)
                self.assertEqual(h.run(run_id)["state"], "blocked")
                self.assertEqual(h.release(run_id, "abandoned")[0], "released")
            self.wrong = {"web": {"ticket": policy.digest(["another", to])}}

    def test_only_who_has_proved_it_says_so(self):
        """moved() takes the word of whoever calls it. These do, and each has the proof in the same transaction."""
        said = {f.name: re.findall(r"journal\.(moved|CHANGED|RESTORED|OF_THIS|OVER|REVIEW_OF_THIS|REVIEW_OVER)\b", f.read_text(encoding="utf-8")) for f in (ROOT / "core/greenlight_core").glob("*.py")}
        self.assertEqual({name: {w: words.count(w) for w in sorted(set(words))} for name, words in said.items() if words},
                         {"attempts.py": {"CHANGED": 1, "moved": 4}, "leases.py": {"moved": 2}, "resume.py": {"CHANGED": 3, "OF_THIS": 1, "OVER": 2, "RESTORED": 2, "REVIEW_OF_THIS": 1, "REVIEW_OVER": 1, "moved": 1}, "review.py": {"moved": 1}, "verification.py": {"moved": 1}, "worktrees.py": {"moved": 1},
                          "views.py": {"OF_THIS": 1, "REVIEW_OF_THIS": 1, "REVIEW_OVER": 1}})  # this one only reads what was said: it has no `moved`

    def test_the_approvals_are_asked_for_again_on_the_way_out_of_failed_only(self):
        """Whoever asks can get no answer, and that blocks a run for good."""
        real, asked = leases.Holder.go_on, []
        with self.failed() as (h, run_id, where, back), unittest.mock.patch.object(leases.Holder, "go_on", lambda *a: (asked.append(1), real(*a))[1]):
            for change, phase, times in ((back, "IMPLEMENTED", 2), (lambda: None, "IMPLEMENTED", 1), (lambda: (where / "code/a.txt").write_text("again\n"), "FAILED", 1), (lambda: None, "FAILED", 1)):
                change()
                asked.clear()
                self.assertEqual((self.next(h, run_id)["phase"], len(asked)), (phase, times))

    def test_an_interruption_says_the_phase_that_it_found(self):
        """It is written down before the approvals are asked for, so it cannot say that the run is out of FAILED."""
        with self.failed() as (_, run_id, _, back):
            back()
        self.reconcile()
        first = self.last()
        with self.at("web") as h:
            self.wrong = {"web": {"ticket": ("failed", None)}}
            self.assertEqual(self.next(h, run_id)["phase"], "BLOCKED")
            self.assertEqual([(ck["classification"], ck["phase"]) for ck in self.kept(h, run_id)[-2:]], [("INTERRUPTED", "FAILED"), ("BLOCKED", "BLOCKED")])
        self.assertNotIn("IMPLEMENTED", [phase for _, phase, _ in self.told(after=first)])

    def test_nobody_comes_back_from_an_end(self):
        """Finished, abandoned or blocked for good: the work can be as it was, and the approvals good. Nothing is written of its phase any more."""
        for end in ("finished", "abandoned", "blocked"):
            with self.subTest(end), self.failed() as (h, run_id, _, back):
                if end == "blocked":
                    self.wrong = {"web": {"ticket": ("failed", None)}}
                    self.assertEqual(self.next(h, run_id)["phase"], "BLOCKED")
                    self.wrong = {}
                else:
                    h.release(run_id, end)
                    self.next(h, run_id)  # an interruption that nobody had written down
                back()
                run = h.run(run_id)
                with self.nothing():
                    said = self.next(h, run_id)
                    self.assertEqual((said["phase"], said["next"]), ("BLOCKED", "person") if end == "blocked" else (None, None))
                    for (a, b), reason in journal.TRANSITIONS.items():
                        said, last = reason.pattern.replace(r"\d+", "4").split("|")[0], "BLOCKED" if b == end.upper() else a  # that it is blocked is where it is
                        with unittest.mock.patch.object(journal, "phase_of", lambda *_: last), self.assertRaises(registry.LifecycleError, msg=(a, b)), h.store.tx():
                            journal.moved(h.store, run, b, said)
                    with self.assertRaises(registry.RegistryError):
                        self.implement(h, run_id, number=4)
                if end == "blocked":
                    h.release(run_id, "abandoned")
            self.wrong = {"web": {"ticket": policy.digest(["another", end])}}

    def test_a_run_from_before_there_was_a_journal(self):
        """Where its phase began was never recorded, so none is made up. It goes on all the same."""
        for work in (None, WORK):
            with self.subTest(work=work):
                run_id = self.crashed(work)
                self.sql("DROP TRIGGER events_no_delete")
                self.sql("DELETE FROM events WHERE run_id = ? AND type <> 'checkpoint.written'", run_id)
                with self.at("web") as h:
                    self.assertEqual(self.next(h, run_id)["next"], "implement" if work is None else "verify")
                    self.assertEqual(self.phases(), [])
                    if work is None:
                        self.implement(h, run_id)
                        self.assertEqual((self.phases(), self.next(h, run_id)["next"]), ([], "verify"))
                    h.release(run_id, "abandoned")
            self.wrong = {"web": {"ticket": policy.digest(["another", work])}}


class Read(Events):
    def test_from_a_cursor(self):
        with self.store() as s:
            for n in range(5):
                self.add(s, fact=self.fact(f"n{n}"), alias=ALIASES[n % 2])
            every = journal.read(s.db, VALIDATOR, limit=1000)
            self.assertEqual([e["event_id"] for e in every], list(range(1, self.last() + 1)))
            cursor, seen = 0, []
            while found := journal.read(s.db, VALIDATOR, after=cursor, limit=2):
                self.assertLessEqual(len(found), 2)
                seen, cursor = [*seen, *found], found[-1]["event_id"]
            self.assertEqual(seen, every)
            self.assertEqual(journal.read(s.db, VALIDATOR, limit=3, newest=True), every[:-4:-1])
            self.assertEqual(journal.read(s.db, VALIDATOR, limit=2, newest=True, before=4), [every[2], every[1]])

    def test_what_is_asked_for(self):
        run_id = self.claimed("api")
        self.clock += 100
        other = self.claimed("tool") if self.reconcile() else None
        with self.store() as s:
            def found(**which):
                return [e["event"] for e in journal.read(s.db, VALIDATOR, limit=1000, **which)]
            self.assertEqual({e["project_id"] for e in found(project_id=self.ids["api"])}, {self.ids["api"]})
            self.assertEqual({e["run_id"] for e in found(run_id=run_id)}, {run_id})
            self.assertEqual({e["type"] for e in found(kinds=("run.started", "lease.expired"))}, {"run.started", "lease.expired"})
            self.assertEqual({e["run_id"] for e in found(since=stamp(START + 100), kinds=("run.started",))}, {other})
            self.assertEqual({e["run_id"] for e in found(until=stamp(START + 100), kinds=("run.started",))}, {run_id})
            self.assertEqual(found(project_id="prj' OR 1=1 --"), [])

    def test_what_is_damaged_hides_nobody_else(self):
        """AC4: its number is told, and nothing of what it says."""
        run_id = self.claimed("api")
        n, text = self.sql("SELECT event_id, record_json FROM events WHERE run_id = ? AND type = 'run.started'", run_id)[0]
        doc = json.loads(text)
        for what, row in {"no JSON": {"record_json": "{canary"}, "a field more": {"record_json": json.dumps({**doc, "canary": 1})}, "another payload": {"record_json": json.dumps({**doc, "payload": {"base_commit": "canary"}})}, "another payload contract": {"record_json": json.dumps({**doc, "payload_schema": "canary/1"})},
                          "another id": {"record_json": json.dumps({**doc, "event_id": n + 1})}, "a number that is a truth": {"record_json": json.dumps({**doc, "sanitized": 1})}, "no text": {"record_json": b"\xff"}, "a time that is no text": {"recorded_at": b"\xff"}, "a key that is no text": {"idempotency_key": b"\xff"}, "another project": {"project_id": self.ids["web"]}, "another run": {"run_id": None}, "another type": {"type": "run.finished"}, "another time": {"recorded_at": stamp(START + 1)}, "another key": {"idempotency_key": "canary"},
                          "another ticket": {"record_json": json.dumps({**doc, "ticket": {**doc["ticket"], "issue": 13}})}, "another text of it": {"record_json": json.dumps({**doc, "ticket": {**doc["ticket"], "spec_hash": "sha256:" + "9" * 64}})}, "no ticket": {"record_json": json.dumps({**doc, "ticket": None})},
                          "whose name is in it": {"record_json": json.dumps({**doc, "source": {"source": "core", "actor": "canary"}})}, "somebody else's repository": {"record_json": json.dumps({**doc, "repo": "github.com/canary/canary"})}, "a project that is a text": {"project_id": "canary"}, "another moment": {"record_json": json.dumps({**doc, "occurred_at": stamp(START + 9)})},
                          "a fact that is a text": {"idempotency_key": (other := f"{self.ids['api']}:{run_id}:run.started:/home/canary"), "record_json": json.dumps({**doc, "idempotency_key": other})},
                          "a key of another project": {"idempotency_key": (key := f"{self.ids['web']}:{run_id}:run.started:1"), "record_json": json.dumps({**doc, "idempotency_key": key})}}.items():
            with self.subTest(what), self.store() as s:  # to open it makes the triggers again
                self.sql("DROP TRIGGER events_no_update")
                whole = self.sql("SELECT * FROM events WHERE event_id = ?", n)[0]
                self.sql(f"UPDATE events SET {', '.join(f'{c} = CAST(? AS TEXT)' for c in row)} WHERE event_id = {n}", *row.values())
                found = journal.read(s.db, VALIDATOR, limit=1000)
                self.assertEqual([e["event_id"] for e in found if e["event"] is None], [n])
                self.assertEqual(len(found), self.last())
                self.assertNotIn("canary", repr(found))
                self.sql(f"UPDATE events SET idempotency_key = ?, type = ?, project_id = ?, run_id = ?, record_json = ?, recorded_at = ? WHERE event_id = {n}", *whole[1:])
                self.assertEqual([e for e in journal.read(s.db, VALIDATOR, limit=1000) if e["event"] is None], [])

    def test_a_transition_to_another_phase_than_it_says(self):
        run_id = self.claimed("api")
        self.sql("DROP TRIGGER events_no_update")
        self.sql("UPDATE events SET record_json = replace(record_json, '\"phase\": \"CLAIMED\"', '\"phase\": \"MERGED\"') WHERE type = 'phase.transition'")
        with contextlib.closing(sqlite3.connect(self.db)) as c:
            self.assertEqual([e["event"] for e in journal.read(c, VALIDATOR, run_id=run_id) if not e["event"]], [None])

    def test_a_run_under_another_project(self):
        """Also when the same run was read right before, as what it is."""
        run_id = self.claimed("api")
        self.sql("DROP TRIGGER events_no_update")
        self.sql("UPDATE events SET project_id = ?1, idempotency_key = replace(idempotency_key, ?2, ?1), record_json = replace(replace(record_json, ?2, ?1), 'synthetic/api', 'synthetic/web') WHERE run_id = ?3 AND type = 'phase.transition'", self.ids["web"], self.ids["api"], run_id)
        with contextlib.closing(sqlite3.connect(self.db)) as c:
            self.assertEqual([bool(e["event"]) for e in journal.read(c, VALIDATOR, after=6)], [True, True, False])

    def test_each_journal_has_a_name(self):
        """So that nobody goes on with the cursor of another one."""
        with self.store() as s:
            name = journal.name(s.db)
        with self.store() as s:
            self.assertEqual(journal.name(s.db), name)
        self.assertRegex(name, "^[0-9a-f]{32}$")
        for bad in ("'/home/canary'", "CAST(X'FF' AS TEXT)", "7"):
            self.sql(f"UPDATE meta SET value = {bad} WHERE key = 'journal_id'")
            with contextlib.closing(sqlite3.connect(self.db)) as c:
                self.assertIsNone(journal.name(c))
            with self.store() as s:  # one that is none gets another: whoever has a cursor starts anew, and nobody is kept out
                self.assertNotIn(journal.name(s.db), (None, name))
        with contextlib.closing(registry.Store(self.tmp / "other" / "greenlight.db", VALIDATOR)) as s:
            self.assertNotEqual(journal.name(s.db), name)


class Decides(unittest.TestCase):
    def test_nothing_is_decided_by_it(self):
        """Who writes in it only asks for the last phase of a run, to say where a transition began."""
        import greenlight_core
        import pathlib
        code = {p.stem: p.read_text(encoding="utf-8") for p in pathlib.Path(greenlight_core.__file__).parent.glob("*.py")}
        used = {n: set(re.findall(r"\bjournal\.(\w+)\(", text)) for n, text in code.items() if n not in ("journal", "views", "dashboard")}
        self.assertEqual({n: u for n, u in used.items() if u - {"append", "moved", "following", "event", "key", "name", "phase_of", "a_time"}}, {})
        self.assertLessEqual({n for n, u in used.items() if u}, {"registry", "leases", "attempts", "checkpoints", "resume", "review", "sightings", "verification", "worktrees"})


del Runs, Host  # what this is made of runs in its own module
if __name__ == "__main__":
    unittest.main()
