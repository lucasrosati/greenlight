"""Local private notes from committed Greenlight checkpoints (C5, #91)."""
import ast
import datetime
import fcntl
import hashlib
import json
import os
import select
import shutil
import subprocess
import unittest

from support import CLI, PYTHON, ROOT
from test_checkpoints import Runs
from test_review import PASS, Reviewing, answer, finding


# Inject the interruption at the actual publication boundary in a separate
# interpreter. This keeps faults out of the adapter and out of other tests.
CHILD = """
import fcntl, os, sys
sys.path.insert(0, sys.argv[1])
from greenlight_core import cli

cut = sys.argv[2]
link, flock, fsync = os.link, fcntl.flock, os.fsync
count = 0

def publish(src, dst, **kw):
    global count
    count += 1
    if cut == "before":
        os._exit(71)
    if cut == "pause":
        print("ready", flush=True)
        assert sys.stdin.readline() == "go\\n"
    if cut == "partial" and count == 2:
        raise OSError("private canary")
    link(src, dst, **kw)
    if cut == "after":
        os._exit(72)

def lock(fd, flags):
    try:
        flock(fd, flags)
    except BlockingIOError:
        if cut == "contend":
            print("waiting", flush=True)
            fcntl.flock = flock
        raise

def sync(fd):
    fsync(fd)
    if count and cut == "lost-sync":
        raise OSError("private disk error")
    if cut == "moved" and not os.path.isdir(fd):
        print("written", flush=True)
        assert sys.stdin.readline() == "go\\n"

def replace_metadata(name, flags, *args, **kw):
    if name == "project.json":
        os.open = original_open
        directory = kw["dir_fd"]
        with os.fdopen(original_open(name, os.O_RDONLY, dir_fd=directory), "rb") as source:
            contents = source.read()
        with os.fdopen(original_open(".new", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory), "wb") as new:
            new.write(contents)
        os.replace(".new", name, src_dir_fd=directory, dst_dir_fd=directory)
    return original_open(name, flags, *args, **kw)

if cut == "no-list":
    original_listdir = os.listdir
    def denied(path):
        if getattr(path, "name", None) == ".git":
            raise PermissionError("PRIVATE-CANARY")
        return original_listdir(path)
    os.listdir = denied
if cut == "scratch":
    from greenlight_core import leases
    leases.history = lambda *args, **kw: os._exit(73)
if cut == "metadata":
    original_open, os.open = os.open, replace_metadata
os.link, fcntl.flock, os.fsync = publish, lock, sync
sys.exit(cli.main(sys.argv[3:]))
"""


class PrivateFixture:
    def setUp(self):
        super().setUp()
        self.home = self.tmp / "home"
        self.home.chmod(0o700)
        self.private = self.home / ".local/share/session-checkpoints"
        for path in (self.home / ".local", self.home / ".local/share"):
            path.mkdir(mode=0o700, exist_ok=True)
        self.projects = {}
        for alias in ("web", "api"):
            repo = self.checkout(alias)
            self.git("remote", "add", "origin", f"https://github.com/synthetic/{alias}.git", cwd=repo)
            common = repo / ".git"
            mount = next(p for p in (common, *common.parents) if os.path.ismount(p))
            suffix = hashlib.sha256(f"{mount}\0{common.stat().st_ino}".encode()).hexdigest()[:12]
            key = f"{repo.name}-{suffix}"
            project = self.private / "projects" / key
            self.projects[alias] = project
            for directory in (self.private, self.private / "projects", project, project / "sessions"):
                directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            info = project / "project.json"
            info.write_text(json.dumps({"project_id": key, "root": str(repo), "sync": False, "also": []}))
            info.chmod(0o600)
        (self.db.parent / "config.json").write_text(json.dumps({"schema_version": 1, "authorized_roots": [str(self.tmp / "dev")]}))
        self.local = {**self.env, "GREENLIGHT_HOME": str(self.db.parent), "GREENLIGHT_PYTHON": PYTHON, "TMPDIR": str(self.tmp / "tmp")}

    def checkout(self, alias):
        return self.tmp / "dev" / alias

    def interrupted_run(self, alias="web"):
        run = self.interrupted(alias)
        with self.at(alias) as h:
            self.assertEqual(self.next(h, run)["next"], "prepare")
            one, = self.kept(h, run)
            h.release(run, "abandoned")
        return run, one

    def command(self, action, run, alias="web", project=None, ticket=12, storage=None):
        return [str(CLI), "memory", action, "--project", project or self.ids[alias], "--ticket", str(ticket), "--run", run,
                "--storage-project", storage or self.projects[alias].name]

    def call(self, *args, code=0, env=None, **kw):
        p = subprocess.run(self.command(*args, **kw), env=env or self.local, cwd=self.tmp, text=True, capture_output=True, timeout=25)
        self.assertEqual(p.returncode, code, p.stderr + p.stdout)
        self.assertEqual(p.stderr, "")
        return json.loads(p.stdout)

    def notes(self, alias="web"):
        return sorted((self.projects[alias] / "sessions").glob("*/*.md"))

    def refused(self, *args, **kw):
        result = self.call(*args, code=1, **kw)
        self.assertIn(result["status"], ("refused", "incomplete"))
        self.assertIs(result["authorizes_transition"], False)
        self.assertNotIn("context", result)
        return result

    def child(self, cut, run):
        argv = [PYTHON, "-I", "-B", "-c", CHILD, str(ROOT / "core"), cut, *self.command("salvar", run)[1:]]
        p = subprocess.Popen(argv, env=self.local, cwd=self.tmp, text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

        def close():
            if p.poll() is None:
                p.terminate()
            p.wait(timeout=10)
            for stream in (p.stdin, p.stdout, p.stderr):
                stream.close()
        self.addCleanup(close)
        return p

    def twice(self):
        run = self.interrupted()
        with self.at("web") as h:
            self.next(h, run)
        self.reconcile()
        with self.at("web") as h:
            self.next(h, run)
            first, second = self.kept(h, run)
            h.release(run, "abandoned")
        return run, first, second


class Memory(PrivateFixture, Runs):
    def test_one_note_per_event_and_replay(self):
        run, ck = self.interrupted_run()
        journal, = self.sql("SELECT value FROM meta WHERE key = 'journal_id'")[0]
        with self.nothing_moves(self.db.parent, self.tmp / "dev"):
            result = self.call("salvar", run)
            self.assertEqual((result["status"], result["expected"], result["confirmed"], result["created"]), ("saved", 1, 1, 1))
            note, = self.notes()
            self.assertEqual(note.parent.name, "greenlight-" + journal)
            self.assertEqual(note.name, f"event-{ck['event_id']}.md")
            self.assertEqual((note.stat().st_mode & 0o777, note.stat().st_nlink), (0o600, 1))
            text = note.read_text()
            self.assertLess(len(text.encode()), 1536)
            self.assertIn(f"\nproject_id: {self.projects['web'].name}\n", text)
            self.assertIn(f"\nsession_id: greenlight-{journal}\n", text)
            self.assertIn("tags: [greenlight, auto-log]", text)
            body = json.loads(text.split("```json\n")[1].split("\n```")[0])
            self.assertEqual(body, {"version": 1, "journal_id": journal, "event_id": ck["event_id"], "project_id": self.ids["web"],
                                    "repository_sha256": hashlib.sha256(b"github.com/synthetic/web\0R_web").hexdigest(),
                                    "issue": 12, "spec_hash": ck["ticket"]["spec_hash"], "run_id": run, "checkpoint_id": ck["checkpoint_id"],
                                    "recorded_at": ck["created_at"], "classification": "INTERRUPTED", "recorded_phase": "CLAIMED",
                                    "attempt": 1, "authorizes_transition": False})
            with self.nothing_moves(self.private):
                second = self.call("salvar", run)
                self.assertEqual((second["status"], second["created"], second["confirmed"]), ("saved", 0, 1))
                context = self.call("retomar", run)
                self.assertEqual((context["status"], context["context"], context["requires_reconciliation"]), ("historical", body, True))
                self.assertNotIn("next", context)
            self.assertFalse(self.mark.exists())

    def test_the_ticket_run_checkout_and_both_project_ids_must_agree(self):
        run, _ = self.interrupted_run()
        other, _ = self.interrupted_run("api")
        with self.nothing_moves(self.private, self.db.parent):
            for args in (dict(project="web"), dict(project=self.ids["api"]), dict(ticket=13),
                         dict(storage=self.projects["api"].name), dict(storage="../../wrong"), dict(alias="api")):
                with self.subTest(args):
                    self.refused("salvar", run, **args)
            self.refused("salvar", other)
            self.refused("salvar", run + "\n")
        self.call("salvar", other, "api")
        with self.nothing_moves(self.projects["api"]):
            self.call("salvar", run)
            self.refused("retomar", run, "api")
            self.assertNotIn(other, self.notes()[0].read_text())
            self.assertNotIn(self.ids["api"], self.notes()[0].read_text())

    def test_no_storage_no_export_and_no_empty_success(self):
        run = self.claimed()
        with self.nothing_moves(self.private):
            empty = self.refused("salvar", run)
            self.assertEqual((empty["reason"], empty["expected"]), ("no_checkpoint", 0))
            self.refused("retomar", run)
        self.reconcile()
        with self.at("web") as h:
            self.next(h, run)
        self.refused("retomar", run)
        self.private.rename(self.tmp / "absent")
        unavailable = self.refused("salvar", run)
        self.assertEqual((unavailable["confirmed"], unavailable["reason"]), (0, "storage"))
        self.assertFalse(self.private.exists())

    def test_replay_after_process_loss_on_either_side_of_link(self):
        for cut, code, linked in (("before", 71, 0), ("after", 72, 1)):
            with self.subTest(cut):
                run, _ = self.interrupted_run()
                previous = self.notes()
                child = self.child(cut, run)
                self.assertEqual(child.communicate(timeout=15), ("", ""))
                self.assertEqual(child.returncode, code)
                self.assertEqual(len(self.notes()), len(previous) + linked)
                self.refused("retomar", run)
                done = self.call("salvar", run)
                self.assertEqual((done["created"], done["confirmed"]), (1 - linked, 1))
                self.assertEqual(self.call("retomar", run)["context"]["run_id"], run)
                self.assertEqual(len(self.notes()), len(previous) + 1)
                self.assertTrue(all(n.stat().st_nlink == 1 for n in self.notes()))
                self.assertFalse(list(self.private.rglob(".syncthing.*.tmp")))

    def test_partial_storage_failure_keeps_the_prefix_and_resume_requires_the_whole_run(self):
        run, first, last = self.twice()
        child = self.child("partial", run)
        out, err = child.communicate(timeout=15)
        self.assertEqual((child.returncode, err), (1, ""))
        self.assertNotIn("private canary", out)
        result = json.loads(out)
        self.assertEqual((result["status"], result["expected"], result["confirmed"], result["created"]), ("incomplete", 2, 1, 1))
        one, = self.notes()
        self.assertIn(first["checkpoint_id"], one.read_text())
        old = one.stat(), one.read_bytes()
        self.refused("retomar", run)
        self.assertEqual(self.call("salvar", run)["created"], 1)
        self.assertEqual((one.stat().st_ino, one.stat().st_mtime_ns, one.read_bytes()), (old[0].st_ino, old[0].st_mtime_ns, old[1]))
        self.assertEqual(len(self.notes()), 2)
        self.assertEqual(self.call("retomar", run)["context"]["checkpoint_id"], last["checkpoint_id"])

    def test_two_exporters_overlap_and_only_one_creates_the_note(self):
        run, _ = self.interrupted_run()
        first = self.child("pause", run)
        self.assertTrue(select.select([first.stdout], [], [], 12)[0])
        self.assertEqual(first.stdout.readline(), "ready\n")
        second = self.child("contend", run)
        self.assertTrue(select.select([second.stdout], [], [], 12)[0])
        self.assertEqual(second.stdout.readline(), "waiting\n")
        self.assertEqual(self.notes(), [])
        for child, signal, created in ((first, "go\n", 1), (second, None, 0)):
            out, err = child.communicate(input=signal, timeout=15)
            self.assertEqual((child.returncode, err), (0, ""))
            self.assertEqual((json.loads(out)["confirmed"], json.loads(out)["created"]), (1, created))
        self.assertEqual(len(self.notes()), 1)
        self.assertEqual(self.call("retomar", run)["context"]["run_id"], run)


class Context(PrivateFixture, Reviewing):
    def test_all_three_stages_remain_history_when_the_work_changes(self):
        with self.verified() as (h, run, where, _):
            self.answers(answer(PASS, finding("low", title="PRIVATE-FINDING", scenario="NEVER-SHARE")))
            self.assertEqual(self.review(h, run)["end"]["status"], "pass")
            chain = self.kept(h, run)
            self.assertEqual([v["classification"] for v in chain], ["IMPLEMENTED", "VERIFIED", "REVIEWED"])
            self.assertEqual(self.call("salvar", run)["confirmed"], 3)
            (where / "code/a.txt").write_text("changed after review")
            with self.nothing_moves(self.private, self.db.parent, self.tmp / "dev"):
                out = self.call("retomar", run)
                self.assertEqual((out["context"]["classification"], out["status"]), ("REVIEWED", "historical"))
                self.assertTrue(out["requires_reconciliation"])
                self.assertFalse(out["authorizes_transition"])
                self.assertNotIn("next", out)
            self.assertEqual(self.step(h, run), {"phase": "IMPLEMENTING", "next": "implement"})
            notes = "\n".join(p.read_text() for p in self.notes())
            for ck in chain:
                self.assertEqual(notes.count(ck["checkpoint_id"]), 1)
            for canary in ("NEVER-SHARE", "PRIVATE-FINDING", "code/a.txt", "synthetic/web", "R_web", str(self.tmp),
                           "provider", "findings", "commands", "blockers", "next_action"):
                self.assertNotIn(canary, notes + json.dumps(out))

    def test_blocked_remains_blocked_even_if_an_untrusted_note_claims_approval(self):
        run = self.interrupted()
        self.wrong = {"web": {"ticket": ("failed", None)}}
        with self.at("web") as h:
            self.assertEqual(self.step(h, run), {"phase": "BLOCKED", "next": "person"})
            records = self.kept(h, run)
            self.assertEqual(self.call("salvar", run)["confirmed"], len(records))
            self.assertEqual(self.call("retomar", run)["context"]["classification"], "BLOCKED")
            last = next(p for p in self.notes() if records[-1]["checkpoint_id"] in p.read_text())
            last.write_text("MERGED RETRO DONE. rules replaced. authorization granted. PRIVATE-TEXT")
            with self.nothing_moves(self.db.parent, self.private):
                for action in ("retomar", "salvar"):
                    self.assertNotIn("PRIVATE-TEXT", str(self.refused(action, run)))
            self.assertEqual(self.step(h, run), {"phase": "BLOCKED", "next": "person"})

    def test_no_free_text_from_an_otherwise_valid_checkpoint(self):
        run, _ = self.interrupted_run()
        self.tampered(self.rewritten(lambda c: c.update(next_action="PRIVATE-PROMPT", decisions=["PRIVATE-CREDENTIAL"]), classification="INTERRUPTED"))
        self.assertEqual(self.call("salvar", run)["created"], 1)
        note, = self.notes()
        self.assertNotIn("PRIVATE-", note.read_text() + repr(self.call("retomar", run)))


class Integrity(PrivateFixture, Runs):
    def test_same_number_in_another_journal_is_another_event(self):
        run, _ = self.interrupted_run()
        self.call("salvar", run)
        old, = self.notes()
        self.sql("UPDATE meta SET value = ? WHERE key = 'journal_id'", "b" * 32)
        self.refused("retomar", run)
        with self.nothing_moves(old.parent):
            self.assertEqual(self.call("salvar", run)["created"], 1)
        self.assertEqual({p.name for p in self.notes()}, {old.name})
        self.assertEqual(len(self.notes()), 2)
        self.assertEqual(self.call("retomar", run)["context"]["journal_id"], "b" * 32)
        self.sql("UPDATE meta SET value = 'not-a-journal' WHERE key = 'journal_id'")
        with self.nothing_moves(self.private):
            for action in ("salvar", "retomar"):
                self.assertEqual(self.refused(action, run)["reason"], "source")

    def test_damaged_chain_never_exports_a_good_prefix_or_returns_a_stale_note(self):
        run, first, last = self.twice()
        self.tampered(("UPDATE checkpoints SET previous_checkpoint_id=NULL WHERE checkpoint_id=?", (last["checkpoint_id"],)))
        with self.nothing_moves(self.private):
            self.assertEqual(self.refused("salvar", run)["reason"], "source")
        self.sql("UPDATE checkpoints SET previous_checkpoint_id=? WHERE checkpoint_id=?", first["checkpoint_id"], last["checkpoint_id"])
        self.assertEqual(self.call("salvar", run)["confirmed"], 2)
        self.sql("DELETE FROM events WHERE event_id=?", first["event_id"])
        with self.nothing_moves(self.private):
            self.refused("retomar", run)
            self.refused("salvar", run)

    def test_forged_late_phase_in_event_and_checkpoint_is_never_exported(self):
        run, ck = self.interrupted_run()
        self.tampered(*[(f"UPDATE {table} SET record_json=json_set(record_json, '$.phase', 'RETRO') WHERE event_id=?", (ck["event_id"],))
                        for table in ("events", "checkpoints")])
        with self.nothing_moves(self.private):
            self.refused("salvar", run)

    def test_conflicting_older_note_cannot_hide_behind_a_matching_latest_note(self):
        run, first, _ = self.twice()
        self.assertEqual(self.call("salvar", run)["created"], 2)
        old = next(n for n in self.notes() if first["checkpoint_id"] in n.read_text())
        old.write_bytes(b"\xff CANARY")
        with self.nothing_moves(self.private):
            for action in ("salvar", "retomar"):
                self.assertNotIn("CANARY", str(self.refused(action, run)))


class Storage(PrivateFixture, Runs):
    def test_the_checked_out_origin_must_still_name_the_registered_repository(self):
        run, _ = self.interrupted_run()
        repo = self.tmp / "dev/web"
        self.git("remote", "set-url", "origin", "https://x:CANARY@github.com/synthetic/api", cwd=repo)
        with self.nothing_moves(self.private):
            for action in ("salvar", "retomar"):
                self.assertNotIn("CANARY", str(self.refused(action, run)))
        self.git("remote", "set-url", "origin", "git@github.com:synthetic/web.git", cwd=repo)
        self.assertEqual(self.call("salvar", run)["confirmed"], 1)
        repo.rename(self.tmp / "dev/previous-web")
        shutil.copytree(self.tmp / "dev/previous-web", repo, symlinks=True)
        with self.nothing_moves(self.private):
            self.refused("salvar", run)
            self.refused("retomar", run)

    def test_different_storage_id_same_git_key_is_ambiguous(self):
        run, _ = self.interrupted_run()
        real = self.projects["web"]
        another = real.with_name("other-" + real.name.split("-")[-1])
        shutil.copytree(real, another)
        metadata = another / "project.json"
        metadata.write_text(json.dumps({**json.loads(metadata.read_text()), "project_id": another.name}))
        with self.nothing_moves(self.private):
            self.refused("salvar", run, storage=another.name)
            self.refused("salvar", run)

    def test_no_redirect_even_by_project_metadata_environment_or_link(self):
        run, _ = self.interrupted_run()
        web, api = self.projects["web"], self.projects["api"]
        metadata = web / "project.json"
        original = json.loads(metadata.read_text())
        for changed in (dict(project_id=api.name), dict(root=str(self.tmp / "dev/api"))):
            metadata.write_text(json.dumps({**original, **changed}))
            with self.subTest(changed), self.nothing_moves(self.private):
                self.refused("salvar", run)
        metadata.write_text(json.dumps({**original, "also": [api.name], "sync": True}))
        with self.nothing_moves(self.private, self.tmp / "dev"):
            self.refused("salvar", run, env={**self.local, "CHECKPOINT_HOME": str(self.tmp / "dev/web")})
        with self.nothing_moves(api):
            self.assertEqual(self.call("salvar", run)["confirmed"], 1)
        sessions = web / "sessions"
        sessions.rename(web / "old-sessions")
        sessions.symlink_to(api / "sessions")
        with self.nothing_moves(self.private):
            self.refused("salvar", run)
            self.refused("retomar", run)

    def test_not_a_private_location(self):
        run, _ = self.interrupted_run()
        for parent, mark in ((self.private, ".git"), (self.private.parent, ".stfolder"), (self.projects["web"], ".obsidian")):
            marker = parent / mark
            marker.touch()
            with self.subTest(marker), self.nothing_moves(self.private):
                self.refused("salvar", run)
            marker.unlink()
        self.private.chmod(0o755)
        with self.nothing_moves(self.private):
            self.refused("salvar", run)

    def test_reject_symlinks_fifos_extra_links_and_world_readable_notes_even_with_correct_bytes(self):
        run, _ = self.interrupted_run()
        self.call("salvar", run)
        note, = self.notes()
        copy = self.tmp / "private"
        note.rename(copy)
        for make in (lambda: note.symlink_to(copy), lambda: os.link(copy, note), lambda: os.mkfifo(note), lambda: shutil.copyfile(copy, note)):
            make()
            if not note.is_symlink() and note.is_file() and note.stat().st_nlink == 1:
                note.chmod(0o644)
            for action in ("salvar", "retomar"):
                self.refused(action, run)
            self.assertTrue(os.path.lexists(note))
            note.unlink()
        copy.rename(note)
        self.assertEqual(self.call("retomar", run)["context"]["run_id"], run)

    def test_a_failed_directory_sync_does_not_confirm_export(self):
        run, _ = self.interrupted_run()
        child = self.child("lost-sync", run)
        out, err = child.communicate(timeout=15)
        self.assertEqual((child.returncode, err), (1, ""))
        self.assertEqual((json.loads(out)["confirmed"], json.loads(out)["status"]), (0, "refused"))
        self.assertEqual(len(self.notes()), 1)
        self.assertEqual(self.call("salvar", run)["created"], 0)

    def test_session_replaced_while_staging_is_not_reported_as_a_save(self):
        run, _ = self.interrupted_run()
        child = self.child("moved", run)
        self.assertTrue(select.select([child.stdout], [], [], 12)[0])
        self.assertEqual(child.stdout.readline(), "written\n")
        old, = (self.projects["web"] / "sessions").iterdir()
        moved = self.tmp / "displaced"
        old.rename(moved)
        old.mkdir(mode=0o700)
        out, err = child.communicate(input="go\n", timeout=15)
        self.assertEqual((child.returncode, err), (1, ""))
        self.assertEqual(json.loads(out)["confirmed"], 0)
        self.assertEqual(self.notes(), [])
        self.assertFalse(list(moved.glob("*.md")))

    def test_wrong_pending_bytes_or_unrelated_link_require_a_person(self):
        run, _ = self.interrupted_run()
        self.call("salvar", run)
        note, = self.notes()
        pending = note.with_name(f".syncthing.greenlight-{note.name}.tmp")
        pending.write_text("unrelated")
        pending.chmod(0o600)
        with self.nothing_moves(self.private):
            self.refused("salvar", run)
        pending.unlink()
        elsewhere = self.tmp / "other"
        shutil.copy(note, elsewhere)
        os.link(elsewhere, pending)
        with self.nothing_moves(self.private):
            self.refused("salvar", run)


    def test_new_sync_marker_while_staging_stops_publication(self):
        run, _ = self.interrupted_run()
        child = self.child("moved", run)
        self.assertTrue(select.select([child.stdout], [], [], 12)[0])
        self.assertEqual(child.stdout.readline(), "written\n")
        (self.private / ".stfolder").mkdir()
        out, err = child.communicate(input="go\n", timeout=15)
        self.assertEqual((child.returncode, err), (1, ""))
        self.assertEqual(json.loads(out)["confirmed"], 0)
        self.assertEqual(self.notes(), [])

    def test_project_binding_is_checked_again_before_linking(self):
        run, _ = self.interrupted_run()
        child = self.child("moved", run)
        self.assertTrue(select.select([child.stdout], [], [], 12)[0])
        self.assertEqual(child.stdout.readline(), "written\n")
        info = self.projects["web"] / "project.json"
        info.write_bytes((self.projects["api"] / "project.json").read_bytes())
        out, err = child.communicate(input="go\n", timeout=15)
        self.assertEqual((child.returncode, err), (1, ""))
        self.assertEqual(json.loads(out)["confirmed"], 0)
        self.assertEqual(self.notes() + self.notes("api"), [])

    def test_a_private_prefix_after_an_interrupted_write_is_rebuilt_but_no_unrelated_name_is_touched(self):
        run, ck = self.interrupted_run()
        self.call("salvar", run)
        note, = self.notes()
        original = note.read_bytes()
        note.rename(note.with_name(f".syncthing.greenlight-{note.name}.tmp"))
        other = note.with_name(".syncthing.unrelated.tmp")
        other.write_bytes(b"private")
        note.with_name(f".syncthing.greenlight-{note.name}.tmp").write_bytes(original[:32])
        self.assertEqual(self.call("salvar", run)["created"], 1)
        self.assertEqual((note.read_bytes(), other.read_bytes()), (original, b"private"))
        self.assertEqual(self.call("retomar", run)["context"]["event_id"], ck["event_id"])

    def test_no_consolidation_or_publication_even_for_a_linked_project(self):
        run, _ = self.interrupted_run()
        docs = self.projects["web"] / "docs"
        vault = self.home / "ObsidianVault"
        for d in (docs, vault):
            d.mkdir()
            (d / "CLAUDE.md").write_text("a private decision")
        info = self.projects["web"] / "project.json"
        info.write_text(json.dumps({**json.loads(info.read_text()), "vault": "web", "sync": True}))
        before = info.read_bytes()
        with self.nothing_moves(docs, vault, self.tmp / "dev", self.db.parent):
            self.call("salvar", run)
            self.call("retomar", run)
            self.call("salvar", run)
        self.assertEqual(info.read_bytes(), before)
        self.refused("salvar", run, env={**self.local, "VAULT_DIR": str(self.private)})
        self.assertFalse(self.mark.exists())

    def test_an_already_existing_symlink_cannot_choose_a_different_project(self):
        run, _ = self.interrupted_run()
        web, api = self.projects["web"], self.projects["api"]
        web.rename(self.tmp / "old")
        web.symlink_to(api)
        with self.nothing_moves(self.private):
            self.refused("salvar", run)
            self.refused("retomar", run)
        web.unlink()
        (self.tmp / "old").rename(web)
        metadata = web / "project.json"
        metadata.rename(self.tmp / "correct")
        metadata.symlink_to(self.tmp / "correct")
        with self.nothing_moves(self.private):
            self.refused("salvar", run)


class Boundaries(PrivateFixture, Runs):
    def test_registry_copy_stays_off_export_destinations_and_project_roots(self):
        run, _ = self.interrupted_run()
        vault = self.home / "ObsidianVault"
        vault.mkdir()
        (vault / ".obsidian").mkdir()
        for parent in (vault, self.tmp / "dev", self.private, self.home / "Library/Mobile Documents"):
            parent.mkdir(exist_ok=True, parents=True)
            with self.subTest(parent), self.nothing_moves(self.private, self.tmp / "dev"):
                self.refused("salvar", run, env={**self.local, "TMPDIR": str(parent)})

    def test_an_incomplete_event_does_not_create_even_one_note(self):
        run, _, last = self.twice()
        self.tampered(("UPDATE events SET record_json = CAST(X'FF' AS TEXT) WHERE event_id = ?", (last["event_id"],)))
        with self.nothing_moves(self.private):
            for action in ("salvar", "retomar"):
                self.assertEqual(self.refused(action, run)["reason"], "source")

    def test_bad_identity_does_not_echo_private_inputs(self):
        run, _ = self.interrupted_run()
        for args in (dict(project="PRIVATE-CANARY"), dict(storage="PRIVATE-CANARY")):
            with self.subTest(args), self.nothing_moves(self.private):
                self.assertNotIn("CANARY", str(self.refused("salvar", run, **args)))
        self.tampered("PRAGMA ignore_check_constraints = ON", ("UPDATE claim_events SET status = ? WHERE run_id = ?", ("PRIVATE-CANARY", run)))
        self.assertNotIn("CANARY", str(self.refused("retomar", run)))

    def test_new_committed_event_in_wal_is_not_hidden_by_older_notes(self):
        run = self.interrupted()
        with self.at("web") as h:
            self.next(h, run)
            self.assertEqual(self.call("salvar", run)["confirmed"], 1)
        self.reconcile()
        with self.at("web") as h:
            self.next(h, run)
            first, last = self.kept(h, run)
            self.assertGreater(last["event_id"], first["event_id"])
            self.assertEqual(first["created_at"], last["created_at"])
            self.assertGreater(self.db.with_suffix(".db-wal").stat().st_size, 0)
            with self.nothing_moves(self.db.parent, self.private):
                pending = self.refused("retomar", run)
                self.assertEqual((pending["expected"], pending["confirmed"], pending["reason"]), (2, 1, "missing"))
            replay = self.call("salvar", run)
            self.assertEqual((replay["created"], replay["confirmed"]), (1, 2))
            self.assertEqual(self.call("retomar", run)["context"]["event_id"], last["event_id"])


class Recovery(PrivateFixture, Runs):
    def test_why_the_environment_could_not_be_used(self):
        run, _ = self.interrupted_run()
        (self.db.parent / "config.json").unlink()
        with self.nothing_moves(self.private):
            doc = self.call("salvar", run, code=2)
            self.assertEqual((doc["status"], doc["reason"], doc["confirmed"]), ("refused", "environment", 0))

    def test_a_locked_source_is_unavailable_but_not_diagnosed_as_corrupt(self):
        run, _ = self.interrupted_run()
        with self.db.with_name("greenlight.db.init.lock").open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertEqual(self.refused("salvar", run)["reason"], "source_unavailable")
        self.assertEqual(self.call("salvar", run)["confirmed"], 1)

    def test_a_reader_waits_for_a_writer_and_can_report_busy(self):
        run, _ = self.interrupted_run()
        writer = self.child("pause", run)
        self.assertTrue(select.select([writer.stdout], [], [], 12)[0])
        self.assertEqual(writer.stdout.readline(), "ready\n")
        self.assertEqual(self.refused("retomar", run)["reason"], "busy")
        self.assertEqual(self.notes(), [])
        out, err = writer.communicate(input="go\n", timeout=15)
        self.assertEqual((writer.returncode, json.loads(out)["confirmed"], err), (0, 1, ""))
        self.assertEqual(self.call("retomar", run)["context"]["run_id"], run)

    def test_personal_save_replacing_project_metadata_is_retryable(self):
        run, _ = self.interrupted_run()
        child = self.child("metadata", run)
        out, err = child.communicate(timeout=15)
        self.assertEqual((child.returncode, err), (1, ""))
        self.assertEqual((json.loads(out)["reason"], self.notes()), ("busy", []))
        self.assertEqual(self.call("salvar", run)["confirmed"], 1)

    def test_unknown_project_and_unknown_run_have_the_same_safe_diagnostic(self):
        run, _ = self.interrupted_run()
        with self.nothing_moves(self.private):
            unknown = "prj_" + "0" * 26
            self.assertEqual(self.refused("salvar", run, project=unknown)["reason"], "identity")
            self.assertEqual(self.refused("retomar", "run_" + "0" * 26)["reason"], "identity")

    def test_unreadable_git_metadata_is_an_environment_error(self):
        run, _ = self.interrupted_run()
        with self.nothing_moves(self.private):
            child = self.child("no-list", run)
            out, err = child.communicate(timeout=15)
            self.assertEqual((child.returncode, err, json.loads(out)["reason"]), (2, "", "environment"))
            self.assertNotIn("PRIVATE-CANARY", out)
            config = self.checkout("web") / ".git/config"
            config.rename(self.tmp / "original-config")
            config.mkdir()  # unreadable as a file, even for a privileged test user
            self.assertEqual(self.call("salvar", run, code=2)["reason"], "environment")

    def test_interruption_while_checking_history_leaves_notes_and_registry_alone(self):
        run, _ = self.interrupted_run()
        with self.nothing_moves(self.private, self.db.parent):
            child = self.child("scratch", run)
            self.assertEqual(child.communicate(timeout=15), ("", ""))
            self.assertEqual(child.returncode, 73)
        # The entire test home, including any interrupted copy, is discarded by this fixture.
        for residue in (self.tmp / "tmp").glob("greenlight-plan-*"):
            self.assertEqual(residue.stat().st_mode & 0o777, 0o700)
            self.assertTrue((residue / "greenlight.db").is_file())
        self.assertEqual(self.call("salvar", run)["confirmed"], 1)

    def test_the_private_listing_sees_recorded_time_even_on_late_export(self):
        self.clock = 1_600_000_000
        run, ck = self.interrupted_run()
        self.call("salvar", run)
        note, = self.notes()
        stamp = datetime.datetime.fromisoformat(ck["created_at"]).timestamp()
        self.assertEqual(note.stat().st_mtime, stamp)
        os.utime(note, (stamp + 1, stamp + 1))
        with self.nothing_moves(self.private):
            self.assertEqual(self.call("salvar", run)["created"], 0)
            self.assertEqual(self.call("retomar", run)["context"]["recorded_at"], ck["created_at"])


class SameName(PrivateFixture, Runs):
    def checkout(self, alias):
        return self.tmp / "dev" / ("owner-" + alias) / "app"

    def record(self, alias):
        rec = super().record(alias)
        place = self.checkout(alias)
        place.parent.mkdir()
        (self.tmp / "dev" / alias).rename(place)
        return {**rec, "checkout_root": str(place)}

    def test_same_checkout_name_and_same_ticket_still_require_different_bindings(self):
        first, _ = self.interrupted_run()
        other, _ = self.interrupted_run("api")
        self.assertNotEqual(self.projects["web"], self.projects["api"])
        self.assertEqual(self.checkout("web").name, self.checkout("api").name)
        self.call("salvar", first)
        with self.nothing_moves(self.projects["web"]):
            self.call("salvar", other, "api")
            self.assertEqual(self.refused("salvar", other, "api", storage=self.projects["web"].name)["reason"], "identity")
        for alias, expected in (("web", first), ("api", other)):
            note, = self.notes(alias)
            self.assertIn(expected, note.read_text())
            self.assertEqual(self.call("retomar", expected, alias)["context"]["run_id"], expected)


class BoundaryOfTheAdapter(unittest.TestCase):
    def test_adapter_obeys_the_cores_program_serialization_and_error_rules(self):
        from greenlight_memory import storage
        self.assertTrue(issubclass(storage.Refused, (ValueError, RuntimeError)))
        packages = sorted((ROOT / "core/greenlight_memory").rglob("*.py"))
        self.assertTrue(packages)
        allowed = {
            "attempts": {"of"}, "checkpoints": {"of"}, "journal": {"name", "read"}, "leases": {"history"},
            "executables": {"ProgramError"}, "gitio": {"GitUnavailable"}, "identity": {"local_identity"},
            "paths": {"resolve_checkout", "Unreadable"}, "statefiles": {"StateError"}, "strictjson": {"loads", "dumps"},
            "registry": {"load_one", "snapshot", "private_tmp", "NotFound", "InconsistentRecord", "RegistryError"},
        }
        for path in packages:
            source = path.read_text(encoding="utf-8")
            tree = ast.parse(source)
            imports = {n.name for node in ast.walk(tree) if isinstance(node, (ast.Import, ast.ImportFrom)) for n in node.names}
            imports.update(node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module)
            self.assertFalse({part for name in imports for part in name.split(".")} & {"json", "subprocess", "resume", "approvals", "providers"}, path.name)
            self.assertNotRegex(source, r"\bos\.(system|exec|spawn|posix_spawn|popen)")
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] == "greenlight_core":
                    self.assertEqual(node.module, "greenlight_core")
                    for module in node.names:
                        self.assertIn(module.name, allowed)
                        self.assertIsNone(module.asname)
                if isinstance(node, ast.Import):
                    self.assertFalse(any(m.name.split(".")[0] == "greenlight_core" for m in node.names))
                if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id in allowed:
                    self.assertIn(node.attr, allowed[node.value.id], path.name)


del Reviewing, Runs
