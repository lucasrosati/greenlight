"""C4: tickets with their pull requests, reviews, what was used for which of the two, and evidence that says when it does not count (#89; docs/dashboard.md).

The views are asked directly. What they show comes from real operations of the core on synthetic projects, with the simulated reviewer of test_review.
"""
import contextlib
import json
import sqlite3
import unittest
import unittest.mock

from greenlight_core import attempts, journal, opinions, policy, review, sightings, verification, views, worktrees
from test_checkpoints import COMMIT, WORK
from test_dashboard import Looks
from test_leases import START, stamp
from test_review import FAIL, PASS, SECRET, TICKET, Reviewing, answer, finding
from test_verification import check, sh

ISSUE = {"kind": "issue", "number": 12, "issue": 12, "state": "open", "checks": None, "commit": None}
WHERE = ("/api/summary", "/api/projects", "/api/tickets", "/api/runs", "/api/reviews", "/api/events", "/api/usage")
NOBODY = {"sessions": 0, "open": 0, "tokens_unknown": 0, "cost_unknown": 0, "input_tokens": None, "output_tokens": None, "cost_usd": None, "cost_quality": "unknown"}


class Center(Reviewing, Looks):
    def seen(self, alias="web", **what):
        with self.store() as s:
            sightings.seen(s, alias, {**ISSUE, **what})

    def pull(self, commit, alias="web", number=40, **what):
        self.seen(alias, **{"kind": "pull", "number": number, "state": "open", "checks": "pass", "commit": commit, **what})

    def of(self, run_id):
        return self.ask(f"/api/runs/{run_id}")

    def ticket(self, **q):
        out, = self.ask("/api/tickets", **q)["tickets"]
        return out

    def everything(self, *runs, **q):
        return json.dumps([self.ask(w, **q) for w in WHERE] + [self.of(r) for r in runs])


class Reviews(Center):
    """AC3, AC10."""

    def test_a_review_and_what_it_depends_on(self):
        with self.verified() as (h, run_id, _, head):
            self.answers(answer(PASS, finding("medium"), finding("low", None, None)))
            r = self.review(h, run_id)
            its, = self.ask("/api/reviews")["reviews"]
            m = r["manifest"]
            self.assertEqual(its, {"project_id": self.ids["web"], "alias": "web", "run_id": run_id, "issue": 12, "seq": 1, "number": 1, "provider": "codex", "started_at": stamp(START), "asked": True, "status": "pass", "said": PASS, "reason": "", "alarm": False,
                                   "found": {"critical": 0, "high": 0, "medium": 1, "low": 1}, "duration_ms": r["end"]["duration_ms"], "recorded_at": stamp(START), "usage": r["end"]["usage"], "counts": True, "evidence": "there",
                                   "provenance": {"base": m["base_sha"], "head": head, "manifest": r["manifest_hash"], "verification_manifest": m["verification"]["manifest"], "ticket": policy.digest(TICKET), "ticket_approval": m["ticket"]["approval"], "project_approval": m["project_approval"],
                                                  "configuration": m["configuration"]["effective_config_hash"], "policy": m["configuration"]["policy_hash"], "skills": m["skills"]["manifest"], "program": m["reviewer"]["program"], "environment": m["reviewer"]["environment"], "arguments": m["reviewer"]["arguments"],
                                                  "verification": 1, "attempt": 1, "rules": opinions.RULES}})
            shown, = self.of(run_id)["reviews"]
            self.assertEqual({k: v for k, v in shown.items() if k != "findings"}, its)

    def test_no_finding_of_a_real_project(self):
        """Whoever asks, and whatever for. The counts are there, and the text is where it was."""
        with self.verified() as (h, run_id, _, _):
            self.answers(answer(FAIL, finding("high", title=f"{SECRET} title", scenario=f"{SECRET} scenario", recommendation=f"{SECRET} do"), finding("low", title="<img src=x>")))
            r = self.review(h, run_id)
            self.assertEqual(len(review.findings(h.store, h.run(run_id), r)), 2)
            said = self.of(run_id)
            self.assertEqual((said["origin"], said["findings_shown"], said["reviews"][0]["findings"], said["reviews"][0]["found"]), ("real", False, None, {"critical": 0, "high": 1, "medium": 0, "low": 1}))
            for word in (SECRET, "<img", "Somebody reads it", "Give it another one", "code/a.txt"):
                self.assertNotIn(word, self.everything(run_id))
            for mark in ("real", "Synthetic", "synthetic "):  # nothing but the mark that the demo makes
                self.sql("INSERT OR REPLACE INTO meta VALUES ('origin', ?)", mark)
                self.assertNotIn(SECRET, self.everything(run_id), mark)
            self.sql("INSERT OR REPLACE INTO meta VALUES ('origin', 'synthetic')")
            said = self.of(run_id)
            self.assertEqual((said["findings_shown"], [f["title"] for f in said["reviews"][0]["findings"]]), (True, [f"{SECRET} title", "<img src=x>"]))
            self.assertNotIn(SECRET, self.everything())  # and only with the run that it is of
            kept, = [p for p in self.evidence(run_id).iterdir() if b"review-result" in p.read_bytes()]
            kept.write_bytes(kept.read_bytes().replace(b"title", b"TITLE"))
            its, = self.of(run_id)["reviews"]
            self.assertEqual((its["findings"], its["evidence"], its["status"]), (None, "gone", "fail"))

    def test_nobody_was_asked(self):
        """That is known: no session, and nothing used."""
        with self.verified() as (h, run_id, _, _), unittest.mock.patch.object(worktrees, "LOOKED", 1):
            self.review(h, run_id)
            its, = self.ask("/api/reviews")["reviews"]
            self.assertEqual((its["asked"], its["status"], its["reason"]), (False, "inconclusive", worktrees.LARGE))
            used = self.ask("/api/usage")
            self.assertEqual(({k: used["roles"][1][k] for k in NOBODY}, used["total"]["sessions"], self.of(run_id)["review_usage"]), (NOBODY, 1, NOBODY))

    def test_filters(self):
        with self.verified() as (h, run_id, _, _):
            self.answers("x")
            self.review(h, run_id)
            self.clock += 60
            self.answers(answer())
            self.review(h, run_id, 2)
        for q, expected in (({}, [2, 1]), ({"verdict": "pass"}, [2]), ({"verdict": "inconclusive"}, [1]), ({"verdict": "fail"}, []), ({"verdict": "open"}, []), ({"provider": "codex"}, [2, 1]), ({"provider": "claude"}, []), ({"ticket": 12}, [2, 1]), ({"ticket": 13}, []), ({"until": stamp(START + 30)}, [1]), ({"since": stamp(START + 30)}, [2]),
                            ({"project": self.ids["web"]}, [2, 1]), ({"project": self.ids["api"]}, []), ({"limit": 1}, [2])):
            with self.subTest(q):
                self.assertEqual([r["number"] for r in self.ask("/api/reviews", **q)["reviews"]], expected)
        first = self.ask("/api/reviews", limit=1)
        rest = self.ask("/api/reviews", limit=1, before=first["next"])
        self.assertEqual((first["total"], [r["number"] for r in rest["reviews"]], rest["next"]), (2, [1], None))

    def test_one_that_does_not_add_up(self):
        """It is said, its numbers are in no sum, and everything else is there."""
        with self.verified() as (h, run_id, _, _):
            self.review(h, run_id)
        whole = self.saved()
        for what, statement in {"its verdict": "UPDATE review_ends SET status = 'fail'", "its time": "UPDATE reviews SET started_at = 'canary'", "the end of it": "UPDATE review_ends SET recorded_at = 'canary'", "a budget": "UPDATE reviews SET tokens = 'canary'", "what was asked": "UPDATE reviews SET asked_json = '[\"canary\"]'", "a text of it": "UPDATE reviews SET asked_json = json_set(asked_json, '$.text', 'canary')",
                                "what it used": "UPDATE review_ends SET result_json = json_set(result_json, '$.usage.model', 'canary')", "how long": "UPDATE review_ends SET result_json = json_set(result_json, '$.duration_ms', -1)", "a manifest": "UPDATE reviews SET manifest_json = '{}'", "no text": "UPDATE review_ends SET result_json = CAST(X'FF' AS TEXT)"}.items():
            with self.subTest(what):
                self.restore(whole)
                for t in ("reviews", "review_ends"):
                    self.sql(f"DROP TRIGGER {t}_no_update")
                self.sql(statement)
                said, used = self.of(run_id), self.ask("/api/usage")
                self.assertEqual((said["damaged"], said["reviews"], said["review_usage"], said["review_budgets"], len(said["sessions"]), said["verifications"][0]["status"]), (False, None, None, None, 1, "pass"))
                self.assertEqual((used["damaged"], used["total"]["sessions"], self.ask()["uncounted"], self.ask("/api/reviews")["damaged"], self.ask("/api/reviews")["reviews"]), (1, 1, 1, 1, []))
                t = self.ticket()
                self.assertEqual((t["review"], t["review_damaged"], t["run"]["run_id"]), (None, True, run_id))
                self.assertNotIn("canary", self.everything(run_id))

    def test_one_that_is_open_or_that_nobody_was_asked_for(self):
        """There is no end that could give it away, or an end that says something else."""
        with self.verified() as (h, run_id, _, _):
            with unittest.mock.patch.object(attempts, "_supervise", side_effect=KeyboardInterrupt), unittest.mock.patch.object(review, "settle"), contextlib.suppress(KeyboardInterrupt):
                self.review(h, run_id)
            r, = review.of(h.store.db, run_id)
            self.assertEqual(self.of(run_id)["reviews"][0]["status"], None)
        for t in ("reviews", "review_ends"):
            self.sql(f"DROP TRIGGER {t}_no_update")
        m = json.loads(json.dumps(r["manifest"]))
        m["reviewer"]["provider"] = "/home/canary"
        self.sql("UPDATE reviews SET provider = '/home/canary', manifest_json = ?, manifest_hash = ?", json.dumps(m), policy.digest(m))
        self.assertIsNone(self.of(run_id)["reviews"])
        self.assertNotIn("canary", self.everything(run_id))

    def test_what_was_asked_goes_with_the_end(self):
        with self.verified() as (h, run_id, _, _):
            self.review(h, run_id)
        self.sql("DROP TRIGGER reviews_no_update")
        self.sql("UPDATE reviews SET asked_json = json_set(asked_json, '$.text', NULL)")
        self.assertEqual((self.of(run_id)["reviews"], self.ask("/api/usage")["damaged"]), (None, 1))  # its numbers are not left out without a word

    def test_nobody_was_asked_and_nobody_was_there_at_the_end(self):
        with self.verified() as (h, run_id, _, _), unittest.mock.patch.object(worktrees, "LOOKED", 1):
            with unittest.mock.patch.object(review, "_end", side_effect=KeyboardInterrupt), unittest.mock.patch.object(review, "settle"), contextlib.suppress(KeyboardInterrupt):
                self.review(h, run_id)
            review.settle(h, run_id)
            its, = self.of(run_id)["reviews"]
            self.assertEqual((its["asked"], its["reason"], self.ask("/api/usage")["roles"][1]["sessions"]), (False, verification.GONE, 0))
        self.sql("DROP TRIGGER review_ends_no_update")
        whole = self.saved()
        for change in ("'$.found.high', 1", "'$.alarm', json('true')", "'$.duration_ms', 5", "'$.said', 'PASS'"):  # whoever was not asked said nothing
            with self.subTest(change):
                self.restore(whole)
                self.sql(f"UPDATE review_ends SET result_json = json_set(result_json, {change})")
                self.assertIsNone(self.of(run_id)["reviews"])

    def test_what_was_so_when_it_was_claimed(self):
        """A run goes by an older revision of its project, and nobody looks at that one when the project is read."""
        with self.verified() as (h, run_id, _, _):
            self.review(h, run_id)
        self.configure(check(), check("more"))  # so the revision of the claim is an older one
        self.seen()
        self.sql("DROP TRIGGER project_revisions_no_update")
        for agent in ("implementer", "reviewer"):
            self.sql("UPDATE project_revisions SET record_json = json_set(record_json, ?, '/home/canary') WHERE project_id = ? AND revision = (SELECT revision FROM claims)", f"$.agents.{agent}", self.ids["web"])
            with self.subTest(agent):
                self.assertNotIn("canary", self.everything(run_id))
                self.assertTrue(self.of(run_id)["damaged"])
        t = self.ticket()
        self.assertEqual((t["runs"], t["run"], t["seen"]["state"], t["seen"]["before"], t["verification_damaged"], t["review_damaged"], self.ask("/api/tickets", state="none")["tickets"]), (None, None, "open", None, True, True, []))  # and not that there was none
        for agents in ("{}", '{"implementer": "claude"}', '{"reviewer": "codex"}', '[]'):
            self.sql("UPDATE project_revisions SET record_json = json_set(record_json, '$.agents', json(?)) WHERE project_id = ? AND revision = (SELECT revision FROM claims)", agents, self.ids["web"])
            with self.subTest(agents):
                self.assertEqual({p["alias"]: p["damaged"] for p in self.ask("/api/projects")["projects"]}, {"api": False, "tool": False, "web": True})
                self.everything(run_id)

    def test_a_run_whose_id_is_none(self):
        """Its ledger agrees with itself, and what it agrees on is a text."""
        run_id = self.crashed()
        with contextlib.closing(sqlite3.connect(self.db, isolation_level=None)) as c:
            for name, in c.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'").fetchall():
                c.execute(f"DROP TRIGGER {name}")
            c.execute("PRAGMA foreign_keys = OFF")
            for table, in c.execute("SELECT m.name FROM sqlite_master m WHERE m.type = 'table' AND EXISTS (SELECT 1 FROM pragma_table_info(m.name) WHERE name = 'run_id')").fetchall():
                c.execute(f"UPDATE {table} SET run_id = '/home/canary' WHERE run_id = ?", (run_id,))
        self.assertNotIn("canary", self.everything())

    def test_an_id_that_is_none(self):
        self.sql("INSERT INTO project_revisions SELECT '/home/canary', revision, record_json, actor, reason, recorded_at FROM project_revisions LIMIT 1")
        self.assertNotIn("canary", self.everything())
        self.assertEqual([(p["project_id"], p["damaged"]) for p in self.ask("/api/projects")["projects"] if p["damaged"]], [(None, True)])
        for its in ("X'2F63616E617279FF'", "'web'", "'/home/canary/2'"):  # not even a text, and the alias of another one
            self.sql(f"INSERT INTO project_revisions SELECT {its}, revision, record_json, actor, reason, recorded_at FROM project_revisions WHERE project_id = ? LIMIT 1", self.ids["web"])
        self.assertNotIn("canary", self.everything())
        self.assertEqual([(p["alias"], p["damaged"]) for p in self.ask("/api/projects")["projects"]], [("api", False), ("tool", False), ("web", False)] + [(None, True)] * 4)

    def test_a_verification_without_a_commit(self):
        """Its digest is right. It stops nobody else from being shown."""
        with self.implemented(check()) as (h, run_id, _):
            with unittest.mock.patch.object(verification, "_check", side_effect=KeyboardInterrupt), unittest.mock.patch.object(verification, "settle"), contextlib.suppress(KeyboardInterrupt):
                self.verify(h, run_id)
            v, = verification.of(h.store.db, run_id)
        self.seen("api", number=9, issue=9)
        self.sql("DROP TRIGGER verifications_no_update")
        for change in (lambda m: m.pop("head_sha"), lambda m: m.update(head_sha="/home/canary"), lambda m: m.update(head_sha=["canary"])):
            m = json.loads(json.dumps(v["manifest"]))
            change(m)
            self.sql("UPDATE verifications SET manifest_json = ?, manifest_hash = ?", json.dumps(m), policy.digest(m))
            said = self.ask("/api/tickets")
            self.assertEqual({t["issue"]: t["verification_damaged"] for t in said["tickets"]}, {9: False, 12: True})
            self.assertIsNone(self.of(run_id)["verifications"])
            self.assertNotIn("canary", self.everything(run_id))

    def test_a_day_that_there_is_not(self):
        """It has the form of a time. It stops nobody else from being shown."""
        with self.verified() as (h, run_id, _, _):
            self.review(h, run_id)
        self.seen("api")
        whole = self.saved()
        for table, column in (("events", "recorded_at"), ("reviews", "started_at"), ("review_ends", "recorded_at"), ("attempts", "started_at"), ("attempt_ends", "recorded_at"), ("sightings", "seen_at"), ("verifications", "started_at")):
            with self.subTest(table):
                self.restore(whole)
                self.sql(f"DROP TRIGGER {table}_no_update")
                self.sql(f"UPDATE {table} SET {column} = '2026-02-31T12:00:00Z'")
                self.assertNotIn("2026-02-31", self.everything(run_id))

    def test_a_text_anywhere_in_a_run(self):
        """Every value of the answer about a run is one that the core writes. A list in the place of a word stops nobody else from being shown."""
        with self.verified() as (h, run_id, _, head):
            self.review(h, run_id)
        self.pull(head)
        self.seen("api", number=9, issue=9)
        whole = self.saved()
        for table, change in (("worktree_events", "status = '/home/canary'"), ("attempt_ends", "result_json = json_set(result_json, '$.work.head', json('[\"canary\"]'))"), ("attempt_ends", "result_json = json_set(result_json, '$.work.head', '/home/canary')"), ("attempts", "provider = '/home/canary'"),
                              ("leases", "heartbeat_at = '2026-02-31T12:00:00Z'"), ("leases", "expires_at = '/home/canary'"), ("claims", "issue = '/home/canary'"), ("claim_criteria", "criterion = '/home/canary' || seq"), ("events", "record_json = replace(record_json, 'REVIEWING', '/home/canary')"),
                              ("checkpoints", "record_json = replace(record_json, 'REVIEWED', '/home/canary')"), ("verification_ends", "result_json = replace(result_json, 'PASS', '/home/canary')"), ("review_ends", "result_json = replace(result_json, 'PASS', '/home/canary')")):
            with self.subTest(table, change=change):
                self.restore(whole)
                with contextlib.closing(sqlite3.connect(self.db, isolation_level=None)) as c:
                    for name, in c.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'").fetchall():
                        c.execute(f"DROP TRIGGER {name}")
                    c.execute("PRAGMA ignore_check_constraints = ON")
                    c.execute("PRAGMA foreign_keys = OFF")
                    c.execute(f"UPDATE {table} SET {change}")
                said = self.everything(run_id)
                self.assertNotIn("canary", said)
                self.assertNotIn("2026-02-31", said)
                self.assertIn(9, [t["issue"] for t in self.ask("/api/tickets")["tickets"]])

    def test_a_manifest_with_a_text_in_it(self):
        """Its digest is right, so the ledger adds up. What is shown is still only what the core writes."""
        with self.verified() as (h, run_id, _, _):
            r = self.review(h, run_id)
        for t in ("reviews", "review_ends"):
            self.sql(f"DROP TRIGGER {t}_no_update")
        for key in ("configuration.effective_config_hash", "skills.manifest", "reviewer.program", "verification.manifest", "project_approval", "base_sha"):
            m = json.loads(json.dumps(r["manifest"]))
            first, _, second = key.partition(".")
            (m[first] if second else m).__setitem__(second or first, "/home/canary")
            self.sql("UPDATE reviews SET manifest_json = ?, manifest_hash = ?", json.dumps(m), policy.digest(m))
            with self.subTest(key):
                self.assertIsNone(self.of(run_id)["reviews"])
                self.assertNotIn("canary", self.everything(run_id))


class Counts(Center):
    """AC6: what the core recorded last, and whether the files are there."""

    def both(self, run_id):
        r = self.of(run_id)
        return [v["counts"] for v in r["verifications"]], [x["counts"] for x in r["reviews"]]

    def test_what_is_back_counts_again(self):
        """A result that says that something was changed meanwhile counts for nothing, until the core finds that there is one of exactly this: that it was back."""
        with self.verified() as (h, run_id, where, _):
            real, before = attempts._supervise, self.host

            def supervise(*args):
                real(*args)
                self.host = before._replace(env={**before.env, "X": "1"})
            with unittest.mock.patch.object(attempts, "_supervise", supervise):
                self.assertEqual(self.review(h, run_id)["end"]["reason"], verification.MOVED)
            self.assertEqual(self.both(run_id), ([None], [False]))
            self.next(h, run_id)
            self.assertEqual(self.both(run_id), ([False], [False]))
            self.host = before
            self.next(h, run_id)
            self.assertEqual((self.phases(run_id)[-1][2], self.both(run_id)), (journal.REVIEW_OF_THIS, ([True], [True])))

    def test_a_verification_that_is_back(self):
        with self.implemented(check()) as (h, run_id, where):
            real, before = verification._check, self.host

            def check_(*args):
                out = real(*args)
                self.host = before._replace(env={**before.env, "X": "1"})
                return out
            with unittest.mock.patch.object(verification, "_check", check_):
                self.assertEqual(self.verify(h, run_id)["end"]["reason"], verification.MOVED)
            self.assertEqual(self.both(run_id), ([False], []))
            self.next(h, run_id)
            self.assertEqual(self.phases(run_id)[-1][1], "IMPLEMENTED")
            self.host = before
            self.next(h, run_id)
            self.assertEqual((self.phases(run_id)[-1][2], self.both(run_id)), (journal.OF_THIS, ([True], [])))

    def test_a_review_that_names_another_verification(self):
        """Its number and its digest have to be of one."""
        with self.verified() as (h, run_id, _, _):
            r = self.review(h, run_id)
        self.sql("DROP TRIGGER reviews_no_update")
        for change in ({"number": 2}, {"manifest": "sha256:" + "0" * 64}):
            m = {**r["manifest"], "verification": {**r["manifest"]["verification"], **change}}
            self.sql("UPDATE reviews SET manifest_json = ?, manifest_hash = ?", json.dumps(m), policy.digest(m))
            with self.subTest(change):
                self.assertEqual(self.both(run_id)[0], [None])

    def test_until_the_work_is_another_one(self):
        with self.verified() as (h, run_id, where, _):
            self.assertEqual(self.both(run_id), ([True], []))
            self.review(h, run_id)
            self.assertEqual(self.both(run_id), ([True], [True]))
            (where / "code/a.txt").write_text("by hand\n")
            self.assertEqual(self.both(run_id), ([True], [True]))  # nobody looked yet, and this does not either
            self.next(h, run_id)
            self.assertEqual(self.both(run_id), ([False], [False]))
            t = self.ticket()
            self.assertEqual((t["verification"], t["review"]["status"], t["review"]["counts"]), ({"number": 1, "status": "pass", "counts": False, "evidence": "there"}, "pass", False))
            self.git("checkout", "-q", "code/a.txt", cwd=where)
            self.next(h, run_id)
            self.assertEqual(self.both(run_id), ([True], [True]))
            self.implement_again(h, run_id, where)
            self.assertEqual(self.both(run_id), ([False], [False]))
            self.verify(h, run_id, 2)
            self.assertEqual(self.both(run_id), ([False, True], [False]))
            self.review(h, run_id, 2)
            self.assertEqual(self.both(run_id), ([False, True], [False, True]))
            h.release(run_id, "finished")
            self.assertEqual(self.both(run_id), ([False, True], [False, True]))

    def implement_again(self, h, run_id, where):
        (where / "code/a.txt").write_text("by hand\n")
        self.implement(h, run_id, "echo better > code/new.txt", COMMIT, number=2)

    def test_until_an_input_is_another_one(self):
        with self.verified() as (h, run_id, _, _):
            self.review(h, run_id)
            before = self.host
            self.host = before._replace(env={**before.env, "X": "1"})
            self.next(h, run_id)
            self.assertEqual(self.both(run_id), ([False], [False]))
            self.verify(h, run_id, 2)
            self.assertEqual(self.both(run_id), ([None, None], [False]))  # both are of this commit, with other inputs
            self.review(h, run_id, 2)
            self.assertEqual(self.both(run_id), ([False, True], [False, True]))  # the review names it
            self.host = before
            self.next(h, run_id)
            self.assertEqual(self.both(run_id), ([None, None], [False, False]))  # the first verification counts again, and no event tells of it

    def test_a_run_that_is_blocked(self):
        with self.verified() as (h, run_id, _, _):
            self.review(h, run_id)
            self.wrong = {"web": {"ticket": ("failed", None)}}
            self.next(h, run_id)
            self.assertEqual((self.of(run_id)["phase"], self.both(run_id)), ("BLOCKED", ([True], [True])))

    def test_evidence_that_is_gone_or_cannot_be_read(self):
        with self.verified() as (h, run_id, _, _):
            self.review(h, run_id)
        look = lambda: ([v["evidence"] for v in self.of(run_id)["verifications"]], [r["evidence"] for r in self.of(run_id)["reviews"]], self.ticket()["verification"]["evidence"], self.ticket()["review"]["evidence"], self.ask("/api/reviews")["reviews"][0]["evidence"])
        self.assertEqual(look(), (["there"], ["there"], "there", "there", "there"))
        with unittest.mock.patch.object(verification, "_there", side_effect=worktrees.Unavailable("x")):
            self.assertEqual(look(), (["unread"], ["unread"], "unread", "unread", "unread"))
        files = {b"review-result" in p.read_bytes(): p for p in self.evidence(run_id).iterdir()}
        files[True].unlink()
        self.assertEqual(look(), (["there"], ["gone"], "there", "gone", "gone"))
        files[False].write_text("{}")
        self.assertEqual(look(), (["gone"], ["gone"], "gone", "gone", "gone"))
        self.assertEqual(self.of(run_id)["verifications"][0]["counts"], True)  # two things that are not the same: nobody looked since

    def test_a_result_that_says_itself_that_it_is_of_something_else(self):
        """Something was changed while the checks ran, and no transition tells of it yet."""
        with self.implemented(sh("unit", "echo changed > $PWD/../x 2>/dev/null; true")) as (h, run_id, where):
            real = verification._check

            def check_(*args):
                out = real(*args)
                (where / "code/a.txt").write_text("by hand\n")
                return out
            with unittest.mock.patch.object(verification, "_check", check_):
                v = self.verify(h, run_id)
            self.assertEqual(v["end"]["reason"], verification.MOVED)
            its, = self.of(run_id)["verifications"]
            self.assertEqual((its["counts"], self.of(run_id)["phase"]), (False, "VERIFYING"))

    def test_evidence_of_a_part(self):
        """Another check took what this one had left, and the core said so."""
        with self.implemented(check("one"), check("two")) as (h, run_id, _):
            real = verification._check

            def check_(h, run, v, files, c, *more):
                out = real(h, run, v, files, c, *more)
                if c["id"] == "two":
                    first = [p for p in self.evidence(run_id).iterdir() if b'"one"' in p.read_bytes()]
                    first[0].unlink()
                return out
            with unittest.mock.patch.object(verification, "_check", check_):
                self.verify(h, run_id)
            self.assertEqual(self.of(run_id)["verifications"][0]["evidence"], "part")
            for p in self.evidence(run_id).iterdir():
                p.unlink()
            self.assertEqual(self.of(run_id)["verifications"][0]["evidence"], "gone")

    def test_evidence_that_was_lost_before_the_end(self):
        """That is not the same as none."""
        with self.implemented(check()) as (h, run_id, _):
            real = verification._check

            def check_(*args):
                out = real(*args)
                for p in self.evidence(run_id).iterdir():
                    p.unlink()
                return out
            with unittest.mock.patch.object(verification, "_check", check_):
                v = self.verify(h, run_id)
            self.assertEqual((v["end"]["checks"][0]["evidence"], self.of(run_id)["verifications"][0]["evidence"]), ([], "gone"))

    def test_no_evidence_at_all(self):
        with self.implemented(check()) as (h, run_id, _):
            with unittest.mock.patch.object(verification, "_check", side_effect=KeyboardInterrupt), unittest.mock.patch.object(verification, "settle"), contextlib.suppress(KeyboardInterrupt):
                self.verify(h, run_id)
            verification.settle(h, run_id)
            its, = self.of(run_id)["verifications"]
            self.assertEqual((its["status"], its["reason"], its["evidence"]), ("inconclusive", verification.GONE, "none"))

    def test_a_review_that_nobody_ended(self):
        with self.verified() as (h, run_id, _, _):
            with unittest.mock.patch.object(attempts, "_supervise", side_effect=KeyboardInterrupt), unittest.mock.patch.object(review, "settle"), contextlib.suppress(KeyboardInterrupt):
                self.review(h, run_id)
            its, = self.ask("/api/reviews", verdict="open")["reviews"]
            self.assertEqual({k: its[k] for k in ("status", "recorded_at", "usage", "found", "counts", "evidence")}, {"status": None, "recorded_at": None, "usage": None, "found": None, "counts": True, "evidence": None})
            role = self.ask("/api/usage")["roles"][1]
            self.assertEqual((role["sessions"], role["open"], role["tokens_unknown"], role["input_tokens"]), (1, 1, 0, None))
            review.settle(h, run_id)
            role = self.ask("/api/usage")["roles"][1]
            self.assertEqual((role["sessions"], role["open"], role["tokens_unknown"], role["input_tokens"]), (1, 0, 1, None))  # and not 0
            self.assertEqual(self.ask("/api/reviews")["reviews"][0]["status"], "inconclusive")


class Used(Center):
    """AC4."""

    def test_implementation_and_review_apart(self):
        with self.verified(budget={"claude": {"run": {"tokens": 9000}}, "codex": {"run": {"tokens": 5000}}}) as (h, run_id, _, _):
            self.review(h, run_id)
            used, r = self.ask("/api/usage"), self.of(run_id)
            roles = {x["role"]: x for x in used["roles"]}
            self.assertEqual([(roles[n]["sessions"], roles[n]["input_tokens"], roles[n]["output_tokens"], roles[n]["cost_usd"], roles[n]["cost_unknown"]) for n in views.ROLES], [(1, 2220, 21, 0.254, 0), (1, 500, 60, None, 1)])
            self.assertEqual((used["total"]["sessions"], used["total"]["input_tokens"], used["total"]["cost_usd"], used["total"]["cost_unknown"]), (2, 2720, 0.254, 1))
            self.assertEqual([(x["provider"], x["role"], x["sessions"]) for x in used["providers"]], [("claude", "implementation", 1), ("codex", "review", 1)])
            self.assertEqual({(x["role"], x["number"], x["outcome"]) for x in used["sessions"]}, {("implementation", 1, "done"), ("review", 1, "pass")})
            for role, n in (("implementation", 2220), ("review", 500)):
                only = self.ask("/api/usage", role=role)
                self.assertEqual((only["total"]["input_tokens"], [x["role"] for x in only["roles"]]), (n, [role]))
            self.assertEqual((r["usage"]["input_tokens"], r["review_usage"]["input_tokens"]), (2220, 500))
            self.assertEqual(([tuple(b.values()) for b in r["budgets"]], [tuple(b.values()) for b in r["review_budgets"]]), ([("run", "tokens", 9000, 2241, 0, 0)], [("run", "tokens", 5000, 560, 0, 0)]))
            said = self.ask()
            self.assertEqual((said["roles"]["review"]["input_tokens"], said["usage"]["input_tokens"], said["days"][0]["sessions"], said["uncounted"]), (500, 2720, 2, 0))
            web, = self.ask("/api/projects", project=self.ids["web"])["projects"]
            self.assertEqual((web["usage"]["input_tokens"], web["review_usage"]["input_tokens"]), (2220, 500))
            for q, n in (({"ticket": 12}, 2), ({"ticket": 13}, 0), ({"state": "active"}, 2), ({"state": "blocked"}, 0), ({"provider": "codex"}, 1)):
                self.assertEqual(self.ask("/api/usage", **q)["total"]["sessions"], n, q)


    def test_the_budget_of_a_ticket_is_for_all_that_the_reviewer_did(self):
        """As the core counts it: over every run under this approval, and unknown if one of them cannot be counted."""
        budget = {"codex": {"ticket": {"tokens": 5000}}}
        with self.verified(budget=budget) as (h, first, where, head):
            self.review(h, first)
            h.release(first, "abandoned")
        with self.working() as (h, again, _):
            self.implement(h, again, f"git fetch -q '{where}' {head}; git reset -q --hard {head}")
            self.assertEqual([tuple(b.values()) for b in self.of(again)["review_budgets"]], [("ticket", "tokens", 5000, 560, 0, 0)])
            self.assertEqual(review._left(h, h.run(again), "codex")["tokens"], 5000 - 560)
        self.sql("DROP TRIGGER review_ends_no_update")
        self.sql("UPDATE review_ends SET status = 'fail'")
        self.assertEqual([tuple(b.values()) for b in self.of(again)["review_budgets"]], [("ticket", "tokens", 5000, None, None, 1)])


class Tickets(Center):
    """AC1, AC5, AC9."""

    def test_an_issue_its_pull_request_and_its_run(self):
        self.assertEqual(self.ask("/api/tickets")["tickets"], [])
        with self.verified() as (h, run_id, where, head):
            t = self.ticket()
            self.assertEqual((t["alias"], t["issue"], t["seen"], t["pulls"], t["runs"], t["run"]["run_id"], t["review"]), ("web", 12, None, [], 1, run_id, None))  # nobody looked at GitHub: that is not "open"
            self.seen()
            self.pull("b" * 40, state="draft", checks=None)
            t = self.ticket()
            self.assertEqual((t["seen"], t["pulls"]), ({"state": "open", "seen_at": stamp(START), "before": False}, [{"number": 40, "state": "draft", "checks": None, "head_sha": "b" * 40, "seen_at": stamp(START), "before": False, "commit_is": "another"}]))
            self.pull(head)
            self.assertEqual(self.ticket()["pulls"][0]["commit_is"], "verified")
            self.clock += 60
            self.review(h, run_id)
            t = self.ticket()
            self.assertEqual((t["pulls"][0]["commit_is"], t["pulls"][0]["before"], t["seen"]["before"]), ("reviewed", True, True))  # something happened since somebody looked
            self.clock += 60
            self.pull(head)
            t = self.ticket()
            self.assertEqual((t["pulls"][0]["before"], t["seen"]["before"]), (False, True))  # each by its own look
            self.pull(head, number=41, state="closed", checks="fail")
            self.assertEqual([p["number"] for p in self.ticket()["pulls"]], [41, 40])
            (where / "code/a.txt").write_text("by hand\n")
            self.next(h, run_id)
            self.assertEqual(self.ticket()["pulls"][1]["commit_is"], "implemented")  # what was said of it does not count any more

    def test_what_happened_in_the_same_second(self):
        """By the order of the events, and not by the clock."""
        with self.verified() as (h, run_id, _, _):
            self.seen()
            self.assertEqual(self.ticket()["seen"]["before"], False)
            self.review(h, run_id)
            self.assertEqual(self.ticket()["seen"], {"state": "open", "seen_at": stamp(START), "before": True})
            self.seen()  # nothing new, and a later look
            self.assertEqual(self.ticket()["seen"]["before"], False)

    def test_a_commit_that_nobody_answered_for(self):
        """That somebody was asked is no answer."""
        with self.verified() as (h, run_id, _, head):
            self.pull(head)
            self.answers("x")
            self.review(h, run_id)
            self.assertEqual((self.ticket()["review"]["status"], self.ticket()["pulls"][0]["commit_is"]), ("inconclusive", "verified"))
            with unittest.mock.patch.object(attempts, "_supervise", side_effect=KeyboardInterrupt), unittest.mock.patch.object(review, "settle"), contextlib.suppress(KeyboardInterrupt):
                self.review(h, run_id, 2)
            self.assertEqual((self.ticket()["review"]["status"], self.ticket()["pulls"][0]["commit_is"]), (None, "verified"))
            review.settle(h, run_id)

    def test_when_nobody_knows_which_verification_counts(self):
        with self.verified() as (h, run_id, _, head):
            self.pull(head)
            self.host = self.host._replace(env={**self.host.env, "X": "1"})
            self.next(h, run_id)
            self.verify(h, run_id, 2)
            self.assertEqual((self.ticket()["verification"]["counts"], self.ticket()["pulls"][0]["commit_is"]), (None, "unsure"))

    def test_a_look_that_found_nothing_new(self):
        """A period has everything that was seen in it, and not only the first and the last time."""
        for _ in range(3):
            self.seen(number=77, issue=77)
            self.clock += 2 * 86400
        for since, until, there in ((1, 3, 1), (3, 5, 1), (-1, 1, 1), (1, 2, 0), (5, 9, 0)):
            self.assertEqual(len(self.ask("/api/tickets", since=stamp(START + since * 86400), until=stamp(START + until * 86400))["tickets"]), there, (since, until))

    def test_a_number_as_large_as_it_can_be(self):
        n = 2 ** 53 - 1
        self.seen(number=n, issue=n)
        self.assertEqual((self.ticket(ticket=n)["issue"], len(self.ask("/api/events", ticket=n)["events"])), (n, 1))

    def test_an_issue_without_a_run(self):
        self.seen(number=77, issue=77)
        self.assertEqual({k: self.ticket()[k] for k in ("issue", "runs", "run", "verification", "review", "pulls")}, {"issue": 77, "runs": 0, "run": None, "verification": None, "review": None, "pulls": []})
        self.assertEqual(([t["issue"] for t in self.ask("/api/tickets", state="none")["tickets"]], self.ask("/api/tickets", state="active")["tickets"], self.ask("/api/tickets", provider="claude")["tickets"]), ([77], [], []))

    def test_filters_and_pages(self):
        with self.verified() as (h, run_id, _, _):
            self.review(h, run_id)
            h.release(run_id, "finished")
        self.clock += 86400
        for n in (20, 21, 22):
            self.clock += 60
            self.seen("api", number=n, issue=n)
        for q, expected in (({}, [22, 21, 20, 12]), ({"project": self.ids["web"]}, [12]), ({"ticket": 21}, [21]), ({"state": "finished"}, [12]), ({"provider": "codex"}, [12]), ({"provider": "claude"}, [12]), ({"since": stamp(START + 3600)}, [22, 21, 20]), ({"until": stamp(START + 3600)}, [12]), ({"limit": 2}, [22, 21]), ({"limit": 2, "skip": 2}, [20, 12]), ({"skip": 9}, [])):
            with self.subTest(q):
                self.assertEqual([t["issue"] for t in self.ask("/api/tickets", **q)["tickets"]], expected)
        said = self.ask("/api/tickets", limit=2)
        self.assertEqual((said["total"], said["next"], self.ask("/api/tickets", limit=2, skip=2)["next"]), (4, 2, None))

    def test_one_number_in_two_projects(self):
        """#12 of one is not #12 of the other, whatever is asked."""
        runs = {}
        for alias in ("web", "api"):
            with self.working(alias, 12) as (h, runs[alias], _):
                self.implement(h, runs[alias], WORK, COMMIT)
                h.release(runs[alias], "finished")
            self.pull("c" * 40 if alias == "web" else "d" * 40, alias)
        self.assertEqual({(t["alias"], t["run"]["run_id"], t["pulls"][0]["head_sha"][0]) for t in self.ask("/api/tickets", ticket=12)["tickets"]}, {("web", runs["web"], "c"), ("api", runs["api"], "d")})
        for alias, other in (("web", "api"), ("api", "web")):
            text = self.everything(runs[alias], project=self.ids[alias])
            for q in ({"project": self.ids[alias], "ticket": 12},):
                text += json.dumps([self.ask(w, **q) for w in WHERE if "ticket" in views.ANSWERS[w][1]])
            self.assertIn(runs[alias], text)
            for word in (self.ids[other], runs[other], ("d" if alias == "web" else "c") * 40, f'"alias": "{other}"'):
                self.assertNotIn(word, text)
        told = self.ask("/api/events", ticket=12, project=self.ids["web"])["events"]
        self.assertEqual(({e["event"]["run_id"] for e in told}, {e["project_id"] for e in told}, told[0]["event"]["type"]), ({runs["web"], None}, {self.ids["web"]}, "github.observed"))
        self.assertEqual((self.ask("/api/events", ticket=13)["events"], len(self.ask("/api/runs", ticket=12)["runs"])), ([], 2))

    def test_what_was_seen_does_not_add_up(self):
        with self.verified() as (h, run_id, _, _):
            self.seen()
        self.clock += 1
        self.seen("api", state="completed")
        self.sql("DROP TRIGGER sightings_no_update")
        self.sql("UPDATE sightings SET state = 'canary' WHERE project_id = ?", self.ids["web"])
        said = self.ask("/api/tickets")
        self.assertEqual((said["damaged"], [(t["alias"], t["seen"] and t["seen"]["state"], t["pulls"]) for t in said["tickets"]]), (1, [("api", "completed", []), ("web", None, None)]))
        self.assertNotIn("canary", self.everything(run_id))

    def test_a_registry_from_before(self):
        run_id = self.crashed()
        for t in ("sightings", "review_ends", "reviews", "verification_ends", "verifications"):
            self.sql(f"DROP TABLE {t}")
        self.assertEqual((self.ticket()["pulls"], self.ask("/api/reviews")["reviews"], self.of(run_id)["reviews"], self.ask("/api/events", ticket=12)["events"] != []), ([], [], [], True))

    def test_what_cannot_be_asked(self):
        for where, q in (("/api/reviews", {"verdict": "PASS"}), ("/api/reviews", {"state": "active"}), ("/api/tickets", {"ticket": "0"}), ("/api/tickets", {"ticket": "#12"}), ("/api/tickets", {"state": "open"}), ("/api/tickets", {"before": 1}), ("/api/usage", {"role": "canary"}), ("/api/summary", {"ticket": 12})):
            with self.subTest(where, **q), self.assertRaises(views.Bad):
                self.ask(where, **q)

    def test_to_look_changes_nothing(self):
        """AC7: also the files of the evidence, which it opens."""
        with self.verified() as (h, run_id, _, _):
            self.review(h, run_id)
            self.seen()
        facts = lambda: {str(p): (p.lstat().st_mtime_ns, p.lstat().st_ino, p.lstat().st_mode, p.lstat().st_size) for p in self.db.parent.rglob("*") if not p.name.endswith(("-wal", "-shm"))}
        before = facts()
        with self.nothing():
            self.everything(run_id)
        self.assertEqual({k: v for k, v in facts().items() if k != str(self.db)}, {k: v for k, v in before.items() if k != str(self.db)})


del Reviewing, Looks  # what this is made of runs in its own module
if __name__ == "__main__":
    unittest.main()
