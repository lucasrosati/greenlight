"""B5: what the Control Center shows, to whom, and that it can change nothing (spec v1 §1, §3, §8; ADR-0004; #54; docs/dashboard.md).

The server is always another process, started by the command as a person would. What it shows comes from real operations of the core on synthetic projects.
"""
import contextlib
import http.client
import json
import os
import re
import signal
import socket
import sqlite3
import subprocess
import threading
import time
import unittest
import unittest.mock
import zlib

from greenlight_core import cli, dashboard, ids, journal, leases, policy, providers, registry, statefiles, verification, views
from support import CLI, PYTHON, ROOT
from test_checkpoints import WORK, Runs
from test_integrity import VALIDATOR
from test_leases import ALIASES, START, Host, project, stamp
from test_providers import claude


class Looks(Host):
    """Somebody who asks the views directly."""

    def ask(self, where="/api/summary", **q):
        return views.answer(self.db, VALIDATOR, where, [(k, str(v)) for k, vs in q.items() for v in (vs if isinstance(vs, list) else [vs])])


class Shown(Runs, Looks):
    def test_a_project_that_nobody_worked_on(self):
        said = self.ask()
        self.assertEqual({k: said[k] for k in ("origin", "projects", "runs", "at_work", "attention", "days")}, {"origin": "real", "projects": {"total": 3, "damaged": 0, "lifecycle": {"REGISTERED": 3}}, "runs": {"total": 0, "state": {}}, "at_work": [], "attention": [], "days": []})
        self.assertEqual(said["usage"], {"sessions": 0, "open": 0, "tokens_unknown": 0, "cost_unknown": 0, "input_tokens": None, "output_tokens": None, "cost_usd": None, "cost_quality": "unknown"})
        self.assertEqual([(p["alias"], p["damaged"], p["runs"], p["open_run"]) for p in self.ask("/api/projects")["projects"]], [(a, False, {}, None) for a in ALIASES])
        self.assertEqual((said["last_event_id"], len(self.ask("/api/events")["events"])), (6, 6))

    def test_without_a_registry(self):
        for where in views.ANSWERS:
            said = views.answer(self.tmp / "none" / "greenlight.db", VALIDATOR, where, [])
            self.assertEqual((said["journal"], said["last_event_id"]), (None, 0))
        self.assertFalse((self.tmp / "none").exists())
        with self.assertRaises(views.Unknown):
            views.answer(self.tmp / "none" / "greenlight.db", VALIDATOR, f"/api/runs/{ids.new_run_id()}", [])

    def test_a_run_from_its_claim_to_its_end(self):
        self.limit(budget={"claude": {"attempt": {"tokens": 5000, "cents": 40}, "run": {"tokens": 9000, "cents": 100}, "ticket": {"cents": 200}}})
        with self.working() as (h, run_id, _):
            self.implement(h, run_id, "exit 3")  # and says nothing of what it used
            self.clock += 60
            at_work = self.ask()["at_work"]
            self.assertEqual([(r["run_id"], r["state"], r["phase"], r["late"]) for r in at_work], [(run_id, "active", "IMPLEMENTING", False)])
            self.clock += leases.SECONDS
            self.assertEqual([(a["what"], a["run_id"], a["since"]) for a in self.ask()["attention"]], [("late", run_id, stamp(START))])
            self.clock -= leases.SECONDS
            h.go_on(run_id)
            a = self.implement(h, run_id, number=2)
            h.release(run_id, "finished")
        r = self.ask(f"/api/runs/{run_id}")
        self.assertEqual({k: r[k] for k in ("alias", "issue", "state", "phase", "provider", "attempts", "max_attempts", "late", "damaged", "criteria", "worktree", "base_commit", "claimed_at", "ended_at", "expires_at")},
                         {"alias": "web", "issue": 12, "state": "finished", "phase": "IMPLEMENTED", "provider": "claude", "attempts": 2, "max_attempts": 3, "late": False, "damaged": False, "criteria": ["AC1", "AC2"], "worktree": "ready", "base_commit": self.bases["web"],
                          "claimed_at": stamp(START), "ended_at": stamp(START + 60), "expires_at": None})
        self.assertEqual(r["usage"], {"sessions": 2, "open": 0, "tokens_unknown": 1, "cost_unknown": 1, "input_tokens": 2220, "output_tokens": 21, "cost_usd": 0.254, "cost_quality": "estimated"})
        # the first session counts for all that it was allowed, as the core counts it
        self.assertEqual([tuple(b.values()) for b in r["budgets"]], [("attempt", "cents", 40, 26, 0, 0), ("attempt", "tokens", 5000, 2241, 0, 0), ("run", "cents", 100, 26, 40, 1), ("run", "tokens", 9000, 2241, 5000, 1), ("ticket", "cents", 200, 26, 40, 1)])
        self.assertEqual([(s["number"], s["outcome"], s["exit"], s["usage"]["quality"]) for s in r["sessions"]], [(1, "failed", 3, "unknown"), (2, "done", 0, "observed")])
        self.assertEqual(r["sessions"][1]["duration_ms"], a["end"]["duration_ms"])
        self.assertEqual([(c["classification"], c["pending_criteria"], set(c["gates"].values())) for c in r["checkpoints"]], [("IMPLEMENTED", ["AC1", "AC2"], {"not_run"})])
        self.assertEqual([e["event"]["run_id"] for e in r["events"]], [run_id] * len(self.sql("SELECT 1 FROM events WHERE run_id = ?", run_id)))

    def test_a_run_that_was_verified(self):
        """C2: what it says of each criterion, and nothing that a check printed."""
        self.profile, self.shows, secret = "web-react", {"AC1": ["unit"]}, "sk-synthetic-0123456789"
        with self.store() as s, s.tx():
            rec = s.get("web")
            s._write_config(rec, {**self.shipped(), "overrides": {"schema_version": 1, "project_id": rec["project_id"], "restrict": {"add_verification": [{"id": "unit", "adapter": "command", "argv": ["sh", "-c", "cat $HOME/says; exit $(cat $HOME/exit)"], "cwd": ".", "timeout_s": 60}]}}})
        (self.worker_home / "says").write_text(secret)
        (self.worker_home / "exit").write_text("0")
        with unittest.mock.patch.object(verification, "runner", lambda: verification.Runner({"sh": "/bin/sh"}, {"HOME": str(self.worker_home), "PATH": "/usr/bin:/bin"})), self.working() as (h, run_id, where):
            self.assertEqual(self.ask(f"/api/runs/{run_id}")["verifications"], [])
            self.implement(h, run_id, WORK, "git add -A; git commit -q -m work")
            verification.verify(h, run_id, 1, self.env)
            r, head = self.ask(f"/api/runs/{run_id}"), self.git("rev-parse", "HEAD", cwd=where)
            self.assertEqual((r["phase"], r["verifications"]), ("VERIFYING", [{"number": 1, "head_sha": head, "started_at": stamp(START), "recorded_at": stamp(START), "status": "inconclusive", "reason": "", "criteria": {"AC1": "PASS", "AC2": "UNKNOWN"},
                                                                               "checks": [{"id": "unit", "adapter": "command", "result": "PASS", "reason": ""}], "counts": True, "evidence": "there"}]))
            self.assertNotIn(secret, json.dumps(r))
            for t in ("verifications", "verification_ends"):
                self.sql(f"DROP TRIGGER {t}_no_update")
            for change in (("UPDATE verifications SET started_at = ?", secret), ("UPDATE verifications SET started_at = ?", stamp(START))):
                self.sql(*change)
                r = self.ask(f"/api/runs/{run_id}")
                self.assertEqual((r["verifications"] is None, secret in json.dumps(r)), (change[1] == secret, False))
            for change in (("UPDATE verification_ends SET status = 'pass'",), ("UPDATE verification_ends SET result_json = replace(result_json, '\"reason\": \"\"', ?)", f'"reason": "{secret}"')):
                self.sql(*change)
                r = self.ask(f"/api/runs/{run_id}")
                self.assertIsNone(r["verifications"])
                self.assertNotIn(secret, json.dumps(r))

    def test_a_registry_from_before_there_were_verifications(self):
        """The dashboard makes no table, and needs none for what was not there."""
        run_id = self.crashed()
        with self.at("web") as h:
            h.reconcile()
            self.next(h, run_id)
        for t in ("verification_ends", "verifications"):
            self.sql(f"DROP TABLE {t}")
        r = self.ask(f"/api/runs/{run_id}")
        self.assertEqual((r["verifications"], [c["classification"] for c in r["checkpoints"]], r["damaged"]), ([], ["IMPLEMENTED", "INTERRUPTED"], False))
        self.assertEqual(self.sql("SELECT name FROM sqlite_master WHERE name LIKE 'verification%'"), [])

    def test_what_waits_for_somebody(self):
        blocked = self.crashed(None)
        with self.at("web") as h:
            self.wrong = {"web": {"ticket": ("failed", None)}}
            self.next(h, blocked)
        self.wrong = {}
        interrupted = self.crashed(alias="api")
        with self.working("tool") as (h, failed, _):
            for n in (1, 2, 3):
                self.implement(h, failed, "exit 3", number=n)
            self.next(h, failed)
            with self.store() as s:
                s.record_doctor(s.get("tool"), ["a reason with /home/canary in it"])
            said = self.ask()
            self.assertEqual([(a["alias"], a["what"], a["run_id"]) for a in said["attention"]], [("api", "interrupted", interrupted), ("tool", "project-blocked", None), ("tool", "failed", failed), ("web", "blocked", blocked)])
            self.assertEqual(said["runs"]["state"], {"active": 1, "blocked": 1, "interrupted": 1})
            tool, = self.ask("/api/projects", project=self.ids["tool"])["projects"]
            self.assertEqual((tool["lifecycle"], tool["blocked_reasons"], tool["open_run"]["run_id"]), ("BLOCKED", 1, failed))

    def test_a_filter_leaves_out_everything_else(self):
        """AC4, AC8."""
        runs = {}
        for n, alias in enumerate(ALIASES):
            self.clock = START + n * 86400
            with self.working(alias) as (h, runs[alias], _):
                self.implement(h, runs[alias])
                h.release(runs[alias], "finished" if alias != "web" else "abandoned")
        mine = self.ids["tool"]
        for where in ("/api/summary", "/api/projects", "/api/runs", "/api/events", "/api/usage"):
            text = json.dumps(self.ask(where, project=mine))
            self.assertIn(mine, text)
            for other in ("api", "web"):
                self.assertNotIn(self.ids[other], text, where)
                self.assertNotIn(runs[other], text, where)
        day = {"since": stamp(START + 86000), "until": stamp(START + 87000)}
        for q, expected in (({}, ["web", "tool", "api"]), ({"state": "finished"}, ["tool", "api"]), ({"provider": "codex"}, []), ({"provider": "claude"}, ["web", "tool", "api"]), (day, ["tool"]), ({"state": "abandoned", **day}, []), ({"limit": 1}, ["web"])):
            with self.subTest(q):
                self.assertEqual([r["alias"] for r in self.ask("/api/runs", **q)["runs"]], expected)
        first = self.ask("/api/runs", limit=2)
        self.assertEqual(([r["alias"] for r in self.ask("/api/runs", limit=2, before=first["next"])["runs"]], first["total"]), (["api"], 3))
        self.assertEqual({e["project_id"] for e in self.ask("/api/events", **day)["events"]}, {mine})
        used = self.ask("/api/usage")
        self.assertEqual(([d["day"] for d in used["days"]], [d["sessions"] for d in used["days"]]), (["2027-01-15", "2027-01-16", "2027-01-17"], [1, 1, 1]))
        self.assertEqual([d["day"] for d in self.ask("/api/usage", tz=840)["days"]], ["2027-01-14", "2027-01-15", "2027-01-16"])
        self.assertEqual([p["alias"] for p in self.ask("/api/usage", **day)["projects"]], ["tool"])
        self.assertEqual(self.ask("/api/usage", provider="codex")["total"]["input_tokens"], None)
        self.assertEqual([(m["provider"], m["model"]) for m in used["models"]], [("claude", "claude-haiku-5-5,claude-opus-5-6[1m]")])

    def test_the_sums_are_those_of_the_numbers(self):
        """AC9: money is not added as a computer adds fractions, and what is missing is told."""
        self.limit(max_attempts=3)
        with self.working() as (h, run_id, _):
            for n, cost in enumerate((0.1, 0.2, None), 1):
                self.do(h, run_id, n, self.says(claude(total_cost_usd=cost)))
        total = self.ask("/api/usage")["total"]
        self.assertEqual((total["cost_usd"], total["cost_unknown"], total["tokens_unknown"], total["sessions"], total["input_tokens"]), (0.3, 1, 0, 3, 6660))

    def test_a_sum_that_no_number_can_say(self):
        """A provider can say any number. Two of them can be more than JSON has a number for: the sum is not known then, and the rest is answered."""
        self.limit(budget={"claude": {"run": {"cents": 100}}})
        with self.working() as (h, run_id, _):
            self.do(h, run_id, 1, self.says(claude(total_cost_usd=1.7e308)))
        self.assertEqual([tuple(b.values()) for b in self.ask(f"/api/runs/{run_id}")["budgets"]], [("run", "cents", 100, None, 0, 0)])  # nor in cents
        self.reconcile()
        with self.working("api") as (h, run_id, _):
            for n in (1, 2):
                self.do(h, run_id, n, self.says(claude(total_cost_usd=1.7e308)))
        total = self.ask("/api/usage", project=self.ids["api"])["total"]
        self.assertEqual((total["cost_usd"], total["cost_unknown"], total["cost_quality"], total["input_tokens"]), (None, 2, "unknown", 4440))
        self.assertEqual([s["usage"]["cost_usd"] for s in self.ask(f"/api/runs/{run_id}")["sessions"]], [1.7e308] * 2)

    def test_a_damaged_project_hides_nobody(self):
        """AC4."""
        run_id = self.crashed(alias="api")
        with self.working("web") as (h, other, _):
            self.implement(h, other)
        whole = self.saved()
        for what, change in {"its record": "UPDATE projects SET record_json = '{\"canary\": 1}' WHERE alias = 'api'", "its claims": f"DELETE FROM claim_events WHERE run_id = '{run_id}'", "its sessions": f"UPDATE attempts SET number = 7 WHERE run_id = '{run_id}'", "its name": "UPDATE projects SET alias = 'canary' WHERE alias = 'api'",
                             "the end of a session is no JSON": f"UPDATE attempt_ends SET result_json = '{{canary' WHERE run_id = '{run_id}'", "it is something else": f"UPDATE attempt_ends SET result_json = '[\"canary\"]' WHERE run_id = '{run_id}'",
                             "what it used is a text": f"UPDATE attempt_ends SET result_json = replace(result_json, '2220', '\"canary\"') WHERE run_id = '{run_id}'", "how it ended is a text": f"UPDATE attempt_ends SET result_json = replace(result_json, '\"exit\": 0', '\"exit\": \"canary\"') WHERE run_id = '{run_id}'",
                             "one number of two is missing": f"UPDATE attempt_ends SET result_json = replace(result_json, '\"input_tokens\": 2220', '\"input_tokens\": null') WHERE run_id = '{run_id}'", "unknown, and there are numbers": f"UPDATE attempt_ends SET result_json = replace(result_json, '\"quality\": \"observed\"', '\"quality\": \"unknown\"') WHERE run_id = '{run_id}'",
                             "what it used is of another provider": f"UPDATE attempt_ends SET result_json = json_set(result_json, '$.usage', json('{json.dumps(providers.usage('codex', None, (1, 2)))}')) WHERE run_id = '{run_id}'",
                             "its record is no text": "UPDATE projects SET record_json = CAST(X'FF' AS TEXT) WHERE alias = 'api'", "a time that is no text": f"UPDATE attempts SET started_at = CAST(X'FF' AS TEXT) WHERE run_id = '{run_id}'", "its result is no text": f"UPDATE attempt_ends SET result_json = CAST(X'FF' AS TEXT) WHERE run_id = '{run_id}'",
                             "it took less than no time": f"UPDATE attempt_ends SET result_json = json_set(result_json, '$.duration_ms', -1) WHERE run_id = '{run_id}'", "it ended in another way": f"UPDATE attempt_ends SET outcome = 'canary' WHERE run_id = '{run_id}'", "it ended in no way": f"UPDATE attempt_ends SET outcome = '' WHERE run_id = '{run_id}'",
                             "what it was allowed is a text": f"UPDATE attempts SET tokens = '/home/canary' WHERE run_id = '{run_id}'", "its cents are no text": f"UPDATE attempts SET cents = CAST(X'63616E617279FF' AS TEXT) WHERE run_id = '{run_id}'", "more is said of what it used": f"UPDATE attempt_ends SET result_json = json_set(result_json, '$.usage.outcome', 'done', '$.outcome', '/home/canary') WHERE run_id = '{run_id}'",
                             "a time": f"UPDATE attempts SET started_at = 'canary' WHERE run_id = '{run_id}'", "a commit": f"UPDATE claims SET base_commit = '/home/canary' WHERE run_id = '{run_id}'", "a criterion": f"UPDATE claim_criteria SET criterion = 'canary' || seq WHERE run_id = '{run_id}'",
                             "what it was allowed": "UPDATE project_revisions SET record_json = replace(record_json, '\"max_attempts\": 3', '\"max_attempts\": \"canary\"')" + f" WHERE project_id = '{self.ids['api']}' AND revision = (SELECT revision FROM claims WHERE run_id = '{run_id}')",
                             "its row is gone": "DELETE FROM projects WHERE alias = 'api'"}.items():
            with self.subTest(what):
                self.restore(whole)
                with contextlib.closing(sqlite3.connect(self.db, isolation_level=None)) as c:
                    for name, in c.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'").fetchall():
                        c.execute(f"DROP TRIGGER {name}")
                    c.execute("PRAGMA ignore_check_constraints = ON")
                    c.execute(change)
                said = self.ask()
                self.assertEqual((said["projects"]["total"], said["projects"]["damaged"], [(a["project_id"], a["what"]) for a in said["attention"] if a["what"] == "damaged"]), (3, 1, [(self.ids["api"], "damaged")]))
                self.assertEqual({r["run_id"] for r in self.ask("/api/runs")["runs"]}, {other})
                self.assertEqual({p["alias"] for p in self.ask("/api/projects")["projects"] if not p["damaged"]}, {"tool", "web"})
                self.assertTrue(self.ask(f"/api/runs/{run_id}")["damaged"])
                self.assertEqual(self.ask("/api/usage")["damaged"], 1)
                self.assertEqual(self.ask(f"/api/runs/{other}")["sessions"][0]["outcome"], "done")
                self.assertNotIn("canary", repr([self.ask(w) for w in views.ANSWERS]))

    def test_how_it_ended_is_what_the_ledger_says(self):
        """Not what somebody wrote among the rest of its result."""
        run_id = self.crashed()
        self.tampered("UPDATE attempt_ends SET result_json = json_set(result_json, '$.outcome', '/home/canary', '$.recorded_at', 'canary')")
        r = self.ask(f"/api/runs/{run_id}")
        self.assertEqual((r["sessions"][0]["outcome"], r["sessions"][0]["recorded_at"]), ("done", stamp(START)))
        self.assertNotIn("canary", json.dumps(r))

    def test_checkpoints_that_do_not_add_up(self):
        run_id = self.crashed()
        self.tampered("UPDATE checkpoints SET ledger_commit = 'x'")
        r = self.ask(f"/api/runs/{run_id}")
        self.assertEqual((r["checkpoints"], r["damaged"], len(r["sessions"])), (None, False, 1))

    def test_a_text_in_a_checkpoint_goes_nowhere(self):
        """The contract leaves a few of its fields open, and somebody could have written in them."""
        run_id = self.crashed()
        self.tampered("UPDATE checkpoints SET record_json = replace(record_json, 'verify the work of attempt 1', 'look at /home/canary')")
        r = self.ask(f"/api/runs/{run_id}")
        self.assertEqual(len(r["checkpoints"]), 1)
        self.assertNotIn("canary", json.dumps(r))

    def test_a_budget_of_which_nothing_is_known(self):
        """AC9: not 0."""
        self.limit(budget={"claude": {"run": {"tokens": 9000}}})
        with self.working() as (h, run_id, _):
            self.assertEqual([tuple(b.values()) for b in self.ask(f"/api/runs/{run_id}")["budgets"]], [("run", "tokens", 9000, 0, 0, 0)])  # nothing was started: that is known
            self.implement(h, run_id, "exit 3")
        self.assertEqual([tuple(b.values()) for b in self.ask(f"/api/runs/{run_id}")["budgets"]], [("run", "tokens", 9000, None, 9000, 1)])

    def test_nothing_that_nobody_should_see(self):
        """AC3: not where a checkout is, not who worked, and no reason."""
        secret = "sk-ant-canary"
        with self.working() as (h, run_id, where):
            self.do(h, run_id, 1, self.says(claude(result=secret), WORK, f"echo {secret} > code/{secret}; echo {secret} >&2"))
            self.wrong = {"web": RuntimeError(f"{secret} at /home/canary")}
            self.next(h, run_id)
        with self.store() as s:
            s.record_doctor(s.get("api"), [f"{secret} is at /home/canary"])
            actor, = s.db.execute("SELECT actor FROM claims").fetchone()
        text = json.dumps([self.ask(w) for w in views.ANSWERS] + [self.ask(f"/api/runs/{run_id}")])
        for word in ("canary", str(self.tmp), "/private", "checkout_root", "actor\": \"" + actor, "reason\": \"synthetic", "holder", "pid\":"):
            self.assertNotIn(word, text)
        self.assertIn("greenlight-core", text)

    def test_what_cannot_be_asked(self):
        run_id = ids.new_run_id()
        for where, pairs in (("/api/runs", [("state", "open")]), ("/api/runs", [("state", "finished"), ("state", "blocked")]), ("/api/runs", [("limit", "0")]), ("/api/runs", [("limit", "1000")]), ("/api/runs", [("provider", "x")]), ("/api/runs", [("project", "web")]), ("/api/runs", [("project", "prj_' OR 1")]),
                             ("/api/runs", [("since", "yesterday")]), ("/api/events", [("after", "-1")]), ("/api/events", [("after", "1" * 30)]), ("/api/events", [("type", "effect.intent")]), ("/api/events", [("x", "1")]), ("/api/summary", [("state", "active")]), ("/api/usage", [("tz", "1e3")])):
            with self.subTest(where, pairs=pairs), self.assertRaises(views.Bad) as e:
                views.answer(self.db, VALIDATOR, where, pairs)
            self.assertNotIn("OR 1", str(e.exception))
        self.assertEqual({e["event"]["type"] for e in self.ask("/api/events", type=["registry.registered", "run.started"])["events"]}, {"registry.registered"})
        for where in ("/api/nothing", "/api/runs/", "/api/runs/x", "/api/runs/../x", f"/api/runs/{run_id}/x"):
            self.assertIsNone(views.answer(self.db, VALIDATOR, where, []))
        with self.assertRaises(views.Unknown) as e:
            self.ask(f"/api/runs/{run_id}")
        self.assertEqual(e.exception.head["journal"], self.ask()["journal"])  # whose nothing it is

    def test_data_that_was_made_up(self):
        """AC10: every answer says it, from the mark in the database and nothing else."""
        self.assertEqual({self.ask(w)["origin"] for w in views.ANSWERS}, {"real"})
        self.sql("INSERT INTO meta VALUES ('origin', 'synthetic')")
        self.assertEqual({self.ask(w)["origin"] for w in views.ANSWERS}, {"synthetic"})

    def test_whoever_reads_cannot_write(self):
        """AC6: SQLite refuses it, whatever is asked."""
        with contextlib.closing(registry.Reader(self.db, VALIDATOR)) as r, self.nothing():
            for change in ("DELETE FROM meta", "CREATE TABLE x (y)", "DROP TRIGGER events_no_update", "PRAGMA user_version = 3", "BEGIN IMMEDIATE", "VACUUM"):
                with self.subTest(change), self.assertRaisesRegex(sqlite3.OperationalError, "readonly|no such trigger"):  # some versions of SQLite forget what is there after the first refusal
                    r.db.execute(change)
            for do in (lambda: r.set_lifecycle("web", "BLOCKED", ["x"]), lambda: r.apply_config("web", self.shipped(), None), lambda: r.register(project("another"))):
                with self.assertRaisesRegex(sqlite3.OperationalError, "readonly"):
                    do()
            r.db.execute("PRAGMA query_only = OFF")
            with self.assertRaisesRegex(sqlite3.OperationalError, "readonly"):  # it is how it was opened
                r.db.execute("DELETE FROM meta")
        with self.assertRaises(registry.NotFound):
            registry.Reader(self.tmp / "none.db", VALIDATOR)
        (self.tmp / "link.db").symlink_to(self.db)
        with self.assertRaises(statefiles.StateError):
            registry.Reader(self.tmp / "link.db", VALIDATOR)


class Served(Looks):
    """A dashboard as a person starts it."""

    def setUp(self):
        super().setUp()
        self.home = self.db.parent
        self.env_ = {"PATH": "/usr/bin:/bin", "HOME": str(self.tmp), "TMPDIR": str(self.tmp), "GREENLIGHT_HOME": str(self.home), "GREENLIGHT_PYTHON": PYTHON}
        self.addCleanup(self.over_)

    def over_(self):
        for p in getattr(self, "servers", []):
            if p.poll() is None:
                p.kill()
            p.wait()
            p.stdout.close()
            p.stderr.close()

    def command(self, *args):
        p = subprocess.run([str(CLI), "dashboard", *args], env=self.env_, capture_output=True, text=True, timeout=30)
        return p.returncode, p.stdout, p.stderr

    def serve(self, port=0):
        p = subprocess.Popen([str(CLI), "dashboard", "start", "--port", str(port)], env=self.env_, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))  # whoever starts the tests can have it ignored
        self.servers = [*getattr(self, "servers", []), p]
        said = p.stdout.readline()
        self.assertRegex(said, r"^dashboard: http://127\.0\.0\.1:\d+/ ", p.stderr.read() if not said else "")
        self.port = int(re.search(r":(\d+)/", said)[1])
        return p

    def http(self, where="/api/summary", method="GET", body=None, **headers):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(c.close)
        c.putrequest(method, where, skip_host=True, skip_accept_encoding=True)
        for k, v in {"Host": f"127.0.0.1:{self.port}", **{k.replace("_", "-"): v for k, v in headers.items()}}.items():
            for one in v if isinstance(v, list) else [v] if v is not None else ():
                c.putheader(k, one)
        c.endheaders(body)
        r = c.getresponse()
        return r.status, dict(r.getheaders()), r.read() if "event-stream" not in r.getheader("Content-Type", "") or method == "HEAD" else r

    def listen(self, after=None, last=None, **q):
        """An open stream: a function that gives the next message, as {id, event, data}."""
        q = {**({} if after is None else {"after": after}), **q}
        status, _, r = self.http("/api/stream" + ("?" + "&".join(f"{k}={v}" for k, v in q.items()) if q else ""), **({} if last is None else {"Last_Event_ID": str(last)}))
        self.assertEqual(status, 200)

        def following():
            message = {}
            while line := r.readline().decode():
                if line == "\n" and "data" in message:
                    return {**message, "data": json.loads(message["data"])}
                name, _, value = line.rstrip("\n").partition(": ")
                if name in ("id", "event", "data"):
                    message[name] = value
            return None
        following.close = r.close
        return following

    def add(self, s, fact, alias="web"):
        with s.tx():
            return journal.append(s, "registry.updated", {"revision": 9, "lifecycle": "REGISTERED", "onboarding": "none", "configuration": None}, self.ids[alias], f"found-{zlib.crc32(fact.encode())}")["event_id"]


class Door(Served):
    """AC6: who gets an answer, and to what."""

    def test_only_on_this_computer(self):
        self.serve()
        said = subprocess.run(["/usr/sbin/lsof" if os.path.exists("/usr/sbin/lsof") else "lsof", "-nP", "-a", "-p", str(self.servers[0].pid), "-iTCP", "-sTCP:LISTEN", "-Fn"], capture_output=True, text=True).stdout if os.path.exists("/usr/sbin/lsof") else None
        if said is not None:
            self.assertEqual([line[1:] for line in said.splitlines() if line.startswith("n")], [f"127.0.0.1:{self.port}"])
        with contextlib.closing(socket.socket(socket.AF_INET, socket.SOCK_DGRAM)) as s, contextlib.suppress(OSError):  # the address that others see, if there is a network: nothing is sent
            s.connect(("192.0.2.1", 9))
            with contextlib.closing(socket.socket()) as c:
                c.settimeout(1)
                self.assertNotEqual(c.connect_ex((s.getsockname()[0], self.port)), 0)
        self.assertEqual(dashboard.ADDRESS, "127.0.0.1")
        self.assertNotIn("host", subprocess.run([str(CLI), "dashboard", "start", "--help"], env=self.env_, capture_output=True, text=True).stdout.lower())  # there is no way to say another

    def test_who_asks(self):
        self.serve()
        its = f"127.0.0.1:{self.port}"
        self.assertEqual(self.http()[0], 200)
        for headers, status in (({"Host": f"localhost:{self.port}"}, 200), ({"Host": its, "Origin": f"http://{its}"}, 200), ({"Host": its, "Sec_Fetch_Site": "same-origin"}, 200), ({"Host": its, "Sec_Fetch_Site": "none"}, 200),
                                ({"Host": "evil.example"}, 403), ({"Host": f"evil.example:{self.port}"}, 403), ({"Host": "127.0.0.1"}, 403), ({"Host": f"127.0.0.1.evil.example:{self.port}"}, 403), ({"Host": None}, 403), ({"Host": [its, "evil.example"]}, 403), ({"Host": [its, its]}, 403),
                                ({"Host": its, "Origin": "http://evil.example"}, 403), ({"Host": its, "Origin": "null"}, 403), ({"Host": its, "Origin": f"https://{its}"}, 403), ({"Host": its, "Sec_Fetch_Site": "cross-site"}, 403), ({"Host": its, "Sec_Fetch_Site": "same-site"}, 403)):
            for where in ("/api/summary", "/api/stream"):
                with self.subTest(where, headers=headers):
                    got, h, body = self.http(where, **headers)
                    self.assertEqual(got, status)
                    self.assertNotIn("Access-Control-Allow-Origin", h)
                    if got == 200:
                        self.assertNotEqual(body, b"")
                    else:
                        self.assertNotIn(b"evil", body)
                        self.assertNotIn(b"projects", body)
                    if hasattr(body, "close"):
                        body.close()
        self.assertEqual(self.http("/", Sec_Fetch_Site="cross-site", Sec_Fetch_Mode="navigate")[0], 200)  # a link to it can be anywhere: the page itself has nothing of anybody
        self.assertEqual(self.http("/", Host="evil.example")[0], 403)

    def test_it_takes_no_orders(self):
        self.serve()
        with self.nothing():
            for method in ("POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE", "CONNECT", "MERGE", "get"):
                for where in ("/", "/api/summary", "/api/runs", "/api/stream", "/api/dashboard/stop"):
                    with self.subTest(method, where=where):
                        status, h, body = self.http(where, method, body=b"{}", Content_Length="2")
                        self.assertIn((status, h.get("Allow")), ((405, "GET"), (501, None)))
                        self.assertEqual(list(json.loads(body)), ["error"])
        self.assertEqual(self.command("status")[0], 0)

    def test_what_every_answer_has(self):
        self.serve()
        for where, kind in (("/", "text/html; charset=utf-8"), ("/app.js", "text/javascript; charset=utf-8"), ("/app.css", "text/css; charset=utf-8"), ("/favicon.svg", "image/svg+xml"), ("/api/projects", "application/json"), ("/nothing", "application/json"), ("/api/runs?x=1", "application/json")):
            with self.subTest(where):
                status, h, body = self.http(where)
                self.assertEqual(h["Content-Type"], kind)
                self.assertEqual({k: h[k] for k in dashboard._HEADERS}, dashboard._HEADERS)
                self.assertNotRegex(h["Server"], "Python|[0-9]")
                self.assertEqual(h["Content-Length"], str(len(body)))
                status, headers, content = self.http(where, "HEAD")
                self.assertEqual((status, headers["Allow"], content), (405, "GET", b""))
                with contextlib.closing(socket.create_connection(("127.0.0.1", self.port), timeout=5)) as s:  # the headers and nothing after them: a client of Python would not say so
                    s.sendall(f"HEAD {where} HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\nConnection: close\r\n\r\n".encode())
                    got = b""
                    while more := s.recv(65536):
                        got += more
                self.assertEqual(got.partition(b"\r\n\r\n")[2], b"")
        self.assertIn("default-src 'none'", h["Content-Security-Policy"])
        self.assertNotRegex(h["Content-Security-Policy"], r"unsafe|\*|https?:")

    def test_no_file_but_its_own(self):
        """Nothing of what is asked becomes a path."""
        self.serve()
        (self.home / "secret.txt").write_text("canary")
        for where in ("/../secret.txt", "/..%2fsecret.txt", "/%2e%2e/secret.txt", "/index.html", "/app.js/", "/app.js%00", "/./app.js", f"/{self.home}/secret.txt", "/package.json", "/api", "/api/", "/API/summary", "http://evil.example/api/summary", "*", "/app.js;x", "/" + "a" * 5000):
            with self.subTest(where[:60]):
                status, _, body = self.http(where)
                self.assertEqual(status, 404)
                self.assertNotIn(b"canary", body)
        self.assertEqual(self.http("/" + "a" * 70000)[0], 414)
        self.assertEqual(self.http("/app.js?v=1")[0], 200)

    def test_what_goes_wrong_here(self):
        """Whoever asked is told, and nothing of it. The next one is answered."""
        self.serve()
        self.sql("ALTER TABLE claims RENAME TO away")
        status, _, body = self.http()
        self.assertEqual((status, list(json.loads(body))), (503, ["error"]))
        self.assertNotIn(b"claims", body)
        self.sql("ALTER TABLE away RENAME TO claims")
        self.assertEqual(self.http()[0], 200)
        run_id = ids.new_run_id()
        status, _, body = self.http(f"/api/runs/{run_id}")
        self.assertEqual((status, {**json.loads(body), "now": None}), (404, {**views.head(None), **{k: self.ask()[k] for k in ("journal", "last_event_id")}, "now": None, "error": "no such run"}))

    def test_a_journal_without_a_name(self):
        """While it runs, too: it is told to come back, and not to begin anew again and again."""
        self.serve()
        self.sql("UPDATE meta SET value = CAST(X'FF' AS TEXT) WHERE key = 'journal_id'")
        for where in ("/api/summary", "/api/stream", "/api/stream?after=3"):
            status, h, body = self.http(where)
            self.assertEqual((status, h["Retry-After"], list(json.loads(body))), (503, "2", ["error"]))
        with self.store():  # any command that writes gives it a new one
            pass
        self.assertEqual(self.http()[0], 200)

    def test_a_request_that_is_none(self):
        self.serve()
        for text in (b"\r\n\r\n", b"GET\r\n\r\n", b"GET / HTTP/9.9\r\n\r\n", b"\x16\x03\x01\x02\x00", b"GET / HTTP/1.1\r\nHost: x\r\n" + b"A: b\r\n" * 200 + b"\r\n", b"GET <script> x\r\n\r\n"):
            with self.subTest(text[:20]), contextlib.closing(socket.create_connection(("127.0.0.1", self.port), timeout=5)) as s:
                s.sendall(text)
                s.shutdown(socket.SHUT_WR)
                got = b""
                with contextlib.suppress(ConnectionError):
                    while part := s.recv(4096):
                        got += part
                self.assertNotIn(b"script>", got)
                self.assertNotIn(b"Traceback", got)
        self.assertEqual(self.http()[0], 200)

    def test_nothing_changes_whatever_is_asked(self):
        """AC6: every question there is, and no row of any table is another one."""
        run_id = self.claimed()
        self.serve()
        whole = self.rows()
        for where in (*views.ANSWERS, f"/api/runs/{run_id}", "/api/runs?state=active", "/api/events?limit=5&before=4", "/", "/api/stream"):
            status, _, body = self.http(where)
            self.assertEqual(status, 200, where)
            if hasattr(body, "close"):
                body.close()
        self.assertEqual(self.rows(), whole)
        self.assertEqual(self.command("stop")[0], 0)
        self.assertEqual(self.rows(), whole)
        self.assertEqual((self.home / "dashboard.lock").read_text(), "")
        self.assertEqual({p.name for p in self.home.iterdir()} - {"dashboard.lock"}, {p for p in ("greenlight.db", "greenlight.db.init.lock", "greenlight.db-wal", "greenlight.db-shm", *(f"{k}-{self.ids['web']}.lock" for k in ("lease", "project"))) if (self.home / p).exists()})
        self.assertEqual((self.home / "dashboard.lock").stat().st_mode & 0o777, 0o600)

    def test_a_registry_that_cannot_be_read(self):
        self.serve()
        os.rename(self.db, self.tmp / "away")
        self.db.symlink_to(self.tmp / "away")
        status, h, body = self.http()
        self.assertEqual((status, h["Retry-After"]), (503, "2"))
        self.assertNotIn(str(self.tmp).encode(), body)
        self.db.unlink()
        for name in ("greenlight.db-wal", "greenlight.db-shm"):
            with contextlib.suppress(FileNotFoundError):
                (self.home / name).unlink()
        self.assertEqual(json.loads(self.http()[2])["journal"], None)  # there is none now


class Command(Served):
    def test_start_status_and_stop(self):
        self.assertEqual(self.command("status"), (1, "dashboard: not running\n", ""))
        self.assertEqual(self.command("stop"), (0, "dashboard: not running\n", ""))
        p = self.serve()
        url = f"http://127.0.0.1:{self.port}/"
        self.assertEqual(self.command("status"), (0, f"dashboard: {url}\n", ""))
        self.assertEqual(json.loads(self.command("status", "--json")[1]), {"running": True, "url": url})
        code, out, err = self.command("start")
        self.assertEqual((code, out), (1, ""))
        self.assertIn(f"is running at {url}", err)
        events = self.listen()
        self.assertEqual(events()["event"], "hello")
        self.assertEqual(self.command("stop"), (0, "dashboard: stopped\n", ""))  # also with somebody who listens
        self.assertEqual((p.wait(10), p.stdout.read().splitlines()[-1], p.stderr.read()), (0, "dashboard: stopped", ""))
        self.assertIsNone(events())
        self.assertEqual(self.command("status")[0], 1)
        self.assertEqual([f.name for f in self.home.glob("dashboard.*")], ["dashboard.lock"])
        self.serve()  # and again

    def test_ctrl_c_and_a_death(self):
        p = self.serve()
        p.send_signal(signal.SIGINT)
        self.assertEqual((p.wait(10), p.stderr.read()), (0, ""))
        p = self.serve()
        p.kill()
        p.wait()
        self.assertEqual(self.command("status")[0], 1)  # the kernel let go of its lock
        (self.home / "dashboard.stop").touch(0o600)  # somebody asked, and nobody was there
        self.serve()
        time.sleep(3 * dashboard.LOOK)
        self.assertEqual(self.http()[0], 200)

    def test_a_port_that_is_taken(self):
        with contextlib.closing(socket.socket()) as s:
            s.bind(("127.0.0.1", 0))
            s.listen()
            code, _, err = self.command("start", "--port", str(s.getsockname()[1]))
        self.assertEqual(code, 1)
        self.assertIn("choose one with --port", err)
        self.assertEqual(self.command("status")[0], 1)
        for port in ("80", "x", "-1", "70000", "01"):
            self.assertEqual(self.command("start", "--port", port)[0], 2)

    def test_files_that_are_not_its_own(self):
        for name in ("dashboard.lock", "dashboard.stop"):
            with self.subTest(name):
                (self.tmp / "theirs").write_text("mine")
                (self.home / name).symlink_to(self.tmp / "theirs")
                if name == "dashboard.lock":
                    for args in (("start",), ("stop",), ("status",)):
                        self.assertEqual(self.command(*args)[0], 2)
                else:
                    self.serve()  # it takes the link away, and not what it leads to
                    self.assertEqual(self.command("stop")[0], 0)
                self.assertEqual((self.tmp / "theirs").read_text(), "mine")
                (self.home / name).unlink(missing_ok=True)

    def test_a_registry_of_an_earlier_version(self):
        """AC6: to start it writes nothing either. It says what to do."""
        self.sql("DELETE FROM meta WHERE key = 'journal_id'")
        self.sql("DROP INDEX events_by_run")
        before = self.rows()
        code, _, err = self.command("start", "--port", "0")
        self.assertEqual((code, self.rows()), (1, before))
        self.assertIn("greenlight projects list", err)
        self.assertEqual(self.command("status")[0], 1)
        subprocess.run([str(CLI), "projects", "list"], env=self.env_, capture_output=True, check=True)
        self.serve()

    def test_before_there_is_a_registry(self):
        """The page is open before the first project is registered, and hears of it."""
        self.env_["GREENLIGHT_HOME"] = str(self.tmp / "new" / "home")
        self.serve()
        said = json.loads(self.http()[2])
        self.assertEqual((said["journal"], said["projects"]["total"]), (None, 0))
        events = self.listen()
        self.assertEqual(events()["data"]["journal"], None)
        with contextlib.closing(registry.Store(self.tmp / "new" / "home" / "greenlight.db", VALIDATOR)) as s:
            s.register(self.record("web"))
        self.assertIsNone(events())  # another journal: it has to come back
        hello = self.listen()()
        self.assertEqual((hello["data"]["last_event_id"], json.loads(self.http()[2])["projects"]["total"]), (1, 1))


class Stream(Served):
    """AC7."""

    def test_as_it_happens(self):
        self.serve()
        events, last = self.listen(), len(self.ask("/api/events")["events"])
        self.assertEqual({k: v for k, v in events()["data"].items() if k in ("origin", "last_event_id", "reset")}, {"origin": "real", "last_event_id": last, "reset": False})
        began = time.monotonic()
        run_id = self.claimed()
        got = [events() for _ in range(3)]
        self.assertEqual({e["data"]["origin"] for e in got}, {"real"})
        self.assertLess(time.monotonic() - began, 5)
        self.assertEqual([(int(e["id"]), e["event"], e["data"]["event"]["type"], e["data"]["event"]["run_id"]) for e in got], [(last + n, "journal", kind, run_id) for n, kind in enumerate(("run.started", "lease.acquired", "phase.transition"), 1)])

    def test_nothing_lost_and_nothing_twice(self):
        """While somebody writes all the time, the connection is lost again and again, and the server is started anew."""
        self.serve()
        with self.store() as s:
            first = self.add(s, "first")
        which = self.ask()["journal"]
        done = threading.Event()

        def write():
            with self.store() as s:
                for n in range(400):
                    self.add(s, f"n{n}", ALIASES[n % 3])
                    time.sleep(0.002)
            done.set()
        writer = threading.Thread(target=write)
        writer.start()
        got, cursor, rounds = [], first, 0
        while len(got) < 400:
            rounds += 1
            self.assertLess(rounds, 200)
            events = self.listen(after=first, last=cursor, journal=which)  # as a browser does it: the address stays, and the header goes on
            self.assertEqual((hello := events())["data"]["reset"], False, hello)
            for _ in range(7 + 13 * (rounds % 5)):
                e = events()
                got.append(int(e["id"]))
                cursor = got[-1]
                if len(got) == 400:
                    break
            events.close()
            if rounds == 5:
                self.servers[-1].kill()
                self.servers[-1].wait()
                self.serve(self.port)
        writer.join()
        self.assertTrue(done.is_set())
        self.assertEqual(got, list(range(first + 1, first + 401)))
        self.assertGreater(rounds, 5)

    def test_lost_before_the_first_event(self):
        """AC7: a browser that never got an event has a cursor all the same, from the first message."""
        self.serve()
        hello = self.listen()()
        with self.store() as s:
            missed = self.add(s, "missed")
        which = hello["data"]["journal"]
        self.assertEqual((int(hello["id"]), int((again := self.listen(last=hello["id"], journal=which))()["id"]), int(again()["id"])), (missed - 1, missed - 1, missed))
        self.assertTrue(self.listen(last=hello["id"])()["data"]["reset"])  # a number alone could be of any journal

    def test_a_long_absence(self):
        """More than one look can bring."""
        with self.store() as s:
            for n in range(2 * dashboard.PAGE + 5):
                self.add(s, f"n{n}")
        self.serve()
        events = self.listen(after=0)
        last = events()["data"]["last_event_id"]
        self.assertEqual([int(events()["id"]) for _ in range(last)], list(range(1, last + 1)))

    def test_a_cursor_of_another_journal(self):
        """It would go on in the middle of something else, and show it next to what is there already."""
        self.serve()
        which, last = self.ask()["journal"], self.ask()["last_event_id"]
        for q, reset in (({"after": 2, "journal": which}, False), ({"after": 2, "journal": "0" * 32}, True), ({"after": last + 1, "journal": which}, None), ({"last": 999, "journal": which}, True), ({"last": 2}, True), ({"after": 2}, True), ({"last": 0}, True), ({"last": 0, "journal": which}, False), ({"last": 1, "after": 999, "journal": which}, False), ({"after": 0}, False)):
            with self.subTest(q):
                if reset is None:  # the first that there is not
                    q, reset = {**q, "after": last + 1}, True
                events = self.listen(**q)
                self.assertEqual(events()["data"]["reset"], reset)
                if reset:
                    with self.store() as s:
                        last = self.add(s, f"x{last}")
                    self.assertEqual(int(events()["id"]), last)  # and what follows begins now
                else:
                    self.assertEqual(int(events()["id"]), q.get("last", q.get("after")) + 1)
                events.close()
        self.sql("DROP TRIGGER events_no_delete")
        self.sql("DELETE FROM events WHERE event_id = 3")
        events = self.listen(after=3, journal=which)
        self.assertTrue(events()["data"]["reset"])  # one that is not there is nobody's cursor
        events.close()
        events = self.listen(after=last, journal=which)
        events()
        self.sql("UPDATE meta SET value = ? WHERE key = 'journal_id'", "1" * 32)  # as if another registry had taken its place
        self.assertIsNone(events())

    def test_a_registry_that_goes_away_meanwhile(self):
        """An answer that began ends there, and nothing of another one is in it. The next one says what is wrong."""
        self.serve()
        for what, (breaks, mends) in {"no name": (lambda: self.sql("UPDATE meta SET value = 'x' WHERE key = 'journal_id'"), lambda: registry.Store(self.db, VALIDATOR).close()), "no table": (lambda: self.sql("ALTER TABLE events RENAME TO away"), lambda: self.sql("ALTER TABLE away RENAME TO events"))}.items():
            with self.subTest(what), contextlib.closing(socket.create_connection(("127.0.0.1", self.port), timeout=10)) as s:
                s.sendall(f"GET /api/stream HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n\r\n".encode())
                got = b""
                while b"event: hello" not in got:
                    self.assertTrue(more := s.recv(65536), got)
                    got += more
                breaks()
                while more := s.recv(65536):
                    got += more
                self.assertEqual((got.count(b"HTTP/1.1"), b"error" in got), (1, False))
                self.assertEqual([self.http("/api/stream", method)[0] for method in ("GET", "HEAD")], [503, 405])
                mends()
                self.assertEqual(self.http("/api/summary")[0], 200)
                with contextlib.closing(self.listen()) as stream:
                    self.assertEqual(stream()["event"], "hello")

    def test_of_one_project(self):
        self.serve()
        events = self.listen(project=self.ids["api"])
        events()
        with self.store() as s:
            self.add(s, "a", "web")
            mine = self.add(s, "b", "api")
        self.assertEqual(int(events()["id"]), mine)

    def test_an_event_that_is_damaged(self):
        n = self.last_()
        self.serve()
        self.sql("DROP TRIGGER events_no_update")
        self.sql("UPDATE events SET record_json = '{\"canary\": 1}' WHERE event_id = ?", n - 1)
        events = self.listen(after=n - 2, journal=self.ask()["journal"])
        events()
        self.assertEqual(events()["data"], {"origin": "real", "event_id": n - 1, "project_id": None, "event": None})
        self.assertIsNotNone(events()["data"]["event"])

    def last_(self):
        return self.sql("SELECT max(event_id) FROM events")[0][0]

    def test_not_more_than_it_can_hold(self):
        self.serve()
        open_ = [self.listen() for _ in range(dashboard.STREAMS)]
        for e in open_:
            e()
        status, h, _ = self.http("/api/stream")
        self.assertEqual((status, h["Retry-After"]), (503, "5"))
        self.assertEqual(self.http()[0], 200)  # and everything else goes on
        for e in open_:  # and whoever goes away leaves their place at once, also when nothing happens
            e.close()
        self.assertLess(3 * dashboard.LOOK, dashboard.ALIVE)
        time.sleep(3 * dashboard.LOOK)
        for _ in range(3):
            again = [self.listen() for _ in range(dashboard.STREAMS)]
            for e in again:
                self.assertEqual(e()["event"], "hello")
                e.close()
            time.sleep(3 * dashboard.LOOK)
        self.assertEqual(self.http("/api/stream", "HEAD")[0], 405)
        with contextlib.closing(self.listen()) as stream:
            self.assertEqual(stream()["event"], "hello")

    def test_a_cursor_that_is_none(self):
        self.serve()
        for last in ("x", "-1", "1 ", "1.5", "9" * 30):
            self.assertEqual(self.http("/api/stream", Last_Event_ID=last)[0], 400, last)
        for q in ("after=x", "journal=1", "limit=1", "after=1&after=2"):
            self.assertEqual(self.http(f"/api/stream?{q}")[0], 400)

    def test_nobody_waits_for_whoever_listens(self):
        """A stream keeps no lock and no old moment of the database while it waits: the core writes, and SQLite tidies up."""
        self.serve()
        listens = [self.listen(after=0) for _ in range(4)]
        for e in listens:
            e()
        time.sleep(2 * dashboard.LOOK)
        with contextlib.closing(sqlite3.connect(self.db, timeout=0, isolation_level=None)) as c:
            for _ in range(20):
                c.execute("BEGIN IMMEDIATE")
                c.execute("INSERT OR REPLACE INTO meta VALUES ('x', 'y')")
                c.execute("COMMIT")
            deadline = time.monotonic() + 5
            while (busy := c.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]) and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertEqual(busy, 0)


class Page(unittest.TestCase):
    """What is given to the browser."""
    UI = {p.name: p.read_text(encoding="utf-8") for p in (ROOT / "dashboard" / "ui").iterdir()}

    def test_nothing_from_anywhere_else(self):
        """AC6: the files are these four, and none of them asks another computer, or makes a page out of a text."""
        self.assertEqual(set(self.UI), {name for name, _ in dashboard.FILES.values()})
        for name, text in self.UI.items():
            with self.subTest(name):
                self.assertEqual(set(re.findall(r"(?:https?:)?//[\w.-]+\.\w+", re.sub(r"http://www\.w3\.org/2000/svg", "", text))), set())
        self.assertNotRegex(self.UI["index.html"], r"(?i)<script(?![^>]* src=)|\son\w+=|<style|\sstyle=|javascript:")
        self.assertNotRegex(self.UI["app.js"], r"innerHTML|outerHTML|insertAdjacentHTML|document\.write|\beval\(|new Function|DOMParser|\.style\b\s*=|setAttribute\(.style|import\(|XMLHttpRequest|sendBeacon|WebSocket|method:")


del Runs, Host, policy, cli  # what this is made of runs in its own module
if __name__ == "__main__":
    unittest.main()
