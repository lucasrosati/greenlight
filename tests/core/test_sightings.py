"""C4: what was seen of an Issue and of a pull request on GitHub is written down with its time, and decides nothing (#89; docs/dashboard.md; docs/journal.md)."""
import contextlib
import pathlib
import re
import sqlite3

from greenlight_core import journal, registry, sightings
from test_integrity import VALIDATOR
from test_leases import START, Host, stamp

HEAD = "a" * 40
ISSUE = {"kind": "issue", "number": 12, "issue": 12, "state": "open", "checks": None, "commit": None}
PULL = {"kind": "pull", "number": 40, "issue": 12, "state": "draft", "checks": "pending", "commit": HEAD}

# The original DDL from the first C4 preview, including its trailing SQL comment.
FIRST_PREVIEW_SIGHTINGS = """CREATE TABLE IF NOT EXISTS sightings (
  seq        INTEGER PRIMARY KEY,
  project_id TEXT NOT NULL REFERENCES projects(project_id),
  kind       TEXT NOT NULL CHECK (kind IN ('issue', 'pull')),
  number     INTEGER NOT NULL CHECK (number >= 1),
  issue      INTEGER NOT NULL CHECK (issue >= 1),  -- which Issue a pull request is for. An Issue is its own
  state      TEXT NOT NULL,
  checks     TEXT,                                 -- of a pull request. NULL: not known
  commit_id  TEXT,                                 -- the one that a pull request asks to merge
  seen_at    TEXT NOT NULL,
  after      INTEGER NOT NULL CHECK (after >= 0)   -- the last event that there was then: what has a greater one happened later, also in the same second
)"""


class Seen(Host):
    def seen(self, what, alias="web"):
        with self.store() as s:
            return sightings.seen(s, alias, what)

    def last(self, alias="web"):
        with contextlib.closing(registry.Reader(self.db, VALIDATOR)) as r:
            return sightings.of(r.db, self.ids[alias])

    def told(self):
        with self.store() as s:
            return [e["event"] for e in journal.read(s.db, s.validator, kinds=["github.observed"])]

    def test_what_was_seen_and_when(self):
        self.assertEqual(self.last(), {})
        self.seen(ISSUE)
        self.clock += 60
        self.seen(PULL)
        self.assertEqual(self.last(), {("issue", 12): {**ISSUE, "seen_at": stamp(START), "since": stamp(START), "after": 6}, ("pull", 40): {**PULL, "seen_at": stamp(START + 60), "since": stamp(START + 60), "after": 7}})
        first, second = self.told()
        self.assertEqual((first["payload_schema"], first["payload"], first["run_id"], first["severity"]), ("github.observed.issue/1", {"number": 12, "state": "open"}, None, "info"))
        self.assertEqual((second["payload_schema"], second["payload"]), ("github.observed.pull/1", {"number": 40, "issue": 12, "state": "draft", "checks": "pending", "commit": HEAD}))

    def test_the_same_again_is_a_later_look_and_no_event(self):
        self.seen(PULL)
        self.clock += 60
        self.seen(PULL)
        self.assertEqual({k: self.last()["pull", 40][k] for k in ("seen_at", "since")}, {"seen_at": stamp(START + 60), "since": stamp(START)})
        self.assertEqual((len(self.told()), len(self.sql("SELECT 1 FROM sightings"))), (1, 2))
        self.clock += 60
        self.seen({**PULL, "state": "merged", "checks": "pass"})
        self.clock += 60
        self.seen(PULL)  # back as it was: that is news too
        self.assertEqual([e["payload"]["state"] for e in self.told()], ["draft", "merged", "draft"])
        self.assertEqual(self.last()["pull", 40]["since"], stamp(START + 180))

    def test_a_registry_from_the_first_preview(self):
        """The reader leaves the old layout alone. Its next writer adds the reference for new repeats."""
        self.seen(ISSUE)
        # SQLite 3.42 can leave the closing parenthesis inside a comment on DROP COLUMN.
        # Use the first preview's schema and keep the observation, its Journal event and the triggers.
        row, = self.sql("SELECT seq, project_id, kind, number, issue, state, checks, commit_id, seen_at, after FROM sightings")
        triggers = self.sql("SELECT sql FROM sqlite_master WHERE type = 'trigger' AND tbl_name = 'sightings'")
        self.sql("DROP TABLE sightings")
        self.sql(FIRST_PREVIEW_SIGHTINGS)
        self.sql("INSERT INTO sightings VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", *row)
        for statement, in triggers:
            self.sql(statement)
        self.assertEqual(self.last()["issue", 12]["state"], "open")
        self.assertNotIn("repeat_of", {c[1] for c in self.sql("PRAGMA table_info(sightings)")})
        self.seen(ISSUE)
        self.assertEqual(self.sql("SELECT seq, repeat_of FROM sightings ORDER BY seq"), [(1, None), (2, 1)])
        self.assertIn(("sightings", "repeat_of", "seq"), {c[2:5] for c in self.sql("PRAGMA foreign_key_list(sightings)")})
        self.assertEqual(self.sql("SELECT * FROM sightings WHERE seq = 1"), [(*row, None)])
        self.assertEqual(len(self.told()), 1)

    def test_one_number_in_two_projects(self):
        self.seen(ISSUE)
        self.seen({**ISSUE, "state": "completed"}, "api")
        self.assertEqual((self.last()["issue", 12]["state"], self.last("api")["issue", 12]["state"], self.last("tool")), ("open", "completed", {}))
        self.assertEqual([e["project_id"] for e in self.told()], [self.ids["web"], self.ids["api"]])

    def test_a_pull_request_stays_the_one_of_its_issue(self):
        self.seen(PULL)
        with self.nothing(), self.assertRaisesRegex(registry.Conflict, "another Issue"):
            self.seen({**PULL, "issue": 13})
        for one, other in ((ISSUE, {**PULL, "number": 12, "issue": 9}), (PULL, {**ISSUE, "number": 40, "issue": 40}), (PULL, {**PULL, "number": 41, "issue": 40}), (PULL, {**PULL, "number": 12, "issue": 9})):  # GitHub gives a number once in a repository
            self.seen(one)
            with self.nothing(), self.assertRaisesRegex(registry.Conflict, "cannot be both"):
                self.seen(other)

    def test_what_there_was_a_run_for_is_an_issue(self):
        self.claimed()  # of #12, and nobody looked at that one on GitHub
        with self.nothing(), self.assertRaisesRegex(registry.Conflict, "cannot be both"):
            self.seen({**PULL, "number": 12, "issue": 9})
        self.seen({**PULL, "number": 12, "issue": 9}, "api")  # of another project it says nothing
        self.sql("INSERT INTO sightings VALUES (NULL, ?, 'pull', 12, 9, 'open', NULL, ?, ?, 0, NULL)", self.ids["web"], HEAD, stamp(START))
        with self.assertRaises(registry.InconsistentRecord):
            self.last()

    def test_only_words_and_numbers_that_are_known(self):
        secret = "sk-synthetic-0123456789"
        for what, x in (("a state", {**ISSUE, "state": secret}), ("one of the other", {**ISSUE, "state": "merged"}), ("the same", {**PULL, "state": "completed"}), ("a kind", {**ISSUE, "kind": secret}), ("no number", {**ISSUE, "number": 0, "issue": 0}), ("a truth", {**ISSUE, "number": True, "issue": True}), ("more", {**ISSUE, "title": secret}), ("less", {"kind": "issue"}),
                        ("no commit", {**PULL, "commit": None}), ("one that is none", {**PULL, "commit": secret}), ("checks", {**PULL, "checks": secret}), ("an Issue with a commit", {**ISSUE, "commit": HEAD}), ("with checks", {**ISSUE, "checks": "pass"}), ("of another Issue", {**ISSUE, "issue": 13}), ("a pull request of itself", {**PULL, "issue": 40}), ("nothing", None), ("a list", [])):
            with self.subTest(what), self.nothing(), self.assertRaises(ValueError) as e:
                self.seen(x)
            self.assertNotIn(secret, str(e.exception))
        with self.nothing(), self.assertRaises(registry.NotFound):
            self.seen(ISSUE, "none")

    def test_all_of_it_or_nothing(self):
        for table in ("sightings", "events"):
            with self.subTest(table):
                self.sql(f"CREATE TRIGGER no BEFORE INSERT ON {table} BEGIN SELECT RAISE(ABORT, 'the disk is full'); END")
                with self.nothing(), self.assertRaises(sqlite3.DatabaseError):
                    self.seen(ISSUE)
                self.sql("DROP TRIGGER no")

    def test_it_is_only_added_to(self):
        self.seen(ISSUE)
        for change in ("UPDATE sightings SET state = 'completed'", "DELETE FROM sightings", "INSERT OR REPLACE INTO sightings SELECT * FROM sightings"):
            with self.subTest(change), self.assertRaisesRegex(sqlite3.DatabaseError, "append-only"):
                self.sql(change)

    def test_what_does_not_add_up(self):
        self.seen(ISSUE)
        self.seen(PULL)
        for change in ("state = 'canary'", "commit_id = 'canary'", "checks = 'canary'", "seen_at = 'canary'", "after = 'canary'", "issue = 'canary'", "issue = 40", "number = -1", "kind = 'canary'", "state = CAST(X'FF' AS TEXT)"):
            with self.subTest(change), contextlib.closing(sqlite3.connect(self.db, isolation_level=None)) as c:
                c.execute("DROP TRIGGER IF EXISTS sightings_no_update")
                c.execute("PRAGMA ignore_check_constraints = ON")
                before = c.execute("SELECT * FROM sightings WHERE seq = 2").fetchone()
                c.execute(f"UPDATE sightings SET {change} WHERE seq = 2")
                with self.assertRaises(registry.InconsistentRecord) as e:
                    self.last()
                self.assertNotIn("canary", str(e.exception))
                self.assertEqual(self.last("api"), {})
                c.execute("UPDATE sightings SET (seq, project_id, kind, number, issue, state, checks, commit_id, seen_at, after, repeat_of) = (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) WHERE seq = 2", before)
        self.assertEqual(self.last()["pull", 40]["state"], "draft")

    def test_rows_that_are_right_alone_and_wrong_together(self):
        """seen() refuses to write them. Whoever wrote them did it without the core."""
        for kind, number, issue, state, commit in (("pull", 40, 13, "open", HEAD), ("issue", 40, 40, "open", None), ("pull", 41, 40, "open", HEAD), ("pull", 12, 9, "open", HEAD)):
            with self.subTest(kind, number=number):
                self.seen(PULL)
                self.sql("INSERT INTO sightings VALUES (NULL, ?, ?, ?, ?, ?, NULL, ?, ?, 0, NULL)", self.ids["web"], kind, number, issue, state, commit, stamp(START))
                with self.assertRaises(registry.InconsistentRecord):
                    self.last()
                self.sql("DROP TRIGGER IF EXISTS sightings_no_delete")
                self.sql("DELETE FROM sightings")

    def test_an_event_says_what_can_be_seen(self):
        """What the Journal takes is what seen() can write, and no more."""
        for payload in ({"number": 0, "state": "open"}, {"number": 40, "issue": 0, "state": "merged", "checks": None, "commit": HEAD}, {"number": 40, "issue": 40, "state": "merged", "checks": None, "commit": HEAD}, {"number": 40, "issue": 12, "state": "merged", "checks": None, "commit": None}, {"number": 12, "state": "merged"}):
            with self.subTest(payload), self.store() as s, s.tx(), self.assertRaises(ValueError):
                journal.append(s, "github.observed", payload, self.ids["web"], "sighting-9")

    def test_the_time_of_an_event(self):
        """The contract allows a part of a second, so what is written with one is read. A day that there is not is none."""
        with self.store() as s:
            with s.tx():
                journal.append(s, "github.observed", {"number": 1, "state": "open"}, self.ids["web"], "sighting-1", at="2027-01-15T08:00:00.125Z")
            with self.assertRaises(registry.InconsistentRecord), s.tx():
                journal.append(s, "github.observed", {"number": 2, "state": "open"}, self.ids["web"], "sighting-2", at="2027-02-31T08:00:00Z")
            self.assertEqual([e["event"]["recorded_at"] for e in journal.read(s.db, s.validator, newest=True, limit=1)], ["2027-01-15T08:00:00.125Z"])

    def test_a_registry_from_before(self):
        self.sql("DROP TABLE sightings")
        self.assertEqual(self.last(), {})

    def test_who_knows_it(self):
        """Nothing that decides on a claim, a phase or a release."""
        code = {p.stem: p.read_text(encoding="utf-8") for p in pathlib.Path(sightings.__file__).parent.glob("*.py")}
        self.assertEqual({n for n, text in code.items() if n != "sightings" and re.search(r"\bsightings\b", text)}, {"views", "journal", "registry"})
        self.assertEqual(set(re.findall(r"\bsightings\.(\w+)\(", code["views"])), {"of", "news", "looked"})  # each of them only reads
        self.assertEqual({n for n, text in code.items() if "INTO sightings" in text}, {"sightings"})

    def test_it_decides_nothing(self):
        """A merged pull request ends no run and gives no phase."""
        run_id = self.claimed()
        before = self.run_(run_id)
        self.seen({**ISSUE, "state": "completed"})
        self.seen({**PULL, "state": "merged"})
        self.assertEqual(self.run_(run_id), before)
        with self.store() as s:
            self.assertEqual(journal.phase_of(s.db, run_id), "CLAIMED")
