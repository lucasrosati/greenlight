"""B4: what a run did, written down, and how it goes on (spec v1 §9; #50; docs/checkpoints.md).

The repositories, the processes and the locks are real, and the provider is the small program of test_providers.py that carries out its prompt.
"""
import ast
import contextlib
import hashlib
import json
import os
import pathlib
import re
import shutil
import signal
import sqlite3
import time
import unittest
import unittest.mock

import greenlight_core
from greenlight_core import attempts, checkpoints, ids, leases, policy, registry, resume, statefiles, worktrees
from test_integrity import VALIDATOR
from test_leases import LEDGER_COMMIT, START, stamp
import test_providers
from test_providers import Sessions, claude

NOT_RUN = dict.fromkeys(("verification", "review", "ci", "eval", "risk"), "not_run")
CLEAN = {"diff_sha256": None, "untracked_sha256": None, "changed_files": 0, "untracked_files": 0}
WORK = "echo changed > code/a.txt; echo new > code/new.txt"  # one file that is in the commit, and one that is not
COMMIT = "git add -A; git commit -q -m work"
INNER = "git init -q inner; git -C inner commit -q --allow-empty -m x", WORK, "git add -A 2>/dev/null"


class Runs(Sessions):
    def implement(self, h, run_id, *work, number=1, **says):
        return self.do(h, run_id, number, self.says(claude(), *(work or (WORK,)), **says))[1]

    def kept(self, h, run_id):
        return checkpoints.of(h.store, h.run(run_id), attempts.of(h.store.db, run_id))

    def next(self, h, run_id):
        return resume.resume(h, run_id, self.env)

    def written(self):
        """What the end of an attempt adds to the Journal."""
        return self.sql("SELECT * FROM events WHERE type IN ('usage.observed', 'checkpoint.written') OR record_json LIKE '%implemented it%'")

    def crashed(self, *work, alias="web"):
        """A run whose implementation ended, and whose process is gone."""
        with self.working(alias) as (h, run_id, _):
            if work != (None,):
                self.implement(h, run_id, *work)
        self.assertEqual(self.reconcile()[alias], "interrupted")
        return run_id

    def saved(self):
        """The database as it is now, while nobody has it open."""
        return {f: f.read_bytes() for f in self.db.parent.glob("greenlight.db*") if not f.name.endswith(".lock")}

    def restore(self, files):
        for f in self.saved():
            f.unlink()
        for f, data in files.items():
            f.touch(0o600)
            f.write_bytes(data)

    def tampered(self, *statements):
        """What only somebody can do who writes in the database without the core."""
        with contextlib.closing(sqlite3.connect(self.db, isolation_level=None)) as c:
            for (name,) in c.execute("SELECT name FROM sqlite_master WHERE type = 'trigger' AND (tbl_name IN ('checkpoints', 'events', 'attempts', 'attempt_ends', 'claim_events', 'claim_criteria'))").fetchall():
                c.execute(f"DROP TRIGGER {name}")
            for s in statements:
                c.execute(*(s if isinstance(s, tuple) else (s,)))

    def rewritten(self, change, table="checkpoints", classification="IMPLEMENTED"):
        """The record of a checkpoint or of its event, as somebody would like it."""
        key, text = self.sql(f"SELECT {'checkpoint_id' if table == 'checkpoints' else 'event_id'}, record_json FROM {table} WHERE record_json LIKE ?", f'%"classification": "{classification}"%')[0]
        doc = json.loads(text)
        change(doc)
        return f"UPDATE {table} SET record_json = ? WHERE {'checkpoint_id' if table == 'checkpoints' else 'event_id'} = ?", (json.dumps(doc, sort_keys=True), key)


class Written(Runs):
    def test_when_an_implementation_ends(self):
        """AC1, AC2: all that it says, and that the contract, the claim and its event say the same."""
        with self.only("web"), self.working() as (h, run_id, where):
            a = self.implement(h, run_id, WORK, COMMIT)
            run, head = h.run(run_id), self.git("rev-parse", "HEAD", cwd=where)
            one, = self.kept(h, run_id)
            self.assertRegex(one["checkpoint_id"], "^ckp_[0-9a-hjkmnp-tv-z]{26}$")
            key = f"{self.ids['web']}:{run_id}:checkpoint.written:IMPLEMENTED-1"
            self.assertEqual(one, {
                "schema_version": 1, "checkpoint_id": one["checkpoint_id"], "previous_checkpoint_id": None, "event_id": one["event_id"], "idempotency_key": key, "project_id": self.ids["web"], "repo": "github.com/synthetic/web",
                "run_id": run_id, "ticket": {"issue": 12, "spec_hash": run["spec_hash"]}, "phase": "IMPLEMENTED", "classification": "IMPLEMENTED", "attempt": 1, "config_hash": run["effective_config_hash"], "policy_hash": run["policy_hash"],
                "created_at": stamp(START), "git": {"branch": f"greenlight/12-{run_id}", "worktree_id": f"12-{run_id}", "base_sha": self.bases["web"], "head_sha": head, "uncommitted": CLEAN},
                "work": {"done": ["attempt 1: done"], "pending_criteria": ["AC1", "AC2"], "commands": [{"command": "claude", "exit_code": 0, "started_at": stamp(START), "duration_ms": a["end"]["duration_ms"], "evidence_sha256": None}]},
                "gates": NOT_RUN, "usage": a["end"]["usage"], "decisions": [], "blockers": [], "next_action": "verify the work of attempt 1", "lease": {"holder_pid": os.getpid(), "expires_at": stamp(START + leases.SECONDS)},
                "effects": [], "provenance": {"source": "core", "actor": "greenlight-core"}, "authorizes_transition": False})
            self.assertEqual(VALIDATOR.errors("checkpoint", one), [])
            (n, text), = self.sql("SELECT event_id, record_json FROM events WHERE type = 'checkpoint.written'")
            event = json.loads(text)
            self.assertEqual((one["event_id"], [n]), (n, [m for m, in self.sql("SELECT max(event_id) FROM events")]))  # the last of what this attempt wrote
            self.assertEqual(event, {"schema_version": 1, "event_id": n, "idempotency_key": key, "type": "checkpoint.written", "occurred_at": stamp(START), "recorded_at": stamp(START), "project_id": self.ids["web"], "repo": one["repo"],
                                     "run_id": run_id, "ticket": one["ticket"], "phase": "IMPLEMENTED", "source": one["provenance"], "severity": "info", "payload_schema": "checkpoint.written/1",
                                     "payload": {"checkpoint_id": one["checkpoint_id"], "classification": "IMPLEMENTED"}, "sanitized": True})
            self.assertEqual(VALIDATOR.errors("event", event), [])
            self.assertEqual(self.sql("SELECT project_approval, ticket_approval, ledger_commit FROM checkpoints"), [(run["project_approval"], run["ticket_approval"], a["ledger_commit"])])

    def test_the_ledger_where_the_approvals_were_found_last(self):
        with self.working() as (h, run_id, _):
            self.heads = "2" * 40, self.heads[1]  # the ledger went on after the claim
            self.implement(h, run_id)
            self.assertEqual(self.sql("SELECT ledger_commit FROM checkpoints"), [("2" * 40,)])
            self.assertNotEqual(h.run(run_id)["ledger_commit"], "2" * 40)

    def test_what_is_no_implementation(self):
        """A provider can say that it is done when there is nothing, or when its work is where nobody will look for it."""
        for what, does in {"nothing changed": ("true",), "only an ignored file": ("echo x > a.log",), "it failed": (WORK, "exit 3"), "on another branch": ("git checkout -q -b other", WORK, COMMIT), "on another branch, not committed": ("git checkout -q -b other", WORK), "on no branch": ("git checkout -q --detach", WORK),
                           "its settings were changed": (WORK, "git config core.pager x"), "another repository in it": ("git init -q inner", "echo x > inner/x"),
                           "another repository in it, staged": INNER, "another repository in it, committed": (*INNER, "git commit -q -m x"),
                           "one that is ignored, staged": ("mkdir a.log; git init -q a.log/inner; git -C a.log/inner commit -q --allow-empty -m x", WORK, "git add -f a.log/inner 2>/dev/null"),
                           "its objects cannot be read": (WORK, "find .git/objects -type f -exec chmod 000 {} +"), "its objects are gone": (WORK, "rm -r .git/objects/pack .git/objects/??; mkdir .git/objects/pack")}.items():
            with self.subTest(what), self.working() as (h, run_id, _):
                a = self.implement(h, run_id, *does)
                self.assertEqual(self.kept(h, run_id), [])
                self.assertEqual(a["end"]["outcome"] == "done", what in ("nothing changed", "only an ignored file"), a["end"]["reason"])
                h.release(run_id, "abandoned")
            self.wrong = {"web": {"ticket": policy.digest(["another", what])}}

    def test_a_failure_says_why_whatever_is_in_the_worktree(self):
        """Only work that could have a checkpoint has to be something that a checkpoint can say."""
        with self.working() as (h, run_id, _):
            end = self.implement(h, run_id, "git init -q inner", "echo x > inner/x", after="exit 3")["end"]
            self.assertEqual((end["outcome"], end["reason"], end["work"]["added"]), ("failed", "it ended with 3", 1))

    def test_work_that_is_only_staged(self):
        with self.working() as (h, run_id, _):
            self.implement(h, run_id, "cp code/a.txt $HOME/a; echo staged > code/a.txt; git add code/a.txt; cp $HOME/a code/a.txt")
            self.assertEqual((self.next(h, run_id)["next"], self.kept(h, run_id)[0]["git"]["uncommitted"]["changed_files"]), ("verify", 1))

    def test_an_attempt_that_was_stopped(self):
        """AC3: the run is at work all the time, and only its session was interrupted."""
        with self.working() as (h, run_id, _):
            says = self.worker_home / "free"
            says.write_text(str(9 << 30))
            with self.supervised_with(f"supervisor.statefiles.free = lambda _: int(open('{says}').read())"):
                a = self.implement(h, run_id, WORK, "echo 1 > $HOME/free", after="exec sleep 30")
            self.assertEqual((a["end"]["outcome"], self.story(run_id)), ("interrupted", ["claimed"]))
            self.assertEqual(self.next(h, run_id)["next"], "implement")
            one, = self.kept(h, run_id)
            self.assertEqual((one["classification"], one["idempotency_key"].rpartition(":")[2], one["attempt"], one["git"]["uncommitted"]["changed_files"]), ("INTERRUPTED", "INTERRUPTED-attempt-1", 1, 1))
            with self.nothing():
                self.next(h, run_id)

    def test_a_step_that_is_asked_for_directly(self):
        """§9.2: what happened before is written down first, also by whoever does not ask what comes next. If that fails, nothing is made and nothing is started."""
        run_id = self.interrupted()
        stopped = self.crashed(None, alias="api")
        with unittest.mock.patch.dict(self.env, LOAD_CHECK=f"/usr/bin/touch {self.tmp}/asked"):
            for alias, its, do in (("web", run_id, lambda h: worktrees.create(h, run_id, self.env)), ("api", stopped, lambda h: self.implement(h, stopped))):
                self.sql("CREATE TRIGGER full BEFORE INSERT ON checkpoints BEGIN SELECT RAISE(ABORT, 'no room'); END")
                with self.at(alias) as h:
                    h.go_on(its)
                    with self.nothing(), self.assertRaisesRegex(sqlite3.IntegrityError, "no room"):
                        do(h)
                    self.assertFalse((self.tmp / "asked").exists() or alias == "web" and self.place(run_id).parent.exists())
                    self.sql("DROP TRIGGER full")
                    do(h)
                    self.assertEqual(self.kept(h, its)[0]["classification"], "INTERRUPTED")
                    h.release(its, "abandoned")
        self.assertTrue((self.tmp / "asked").exists())

    def test_a_disk_that_does_not_answer(self):
        """That the computer cannot look says nothing about the work. The attempt has no end until somebody could, and then it is what it was."""
        real = os.open

        def broken(name, error):
            def its(path, *a, **kw):
                if os.fspath(path) in (name, name.encode()) or str(path).endswith(f"/{name}") or name.startswith("/") and str(path).startswith(name) and "/." not in str(path):
                    raise error
                return real(path, *a, **kw)
            return its
        for name, error in (("a.txt", OSError(5, "Input/output error")), ("new.txt", OSError(28, "No space left on device")), ("1.end", OSError(5, "Input/output error")), ("config", OSError(5, "Input/output error")), (str(self.db.parent / "worktrees"), OSError(5, "Input/output error"))):
            with self.subTest(name), self.working() as (h, run_id, _):
                with unittest.mock.patch.object(attempts, "settle", side_effect=[None, KeyboardInterrupt]), contextlib.suppress(KeyboardInterrupt):
                    self.implement(h, run_id)
                with unittest.mock.patch.object(os, "open", broken(name, error)), self.nothing(), self.assertRaises(worktrees.Unavailable):
                    self.next(h, run_id)
                with unittest.mock.patch.object(statefiles, "free", lambda _: 0), self.nothing(), self.assertRaises(worktrees.Unavailable):
                    self.next(h, run_id)
                for what in ("a full disk", "an object that cannot be read", "a disk that takes nothing"):  # git fails, and only says that
                    git = self.tmp / "git-that-fails"
                    git.write_text("#!/bin/sh\nexit 128\n")
                    git.chmod(0o755)
                    broken_ = {"a full disk": lambda: unittest.mock.patch.object(statefiles, "free", side_effect=lambda _, left=[1 << 40]: left.pop() if left else 0), "an object that cannot be read": lambda: unittest.mock.patch.object(worktrees, "_inventory", side_effect=OSError(5, "I/O")),
                               "a disk that takes nothing": lambda: unittest.mock.patch.object(os, "fsync", side_effect=OSError(5, "I/O"))}[what]()
                    real_git = worktrees._git
                    with broken_, unittest.mock.patch.object(worktrees, "_git", lambda h_, where, args, env, *a, **kw: real_git(h_, where, args, {**env, **({"GREENLIGHT_GIT": str(git)} if args[0] == "status" else {})}, *a, **kw)):
                        with self.nothing(), self.assertRaises(worktrees.Unavailable):
                            self.next(h, run_id)
                self.assertEqual(attempts.of(h.store.db, run_id)[0]["end"], None)
                self.assertEqual(self.next(h, run_id)["next"], "verify")
                h.release(run_id, "abandoned")
            self.wrong = {"web": {"ticket": policy.digest(["another", name])}}

    def test_what_somebody_changed_before_the_end_was_written_down(self):
        """The provider had ended, and Greenlight was gone. What was changed since then is not its work."""
        for what, do in {"a file": lambda w: (w / "code/a.txt").write_text("by hand\n"), "one of the same size, with its date": self.same_size, "a deletion": lambda w: (w / "run.sh").unlink(), "nothing": lambda w: None}.items():
            with self.subTest(what), self.working() as (h, run_id, where):
                with unittest.mock.patch.object(attempts, "settle", side_effect=[None, KeyboardInterrupt]), contextlib.suppress(KeyboardInterrupt):
                    self.implement(h, run_id)
                do(where)
                with self.nothing_moves(where):
                    said = self.next(h, run_id)
                end = attempts.of(h.store.db, run_id)[0]["end"]
                if what == "nothing":
                    self.assertEqual((end["outcome"], said["next"]), ("done", "verify"))
                else:
                    self.assertEqual((end["outcome"], end["reason"], said["next"], said["attempt"]), ("interrupted", "its work was changed after it ended, and before that was written down", "implement", 2))
                    self.assertEqual([c["classification"] for c in self.kept(h, run_id)], ["INTERRUPTED"])
                h.release(run_id, "abandoned")
            self.wrong = {"web": {"ticket": policy.digest(["another", what])}}

    def test_what_somebody_changed_while_the_end_was_being_told(self):
        """Nothing was left of the session, and its supervisor had not said so yet. Greenlight is there all the time."""
        with self.working() as (h, run_id, where):
            change = f"told = supervisor.write; supervisor.write = lambda p, v: (str(p).endswith('.end') and open('{where}/code/a.txt', 'w').write('by hand'), told(p, v))"
            with self.supervised_with(change):
                a = self.implement(h, run_id)
            self.assertEqual((a["end"]["outcome"], a["end"]["reason"], (where / "code/a.txt").read_text()), ("interrupted", "its work was changed after it ended, and before that was written down", "by hand"))

    @staticmethod
    def same_size(where):
        st = os.stat(where / "code/a.txt")
        (where / "code/a.txt").write_text("CHANGED\n")
        os.utime(where / "code/a.txt", ns=(st.st_atime_ns, st.st_mtime_ns))

    def test_a_worktree_is_not_deleted_before_it_is_written_down_what_happened(self):
        """§9.2: a block whose checkpoint could not be written. The run can be closed, and its worktree stays until that is done."""
        with self.working() as (h, run_id, where):
            self.wrong = {"web": {"ticket": ("failed", None)}}
            self.sql("CREATE TRIGGER full BEFORE INSERT ON checkpoints BEGIN SELECT RAISE(ABORT, 'no room'); END")
            with self.assertRaisesRegex(sqlite3.IntegrityError, "no room"):
                self.next(h, run_id)
            h.release(run_id, "abandoned")
            for on in (lambda: worktrees.remove(h, run_id, self.env), lambda: self.next(h, run_id)):
                with self.nothing_moves(where), self.assertRaisesRegex(sqlite3.IntegrityError, "no room"):
                    on()
            self.sql("DROP TRIGGER full")
            self.assertEqual(worktrees.remove(h, run_id, self.env), ("removed", None))
            one, = self.kept(h, run_id)
            self.assertEqual((one["classification"], one["lease"]), ("BLOCKED", {"holder_pid": None, "expires_at": None}))

    def test_a_record_that_the_contract_does_not_allow(self):
        with self.working() as (h, run_id, _), unittest.mock.patch.dict(checkpoints.WRITTEN, IMPLEMENTED=""), self.assertRaisesRegex(ValueError, "next_action"):
            self.implement(h, run_id)
        self.assertEqual((self.sql("SELECT * FROM attempt_ends"), self.written(), self.sql("SELECT * FROM checkpoints")), ([], [], []))

    def test_an_interruption_and_a_block(self):
        """AC3. The reason for a block can name anything, so the checkpoint has words of its own."""
        run_id = self.crashed(None)
        with self.at("web") as h:
            self.assertEqual(self.next(h, run_id)["next"], "implement")
            one, = self.kept(h, run_id)
            self.assertEqual((one["classification"], one["phase"], one["attempt"], one["git"]["head_sha"], one["work"]["done"], one["work"]["commands"], one["usage"]["provider"], one["lease"]["holder_pid"], one["next_action"]),
                             ("INTERRUPTED", "IMPLEMENTING", 1, None, [], [], "none", None, "resume the run"))
            self.implement(h, run_id)
            self.wrong = {"web": {"ticket": ("failed", None)}}
            self.assertEqual(self.next(h, run_id), {"phase": "BLOCKED", "next": "person", "attempt": None, "checkpoint": self.kept(h, run_id)[-1]["checkpoint_id"]})
            _, two, three = self.kept(h, run_id)
            self.assertEqual((two["classification"], three["classification"], three["phase"], three["blockers"], three["usage"]), ("IMPLEMENTED", "BLOCKED", "BLOCKED", ["an approval of the claim could not be used"], two["usage"]))
            self.assertNotIn("synthetic failed", repr(three))
            self.assertEqual([c["previous_checkpoint_id"] for c in (one, two, three)], [None, one["checkpoint_id"], two["checkpoint_id"]])
            with self.nothing():
                self.assertEqual(self.next(h, run_id)["next"], "person")
        self.assertEqual(self.reconcile(), {"web": "blocked"})  # it was interrupted too, which changes nothing any more
        with self.at("web") as h, self.nothing():
            self.assertEqual(self.next(h, run_id)["next"], "person")

    def test_a_claim_without_criteria(self):
        """One from before B4. Nobody can say of it that nothing is pending."""
        with self.working() as (h, run_id, _):
            self.tampered(f"DELETE FROM claim_criteria WHERE run_id = '{run_id}'")
            with self.assertRaisesRegex(registry.InconsistentRecord, "no acceptance criteria on record"):
                self.implement(h, run_id)
            self.assertEqual((self.sql("SELECT * FROM attempt_ends"), self.written()), ([], []))

    def test_before_there_is_a_worktree(self):
        with self.working(made=False) as (h, run_id, _):
            pass
        self.reconcile()
        with self.at("web") as h:
            self.assertEqual(self.next(h, run_id), {"phase": "CLAIMED", "next": "prepare", "attempt": None, "checkpoint": self.kept(h, run_id)[0]["checkpoint_id"]})
            self.assertEqual((self.kept(h, run_id)[0]["phase"], self.kept(h, run_id)[0]["git"]["uncommitted"]), ("CLAIMED", CLEAN))

    def test_a_session_does_not_begin_before_the_interruption_is_written_down(self):
        run_id = self.crashed(None)
        with self.at("web") as h:
            h.go_on(run_id)
            self.implement(h, run_id)
            self.assertEqual([c["classification"] for c in self.kept(h, run_id)], ["INTERRUPTED", "IMPLEMENTED"])

    def test_what_cannot_be_written_down_did_not_happen(self):
        """AC1: the end of the attempt, the event and the checkpoint, or none of them. And then nothing goes on."""
        for table in ("attempt_ends", "events", "checkpoints"):
            with self.subTest(table), self.working() as (h, run_id, where):
                self.sql(f"CREATE TRIGGER full BEFORE INSERT ON {table}{' WHEN NEW.type = ' + repr('checkpoint.written') if table == 'events' else ''} BEGIN SELECT RAISE(ABORT, 'no room'); END")
                before = len(self.written())
                with self.assertRaisesRegex(sqlite3.IntegrityError, "no room"):
                    self.implement(h, run_id)
                self.assertEqual((len(self.written()), self.sql("SELECT * FROM checkpoints WHERE run_id = ?", run_id), self.sql("SELECT * FROM attempt_ends WHERE run_id = ?", run_id)), (before, [], []))
                for on in (lambda: self.next(h, run_id), lambda: self.implement(h, run_id, number=2)):
                    with self.assertRaisesRegex(sqlite3.IntegrityError, "no room"):
                        on()
                with self.refused("settle it first"):
                    h.release(run_id, "finished")
                self.sql("DROP TRIGGER full")
                self.assertEqual(self.next(h, run_id)["next"], "verify")
                h.release(run_id, "abandoned")
            self.wrong = {"web": {"ticket": policy.digest(["another", table])}}


class Evidence(Runs):
    def uncommitted(self, h, run_id):
        return worktrees.evidence(h, h.run(run_id), self.env).git["uncommitted"]

    def test_every_change_is_another_digest(self):
        """AC6: also those that keep the head, the counts, the size and the date."""
        with self.working() as (h, run_id, where):
            (where / "code/new.txt").write_text("new\n")
            (where / "code/a.txt").write_text("aaaa\n")
            seen, st = [self.uncommitted(h, run_id)], os.stat(where / "code/a.txt")
            self.assertEqual({k: v for k, v in seen[0].items() if "files" in k}, {"changed_files": 1, "untracked_files": 1})
            self.assertEqual(seen[0]["untracked_sha256"], "sha256:" + hashlib.sha256(f"code/new.txt {hashlib.sha256(b'new' + bytes([10])).hexdigest()}\n".encode()).hexdigest())  # as the contract says
            (where / "code/a.txt").write_text("bbbb\n")
            os.utime(where / "code/a.txt", ns=(st.st_atime_ns, st.st_mtime_ns))
            changes = {"mode": lambda: (where / "code/a.txt").chmod(0o755), "a new file": lambda: (where / "code/new.txt").write_text("wen\n"), "the name of it": lambda: os.rename(where / "code/new.txt", where / "code/other.txt"),
                       "a link": lambda: ((where / "link").unlink(), (where / "link").symlink_to("run.sh")), "the same link, to another place": lambda: ((where / "link").unlink(), (where / "link").symlink_to("a.sh")), "a deletion": lambda: (where / "run.sh").unlink(), "staged": lambda: self.git("add", "code/a.txt", cwd=where),
                       "staged, and changed back": lambda: (where / "code/a.txt").write_text("web 2\n"), "hidden from git": lambda: ((where / ".gitattributes").write_text("x\n"), self.git("update-index", "--assume-unchanged", ".gitattributes", cwd=where)),
                       "a new one, staged": lambda: self.git("add", "code/other.txt", cwd=where)}
            seen.append(self.uncommitted(h, run_id))
            for what, do in changes.items():
                with self.subTest(what):
                    do()
                    now = self.uncommitted(h, run_id)
                    self.assertNotIn(now, seen)
                    self.assertEqual(now, self.uncommitted(h, run_id))
                    seen.append(now)
            (where / "a.log").write_text("ignored\n")
            self.assertEqual(self.uncommitted(h, run_id), seen[-1])

    def test_what_the_contract_has_no_field_for(self):
        """The record says the same, and it is not the same work: a new program that nobody can start any more, and another branch or none at the same commit."""
        run_id = self.crashed(WORK, "echo '#!/bin/sh' > new.sh; chmod +x new.sh")
        where = self.place(run_id)
        with self.at("web") as h:
            for do, undo in ((lambda: (where / "new.sh").chmod(0o644), lambda: (where / "new.sh").chmod(0o755)), (lambda: self.git("checkout", "-q", "-b", "other", cwd=where), lambda: self.git("checkout", "-q", f"greenlight/12-{run_id}", cwd=where)),
                             (lambda: self.git("checkout", "-q", "--detach", cwd=where), lambda: self.git("checkout", "-q", f"greenlight/12-{run_id}", cwd=where))):
                self.assertEqual(self.next(h, run_id)["next"], "verify")
                do()
                self.assertEqual(self.next(h, run_id)["next"], "implement")
                self.assertEqual(worktrees.evidence(h, h.run(run_id), self.env).git, self.kept(h, run_id)[0]["git"])
                undo()

    def test_a_link_in_the_place_of_a_directory(self):
        """What was in the directory is gone, wherever the link leads: here to something that never ends, and that would be read."""
        with self.working() as (h, run_id, where):
            outside = self.tmp / "outside"
            outside.mkdir()
            os.mkfifo(outside / "a.txt")
            shutil.rmtree(where / "code")
            (where / "code").symlink_to(outside)
            first = self.uncommitted(h, run_id)
            (outside / "a.txt").unlink()
            (outside / "a.txt").write_text("web 2\n")
            self.assertEqual(self.uncommitted(h, run_id), first)

    def test_a_submodule_of_the_project(self):
        """It is in the commit of the claim, as an empty directory. Git would not say what somebody puts in it."""
        inner, checkout = self.tmp / "inner", self.tmp / "dev/web"
        self.git("init", "-q", str(inner))
        self.git("commit", "-q", "--allow-empty", "-m", "x", cwd=inner)
        self.git("checkout", "-q", "-f", "main", cwd=checkout)
        self.git("update-index", "--add", "--cacheinfo", f"160000,{self.git('rev-parse', 'HEAD', cwd=inner)},sub", cwd=checkout)
        self.git("commit", "-q", "-m", "a submodule", cwd=checkout)
        self.bases["web"] = self.git("rev-parse", "HEAD", cwd=checkout)
        with self.working() as (h, run_id, where):
            (where / "sub/x").write_text("x")
            with self.nothing(), self.assertRaisesRegex(worktrees.WorktreeError, "another repository"):
                self.implement(h, run_id)
            (where / "sub/x").unlink()
            self.implement(h, run_id)
            self.assertEqual(self.next(h, run_id)["next"], "verify")
            seen = self.kept(h, run_id)[0]["git"]
            (where / "sub").rmdir()  # git says nothing about that either
            self.assertEqual((self.next(h, run_id)["next"], worktrees.evidence(h, h.run(run_id), self.env).git), ("implement", seen))
            (where / "sub").symlink_to(inner)
            with self.assertRaisesRegex(worktrees.WorktreeError, "another repository"):
                self.next(h, run_id)
            (where / "sub").unlink()
            (where / "sub").mkdir()
            self.assertEqual(self.next(h, run_id)["next"], "verify")
            (where / "sub/x").write_text("x")
            with self.nothing(), self.assertRaisesRegex(worktrees.WorktreeError, "another repository"):  # nor for whoever does not ask what comes next
                self.implement(h, run_id, number=2)
            with self.assertRaisesRegex(worktrees.WorktreeError, "another repository"):
                self.next(h, run_id)

    def test_what_is_only_staged(self):
        """The files are as in the commit, and the index is not: somebody's work is there too."""
        with self.working() as (h, run_id, where):
            (where / "code/a.txt").write_text("staged\n")
            (where / "new.txt").write_text("new\n")
            self.git("add", "-A", cwd=where)
            self.assertEqual([self.uncommitted(h, run_id)[k] for k in ("changed_files", "untracked_files", "untracked_sha256")], [2, 0, None])
            self.git("reset", "-q", "new.txt", cwd=where)
            (where / "new.txt").unlink()
            (where / "code/a.txt").write_text("web 2\n")
            now = self.uncommitted(h, run_id)
            self.assertEqual((now["changed_files"], now["diff_sha256"] is None), (1, False))
            self.git("reset", "-q", cwd=where)
            self.assertEqual(self.uncommitted(h, run_id), CLEAN)

    def test_looking_changes_nothing(self):
        """AC7: committed, staged, uncommitted, untracked and ignored work."""
        run_id = self.crashed(WORK, COMMIT, "echo staged > code/s.txt; git add code/s.txt; echo more >> code/a.txt; echo x > code/u.txt; echo y > z.log")
        with self.nothing_moves(self.place(run_id), self.tmp / "dev"), self.at("web") as h:
            for _ in range(3):
                self.assertEqual(self.next(h, run_id)["next"], "verify")
        self.assertFalse(self.mark.exists())  # and no program that a configuration names was started

    def test_a_name_in_a_worktree(self):
        with self.working() as (h, run_id, where):
            for n in ("line\nbreak", "space and ü", "-f", ":(glob)x"):
                (where / n).write_text(n)
            self.assertEqual(self.uncommitted(h, run_id)["untracked_files"], 4)
            self.assertEqual(self.uncommitted(h, run_id), self.uncommitted(h, run_id))

    def test_nothing_that_somebody_chose_is_in_it(self):
        """AC8: no name or content of a file, no prompt, nothing that was printed, no value of the environment."""
        secret = test_providers.Attempt.SECRET
        self.worker.env["CANARY"] = secret
        said = claude(result=secret, session_id=test_providers.Attempt.ID)
        with self.working() as (h, run_id, _):
            for n, work in ((1, "false"), (2, f"echo {secret} > code/{secret}.txt; git add -A; git commit -q -m {secret}; echo {secret} > {secret}")):
                self.do(h, run_id, n, self.says(said, work, f"echo {secret} >&2"))
            self.next(h, run_id)
        self.crashed_with = self.reconcile()
        with self.at("web") as h:
            self.next(h, run_id)
            self.wrong = {"web": RuntimeError(f"{secret} at /home/canary")}
            self.next(h, run_id)
            self.assertEqual([c["classification"] for c in self.kept(h, run_id)], ["IMPLEMENTED", "INTERRUPTED", "BLOCKED"])
        rows = repr(self.sql("SELECT * FROM checkpoints") + self.sql("SELECT * FROM events"))
        for word in ("anary", test_providers.Attempt.ID, str(self.tmp), "CANARY"):
            self.assertNotIn(word, rows)


class Chain(Runs):
    def test_they_are_only_added(self):
        """AC4: and the same fact twice is the first one."""
        run_id = self.crashed()
        with self.at("web") as h:
            self.next(h, run_id)
            first = self.kept(h, run_id)
            with self.nothing():
                attempts.settle(h, run_id, self.env)
                checkpoints.noted(h, run_id, attempts.of(h.store.db, run_id), self.env)
            self.assertEqual(self.kept(h, run_id), first)
        for t in ("events", "checkpoints"):
            key = "event_id" if t == "events" else "seq"
            for change in (f"UPDATE {t} SET recorded_at = 'x'", f"DELETE FROM {t}", f"INSERT OR REPLACE INTO {t} SELECT * FROM {t}", f"INSERT OR REPLACE INTO {t} SELECT {', '.join('NULL' if c == key else c for c in self.columns(t))} FROM {t}"):
                with self.subTest(change), self.nothing(), self.assertRaisesRegex(sqlite3.IntegrityError, "append-only"):
                    self.sql(change)

    def columns(self, table):
        return [c[1] for c in self.sql(f"PRAGMA table_info({table})")]

    def test_what_does_not_add_up(self):
        """AC4, AC9: then none of them is used, and no older one in its place. Nothing is written either."""
        def put(path, value):
            def change(doc):
                *at, last = path.split(".")
                for k in at:
                    doc = doc[k]
                doc[last] = value
            return change
        other, run_id = "sha256:" + "9" * 64, self.crashed()
        with self.at("web") as h:
            self.next(h, run_id)
        whole = self.saved()
        for what, how in {
                "it says that it was verified": lambda: [self.rewritten(put("classification", "VERIFIED")), "UPDATE checkpoints SET classification = 'VERIFIED'"], "that it authorizes": lambda: [self.rewritten(put("authorizes_transition", True))],
                "a gate that nobody passed": lambda: [self.rewritten(put("gates.ci", "pass"))], "another phase": lambda: [self.rewritten(put("phase", "MERGED"))], "another commit to begin with": lambda: [self.rewritten(put("git.base_sha", "1" * 40))],
                "another branch": lambda: [self.rewritten(put("git.branch", "main"))], "another worktree": lambda: [self.rewritten(put("git.worktree_id", "12-other"))], "another ticket": lambda: [self.rewritten(put("ticket.issue", 13))],
                "another text of it": lambda: [self.rewritten(put("ticket.spec_hash", other))], "another configuration": lambda: [self.rewritten(put("config_hash", other))], "another policy": lambda: [self.rewritten(put("policy_hash", other))],
                "another repository": lambda: [self.rewritten(put("repo", "github.com/synthetic/api"))], "another attempt": lambda: [self.rewritten(put("attempt", 2))], "another key": lambda: [self.rewritten(put("idempotency_key", "x"))],
                "another time": lambda: [self.rewritten(put("created_at", "2020-01-01T00:00:00Z"))], "a field more": lambda: [self.rewritten(put("approved", True))], "no JSON": lambda: ["UPDATE checkpoints SET record_json = '{'"],
                "other approvals": lambda: ["UPDATE checkpoints SET ticket_approval = 'x'"], "another approval of the project": lambda: ["UPDATE checkpoints SET project_approval = 'x'"], "its event is gone": lambda: ["PRAGMA foreign_keys = OFF", "DELETE FROM events"],
                "only its event is gone": lambda: ["PRAGMA foreign_keys = OFF", "DELETE FROM events WHERE type = 'checkpoint.written'"], "it points to an event of another kind": lambda: ["UPDATE checkpoints SET event_id = (SELECT event_id FROM events WHERE type = 'usage.observed') WHERE classification = 'IMPLEMENTED'"],
                "another commit of the ledger": lambda: [f"UPDATE checkpoints SET ledger_commit = '{'9' * 40}'"], "the one of the claim, and not of its attempt": lambda: [f"UPDATE attempts SET ledger_commit = '{'2' * 40}'"],
                "an attempt more before it": lambda: [self.rewritten(put("work.done", ["attempt 1: done", "attempt 2: done"]))], "none before it": lambda: [self.rewritten(put("work.done", []))], "fewer than there were": lambda: [self.rewritten(put("work.done", []), classification="INTERRUPTED")], "it ended otherwise": lambda: [self.rewritten(put("work.done", ["attempt 1: failed"]))],
                "its event says something else": lambda: [self.rewritten(put("payload.classification", "MERGED"), "events")], "an event of another run": lambda: ["UPDATE events SET run_id = 'x'"], "an event of another kind": lambda: ["UPDATE events SET type = 'gate.decision'"],
                "it is gone, and its event is there": lambda: ["PRAGMA foreign_keys = OFF", "DELETE FROM checkpoints"], "both are gone": lambda: ["PRAGMA foreign_keys = OFF", "DELETE FROM checkpoints", "DELETE FROM events"],
                "the first is gone": lambda: ["PRAGMA foreign_keys = OFF", "DELETE FROM events WHERE event_id = (SELECT min(event_id) FROM checkpoints)", "DELETE FROM checkpoints WHERE seq = (SELECT min(seq) FROM checkpoints)"], "only the two of it are gone": lambda: ["PRAGMA foreign_keys = OFF", "DELETE FROM checkpoints", "DELETE FROM events WHERE type = 'checkpoint.written'"],
                "two that follow the same one": lambda: ["DROP TABLE IF EXISTS copy", "UPDATE checkpoints SET previous_checkpoint_id = NULL"], "the attempt did not end so": lambda: ["UPDATE attempt_ends SET outcome = 'failed'"],
                "there was no such interruption": lambda: [("UPDATE claim_events SET reason = reason",), self.rewritten(put("idempotency_key", "x"), classification="INTERRUPTED")]}.items():
            with self.subTest(what):
                self.restore(whole)
                self.tampered(*how())
                with self.at("web") as h:
                    with self.nothing(), self.assertRaisesRegex(registry.InconsistentRecord, "checkpoint"):
                        self.next(h, run_id)
                    h.reconcile()
                    h.go_on(run_id)
                    with self.nothing(), self.assertRaisesRegex(registry.InconsistentRecord, "checkpoint"):  # nor by whoever does not ask what comes next
                        self.implement(h, run_id, number=2)

    def test_next_to_the_rest_of_the_journal(self):
        """A run has many other events, and none of them is one of a checkpoint without its record. Each says where the approvals were found for its last attempt, or for the claim before there was one."""
        run_id = self.crashed(None)
        with self.at("web") as h:
            self.heads = "2" * 40, self.heads[1]  # the ledger went on after the claim
            self.next(h, run_id)
            self.heads = "3" * 40, self.heads[1]
            self.implement(h, run_id, "exit 3")
            self.heads = "4" * 40, self.heads[1]
            self.implement(h, run_id, number=2)
        self.reconcile()
        with self.at("web") as h:
            self.next(h, run_id)
            kept = self.kept(h, run_id)
        self.assertEqual([(c["classification"], c["work"]["done"], c["attempt"]) for c in kept], [("INTERRUPTED", [], 1), ("IMPLEMENTED", ["attempt 1: failed", "attempt 2: done"], 2), ("INTERRUPTED", ["attempt 1: failed", "attempt 2: done"], 2)])
        self.assertEqual([c for c, in self.sql("SELECT ledger_commit FROM checkpoints ORDER BY seq")], [LEDGER_COMMIT, "4" * 40, "4" * 40])
        self.assertGreater(len(self.sql("SELECT * FROM events WHERE run_id = ?", run_id)), 10)
        for n, wrong in ((1, "2" * 40), (1, "3" * 40), (2, LEDGER_COMMIT), (2, "3" * 40), (3, LEDGER_COMMIT)):  # each is a commit that the run has seen, and not where this one says
            with self.subTest(n, wrong=wrong):
                whole = self.saved()
                self.tampered(("UPDATE checkpoints SET ledger_commit = ? WHERE seq = ?", (wrong, n)))
                with self.at("web") as h, self.nothing(), self.assertRaisesRegex(registry.InconsistentRecord, "where the approvals were found"):
                    self.next(h, run_id)
                self.restore(whole)

    def test_an_end_that_cannot_be_read(self):
        run_id = self.crashed()
        self.tampered("UPDATE attempt_ends SET result_json = '{'")
        with self.at("web") as h, self.nothing(), self.assertRaisesRegex(registry.InconsistentRecord, "attempt 1 of .* cannot be read"):
            self.next(h, run_id)

    def test_nothing_is_added_to_what_does_not_add_up(self):
        """Also when somebody only wants to know how the last attempt ended."""
        run_id = self.crashed(None)
        with self.at("web") as h, unittest.mock.patch.object(attempts, "settle", side_effect=[None, KeyboardInterrupt]), contextlib.suppress(KeyboardInterrupt):
            h.go_on(run_id)
            self.implement(h, run_id)
        self.tampered("UPDATE checkpoints SET ticket_approval = 'x'")
        self.reconcile()
        with self.at("web") as h, self.nothing(), self.assertRaisesRegex(registry.InconsistentRecord, "checkpoints"):
            attempts.settle(h, run_id, self.env)

    def test_another_project_is_not_stopped_by_it(self):
        run_id, other = self.crashed(), self.crashed(alias="api")
        self.tampered(("UPDATE checkpoints SET record_json = '{' WHERE run_id = ?", (run_id,)))
        with self.at("api") as h:
            self.assertEqual(self.next(h, other)["next"], "verify")


class Resume(Runs):
    def test_each_step(self):
        """AC5: from what was observed, and nothing else."""
        with self.working(made=False) as (h, run_id, where):
            def step():
                said = self.next(h, run_id)
                self.assertEqual(self.next(h, run_id), said)
                return said["phase"], said["next"], said["attempt"]
            self.assertEqual(step(), ("CLAIMED", "prepare", None))
            worktrees.create(h, run_id, self.env)
            self.assertEqual(step(), ("IMPLEMENTING", "implement", 1))
            self.implement(h, run_id, "exit 3")
            self.assertEqual(step(), ("IMPLEMENTING", "implement", 2))
            self.implement(h, run_id, "true", number=2)  # it is done, it says, and there is nothing
            self.assertEqual(step(), ("IMPLEMENTING", "implement", 3))
            self.implement(h, run_id, number=3)
            self.assertEqual(step(), ("IMPLEMENTED", "verify", None))
            self.assertEqual(self.next(h, run_id)["checkpoint"], self.kept(h, run_id)[-1]["checkpoint_id"])
            h.release(run_id, "abandoned")
            with self.nothing():
                self.assertEqual(self.next(h, run_id), {"phase": None, "next": None, "attempt": None, "checkpoint": self.kept(h, run_id)[-1]["checkpoint_id"]})

    def test_when_no_attempt_is_left(self):
        """What comes next is not a step that would be refused."""
        with self.working() as (h, run_id, where):
            for n in (1, 2):
                self.implement(h, run_id, "exit 3", number=n)
            self.implement(h, run_id, number=3)
            self.assertEqual(self.next(h, run_id)["next"], "verify")
            (where / "code/a.txt").write_text("by hand\n")
            self.assertEqual(self.next(h, run_id), {"phase": "FAILED", "next": "person", "attempt": None, "checkpoint": self.kept(h, run_id)[-1]["checkpoint_id"]})

    def test_the_same_facts_give_the_same_step(self):
        """AC5: whoever asks, how often and when. The clock, the process and the text of a reason are no facts."""
        run_id = self.crashed(WORK, COMMIT, "echo more > code/more.txt")
        said = []
        for later in (0, 10, 10_000_000):
            self.clock += later
            self.reconcile()
            r, w = os.pipe()
            pid = os.fork()
            if pid == 0:
                with contextlib.suppress(BaseException), self.at("web") as h:
                    os.write(w, json.dumps(self.next(h, run_id)).encode())
                os._exit(0)
            os.close(w)
            with os.fdopen(r) as f:
                said.append(json.loads(f.read()))
            os.waitpid(pid, 0)
        self.assertEqual(said, [said[0]] * 3)
        self.assertEqual((said[0]["phase"], said[0]["next"]), ("IMPLEMENTED", "verify"))

    def test_nobody_has_to_reconcile_before(self):
        """The one before is gone, and its lease still has its name. Or it was this process, and it was late."""
        with self.working() as (h, run_id, _):
            self.implement(h, run_id)
        with self.at("web") as h:
            self.assertEqual(self.next(h, run_id)["next"], "verify")
            self.clock += leases.SECONDS
            self.assertEqual(self.next(h, run_id)["next"], "verify")
            self.assertEqual([c["classification"] for c in self.kept(h, run_id)], ["IMPLEMENTED", "INTERRUPTED", "INTERRUPTED"])

    def test_a_step_that_is_done_is_not_repeated(self):
        """AC6: not even when it is asked for as a new attempt."""
        run_id = self.crashed("echo x >> $HOME/times", WORK)
        for _ in range(2):
            self.reconcile()
            with self.at("web") as h:
                self.next(h, run_id)
                with self.nothing(), self.assertRaisesRegex(registry.Conflict, "attempt 1 implemented it"):
                    self.implement(h, run_id, "echo x >> $HOME/times", number=2)
        self.assertEqual((self.worker_home / "times").read_text(), "x\n")

    def test_somebody_puts_it_back_while_the_next_attempt_is_prepared(self):
        """AC6: it was stale when the attempt was asked for, and is not when the session would begin."""
        run_id = self.crashed("echo x >> $HOME/times", WORK)
        file = self.place(run_id) / "code/a.txt"
        file.write_text("by hand\n")
        with self.at("web") as h:
            self.assertEqual(self.next(h, run_id)["next"], "implement")
            with unittest.mock.patch.dict(self.env, LOAD_CHECK=self.program("restores", f"echo changed > {file}")), self.assertRaisesRegex(registry.Conflict, "attempt 1 implemented it"):
                self.implement(h, run_id, "echo x >> $HOME/times", number=2)
            self.assertEqual((len(attempts.of(h.store.db, run_id)), self.next(h, run_id)["next"]), (1, "verify"))
            file.write_text("by hand\n")
            self.during = lambda: file.write_text("changed\n")  # while the approvals are asked for
            with self.assertRaisesRegex(registry.Conflict, "attempt 1 implemented it"):
                self.implement(h, run_id, "echo x >> $HOME/times", number=2)
            self.assertEqual(len(attempts.of(h.store.db, run_id)), 1)
        self.assertEqual((self.worker_home / "times").read_text(), "x\n")

    program = test_providers.Limits.program

    def test_what_changes_right_before_the_session(self):
        """AC5: the approvals were found, the worktree is looked at once more, and only then the attempt is recorded. What is asked for again finds what is so now."""
        def another_ledger():
            """A revocation. Another project is the first that sees it."""
            self.heads, self.wrong = ("5" * 40, self.heads[1]), {"web": {"ticket": ("failed", None)}}
            with self.at("api") as h, self.assertRaises(leases.Held):  # what it has seen counts, also if it gets no place
                h.claim(ids.new_run_id(), 12)

        def doctor():
            with self.store() as s:
                s.record_doctor(s.get("web"), ["synthetic"])
        whole, heads = self.saved(), self.heads
        for what, look, change, words in (("the ledger", 2, another_ledger, "seen of the ledger changed"), ("the project", 2, doctor, "the project changed"), ("its configuration", 2, lambda: self.limit(max_attempts=2), "the project changed"),
                                          ("a file of the policy, or the overrides", 2, lambda: setattr(self, "reread", (["overrides: drift"], [])), "overrides: drift"), ("a file that cannot be read", 2, lambda: setattr(self, "reread", ([], ["cannot be read"])), "cannot be read"),
                                          ("its configuration, before they were asked for", 1, lambda: self.limit(max_attempts=2), "not the one of the claim")):
            with self.subTest(what):
                self.restore(whole)
                self.reread, self.heads, self.wrong = ([], []), heads, {}
                run_id = self.crashed("echo x >> $HOME/times", WORK)
                (self.place(run_id) / "code/a.txt").write_text("by hand\n")
                looks = []

                def looked(*a, real=attempts._not_again):
                    looks.append(real(*a))
                    if len(looks) == look:  # the second is the one after the approvals
                        change()
                with self.at("web") as h:
                    self.assertEqual(self.next(h, run_id)["next"], "implement")
                    with unittest.mock.patch.object(attempts, "_not_again", looked), self.assertRaisesRegex(registry.RegistryError, words):
                        self.implement(h, run_id, "echo x >> $HOME/times", number=2)
                    self.assertEqual((len(looks), len(attempts.of(h.store.db, run_id))), (2, 1))
                    if what == "the ledger":
                        with self.assertRaises(leases.Blocked):
                            self.implement(h, run_id, number=2)
                    h.release(run_id, "abandoned")
                self.assertEqual((self.worker_home / "times").read_text(), "x\n")
                (self.worker_home / "times").unlink()
        self.restore(whole)
        with self.working() as (h, run_id, _):  # it is one transaction, so nothing fits between looking and recording
            said = []
            h.ask = lambda *a, ask=h.ask: (*ask(*a)[:2], lambda: said.append("the files") or self.reread)
            h.store.db.set_trace_callback(said.append)
            self.implement(h, run_id)
            h.store.db.set_trace_callback(None)
        said = said[:next(n for n, s in enumerate(said) if s.startswith("INSERT INTO attempts "))]
        self.assertEqual([s for s in said if s in ("BEGIN IMMEDIATE", "the files", "COMMIT", "ROLLBACK")][-2:], ["BEGIN IMMEDIATE", "the files"])

    def test_a_checkpoint_that_is_stale(self):
        """AC6, AC7: somebody changed the work after it was written down. It proves nothing any more, and what they did stays."""
        for what, do in {"a file": lambda w: (w / "code/a.txt").write_text("by hand\n"), "a new one": lambda w: (w / "mine.txt").write_text("mine\n"), "a commit": lambda w: (self.git("add", "-A", cwd=w), self.git("commit", "-q", "-m", "x", cwd=w))}.items():
            with self.subTest(what):
                run_id = self.crashed()
                where = self.place(run_id)
                do(where)
                with self.at("web") as h:
                    with self.nothing_moves(where):
                        said = self.next(h, run_id)
                    self.assertEqual((said["phase"], said["next"], said["attempt"]), ("IMPLEMENTING", "implement", 2))
                    files = {n: f for n, f in self.files(where).items() if f[-1] is not None and not n.startswith(".git")}
                    self.implement(h, run_id, "echo again > code/again.txt", number=2)
                    self.assertLessEqual(files.items(), self.files(where).items())
                    self.assertEqual((self.next(h, run_id)["next"], [c["idempotency_key"].rpartition(":")[2] for c in self.kept(h, run_id) if c["classification"] == "IMPLEMENTED"]), ("verify", ["IMPLEMENTED-1", "IMPLEMENTED-2"]))
                    h.release(run_id, "abandoned")
                self.wrong = {"web": {"ticket": policy.digest(["another", what])}}

    def test_a_checkpoint_is_no_approval(self):
        """AC9: the approvals are asked for again before anything goes on, and what a checkpoint says does not count."""
        run_id = self.crashed()
        with self.at("web") as h:
            self.asked.clear()
            self.next(h, run_id)
            self.assertEqual(self.asked, [("web", 12, True)])
            self.wrong = {"web": {"ticket": ("failed", None)}}
            self.assertEqual(self.next(h, run_id)["next"], "person")
            self.wrong = {}
            self.assertEqual(self.next(h, run_id)["next"], "person")  # and it does not come back
            with self.assertRaises(leases.Blocked):
                h.release(run_id, "finished")

    def test_something_is_alive(self):
        """§9.4: nothing goes on, and nothing is written, until it is proved that it has ended."""
        run_id = self.run_until_killed(self.WORK, "core")
        while self.reconcile() == {"web": "held"}:
            time.sleep(0.05)
        (self.artifacts(run_id) / "1.processes").write_text("{")
        with self.at("web") as h:
            with self.nothing(), self.assertRaises(leases.Alive):
                self.next(h, run_id)
            h.confirm(run_id, "looked: nothing is left")
            self.assertEqual((self.next(h, run_id)["next"], [c["classification"] for c in self.kept(h, run_id)]), ("implement", ["INTERRUPTED"] * 2))  # its session, and who was at work

    run_until_killed, WORK = test_providers.Children.run_until_killed, test_providers.Children.WORK

    def test_a_worktree_that_cannot_be_used(self):
        run_id = self.crashed()
        where = self.place(run_id)
        self.git("config", "core.pager", "x", cwd=where)
        with self.nothing_moves(where), self.at("web") as h, self.assertRaisesRegex(worktrees.WorktreeError, "configuration"):
            self.next(h, run_id)

    def test_only_the_holder(self):
        run_id = self.crashed()
        with self.at("web") as h:
            pass
        with self.nothing(), self.assertRaisesRegex(registry.RegistryError, "was let go"):
            self.next(h, run_id)


class Killed(Runs):
    """AC11: the process is killed, or the disk fails, before and after each write. Then the next one asks what to do."""

    def child(self, action, n, do):
        """What became of do(point's owner) in another process, where `action` happens at the n-th point: its exit code, or the number of points."""
        pid = os.fork()
        if pid:
            return os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])
        code, count, on = 99, [0], [False]

        def point():
            if on[0]:
                count[0] += 1
                if count[0] == n:
                    if action == "kill":
                        os.kill(os.getpid(), signal.SIGKILL)
                    raise sqlite3.OperationalError("disk I/O error")

        class Connection(sqlite3.Connection):
            def execute(self, sql, *a):
                if sql.startswith(("SELECT", "PRAGMA", "CREATE")) or sql in ("BEGIN", "ROLLBACK", "BEGIN IMMEDIATE"):
                    return super().execute(sql, *a)
                if sql == "COMMIT":
                    point()
                out = super().execute(sql, *a)
                point()
                return out
        try:
            real = sqlite3.connect
            with unittest.mock.patch.object(registry.sqlite3, "connect", lambda *a, **kw: real(*a, factory=Connection, **kw)), self.at("web") as h:
                h.reconcile()
                on[0] = True
                try:
                    do(h)
                    code = 100 + count[0]
                except sqlite3.OperationalError:
                    code = 98
        finally:
            os._exit(code)

    def every_point(self, run_id, after):
        """Resuming a run is stopped at each of its points, always from the same beginning. after(run_id) looks at what is left. Returns how many points there are."""
        clock, whole = self.clock, self.saved()
        for action in ("kill", "error"):
            n = 0
            while True:
                n += 1
                self.clock = clock
                self.restore(whole)
                said = self.child(action, n, lambda h: self.next(h, run_id))
                with self.subTest(action, n=n):
                    self.assertIn(said, (-signal.SIGKILL if action == "kill" else 98, 100 + n - 1))
                    after(run_id)
                if said >= 100:
                    break
        return n - 1

    def ended(self):
        """A run whose session ended well, and nobody wrote that down."""
        with self.working() as (h, run_id, _):
            with unittest.mock.patch.object(attempts, "settle", side_effect=[None, KeyboardInterrupt]), contextlib.suppress(KeyboardInterrupt):
                self.implement(h, run_id, "echo x >> $HOME/times", WORK)
        self.assertEqual(self.sql("SELECT * FROM attempt_ends WHERE run_id = ?", run_id), [])
        return run_id

    def looked_at(self, run_id):
        """All of it is there or nothing, the next process brings it to its end, and the work is as the provider left it."""
        ends, events, kept = (self.sql(f"SELECT * FROM {t} WHERE run_id = ?", run_id) for t in ("attempt_ends", "events", "checkpoints"))
        told = [json.loads(e[5]) for e in events]
        implemented = any('"IMPLEMENTED"' in repr(c) for c in kept)
        self.assertEqual((bool(ends), [e["event_id"] for e in told if e["type"] == "checkpoint.written"]), (implemented, [c[3] for c in kept]))
        self.assertEqual(([e["type"] for e in told].count("usage.observed"), [e["payload"].get("to") for e in told].count("IMPLEMENTED")), (implemented, implemented))
        where = self.place(run_id)
        self.clock += 3 * leases.SECONDS
        self.reconcile()
        with self.nothing_moves(where, self.worker_home), self.at("web") as h:  # and nothing was done again
            said = self.next(h, run_id)
            self.assertEqual((said["phase"], said["next"]), ("IMPLEMENTED", "verify"))
            self.assertEqual(self.next(h, run_id), said)
            classes = [c["classification"] for c in self.kept(h, run_id)]
            self.assertEqual((classes.count("IMPLEMENTED"), len({c["idempotency_key"] for c in self.kept(h, run_id)})), (1, len(classes)))
            h.release(run_id, "abandoned")
        self.assertEqual((self.worker_home / "times").read_text(), "x\n")

    def test_while_it_is_resumed(self):
        self.assertEqual(self.every_point(self.ended(), self.looked_at), 20)

    def test_while_a_block_is_written_down(self):
        def after(run_id):
            self.clock += 3 * leases.SECONDS
            self.reconcile()
            with self.at("web") as h:
                self.assertEqual(self.next(h, run_id)["next"], "person")
                self.assertEqual([c["classification"] for c in self.kept(h, run_id)].count("BLOCKED"), 1)
                h.release(run_id, "abandoned")
        run_id = self.crashed()
        with self.at("web") as h:
            self.next(h, run_id)
        self.wrong = {"web": {"ticket": ("failed", None)}}
        self.assertEqual(self.every_point(run_id, after), 18)


class Apart(unittest.TestCase):
    """AC9, AC10: who reads a checkpoint, and that it has nothing to do with the notes of a person's session."""
    CODE = {p.stem: p.read_text(encoding="utf-8") for p in pathlib.Path(greenlight_core.__file__).parent.glob("*.py")}

    def imports(self, name):
        return {a.name for node in ast.walk(ast.parse(self.CODE[name])) if isinstance(node, (ast.Import, ast.ImportFrom)) for a in node.names}

    def test_who_reads_them(self):
        """What decides on an approval, on who may work, or on a release does not even know them. The worktrees only ask that what happened is written down before one is made or deleted."""
        self.assertEqual({n for n in self.CODE if "checkpoints" in self.imports(n)}, {"attempts", "resume", "review", "verification", "worktrees", "views"})
        self.assertEqual(set(re.findall(r"\bcheckpoints\.(\w+)\(", self.CODE["views"])), {"of", "implements"})  # read the chain and classify existing attempts only
        self.assertEqual({n for n in self.CODE if "views" in self.imports(n) or "dashboard" in self.imports(n)}, {"dashboard", "cli"})
        self.assertEqual(set(re.findall(r"\bcheckpoints\.(\w+)\(", self.CODE["worktrees"])), {"noted"})
        self.assertEqual({n for n in self.CODE if "resume" in self.imports(n)}, {"review", "verification"})  # no command uses it yet
        for table, whose in (("checkpoints", {"checkpoints"}), ("events", {"journal", "registry"})):  # the registry makes the tables, and the rules of the database about them
            self.assertEqual({n for n, text in self.CODE.items() if re.search(rf"(FROM|INTO|JOIN|UPDATE) {table}\b", text)}, whose)

    def test_no_note_of_a_session(self):
        for n, text in self.CODE.items():
            for word in ("salvar", "retomar", "bsidian", "session-checkpoints", "vault"):
                self.assertNotIn(word, text, n)


del Sessions  # what it is made of runs in its own module
if __name__ == "__main__":
    unittest.main()
