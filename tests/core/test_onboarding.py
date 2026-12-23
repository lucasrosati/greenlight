"""init --apply, --rollback, --verify and bootstrap status (P4): brownfield fixtures, recovery and races.

Commands run in a fork of the test process, through the same `main()` and with real git; only the tests that need
it (umask, races between processes, another policy) go through bin/greenlight, which the other modules cover. The
fault tests also replace the system calls that write and interrupt one of them. Every repository is synthetic.
"""
import contextlib
import copy
import ctypes
import errno
import fcntl
import json
import os
import pathlib
import shutil
import signal
import sqlite3
import stat
import struct
import subprocess
import sys
import tempfile
import time
import traceback
import unittest
import unittest.mock
import urllib.request  # noqa: F401 — pathlib imports it for as_uri(); once here, not in every fork

from greenlight_core import bootstrap, cli, executables, identity, onboarding, registry
from support import CLI
from test_bootstrap_cli import Base as BootstrapBase
from test_discover import GREENFIELD

BEGIN, END = "<!-- greenlight:begin -->", "<!-- greenlight:end -->"
OLD_BLOCK = f"{BEGIN}\n## Greenlight\n\nan older block, with a note of the operator\n{END}\n"
BROWNFIELD = {
    "nothing": {},
    "both": {"AGENTS.md": b"# Mine\n\nUse tabs.\n", "CLAUDE.md": b"# Claude\n\nBe brief.\n"},
    "only CLAUDE.md": {"CLAUDE.md": b"# Claude\n"},
    "only AGENTS.md": {"AGENTS.md": b"# Mine\n"},
    "no final newline": {"AGENTS.md": b"# Mine", "CLAUDE.md": b"brief"},
    "CRLF and a BOM": {"AGENTS.md": b"\xef\xbb\xbf# Mine\r\nUse tabs.\r\n", "CLAUDE.md": b"a\r\nb\r\n"},
    "empty files": {"AGENTS.md": b"", "CLAUDE.md": b""},
    "already imported": {"AGENTS.md": "# Olá ✓\n".encode(), "CLAUDE.md": b"intro\n@AGENTS.md\nmore\n"},
    "an older block in the middle": {"AGENTS.md": f"# Mine\n\n{OLD_BLOCK}\nafter\n".encode(), "CLAUDE.md": b"@AGENTS.md\n"},
    "an older block at the end, no newline": {"AGENTS.md": f"# Mine\n{OLD_BLOCK}".rstrip("\n").encode()},
}


def forked(world, argv, main=cli.main, **extra):
    """What World.run() returns, without starting bash and Python again."""
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        pid = os.fork()
        if pid == 0:
            rc = 99
            try:
                os.dup2(out.fileno(), 1)
                os.dup2(err.fileno(), 2)
                sys.stdout, sys.stderr = open(1, "w", closefd=False), open(2, "w", closefd=False)
                os.environ.clear()
                os.environ.update(world.env(**extra))
                rc = main(argv)
            except SystemExit as e:  # argparse
                rc = e.code
            except BaseException:  # noqa: BLE001 — the parent looks for a traceback
                traceback.print_exc()
            finally:
                sys.stdout.flush()
                sys.stderr.flush()
                os._exit(rc)
        _, status = os.waitpid(pid, 0)
        out.seek(0)
        err.seek(0)
        return subprocess.CompletedProcess(argv, os.waitstatus_to_exitcode(status), out.read().decode(), err.read().decode())


class Base(BootstrapBase):
    fresh = None  # (world, project_id, copy of its files): made once, put back at the same path for every test

    def setUp(self):
        if Base.fresh is None:
            super().setUp()
            (self.repo / "README.md").chmod(0o640)  # a brownfield repository also has files that are nobody's business here
            self.write({".env": "TOKEN=synthetic\n", "src/main.go": "package main\n"})
            saved = tempfile.mkdtemp(prefix="greenlight-core-")
            unittest.addModuleCleanup(shutil.rmtree, saved)
            unittest.addModuleCleanup(setattr, Base, "fresh", None)  # another module may use this class next
            shutil.copytree(self.w.tmp, saved, symlinks=True, dirs_exist_ok=True)
            Base.fresh = copy.deepcopy(self.w), self.a, saved
        else:
            w, self.a, saved = Base.fresh
            self.w = copy.deepcopy(w)
            self.addCleanup(self.w.close)
            shutil.copytree(saved, self.w.tmp, symlinks=True)
            self.db, self.repo = self.w.ghome / "greenlight.db", self.w.root / "a"
        launched = self.w.run

        def run(*args, check=False, **kw):
            if self.w.cli != CLI or "cwd" in kw:
                return launched(*args, check=check, **kw)
            p = forked(self.w, list(args), **kw)
            self.assertFalse(check and p.returncode, p.stdout + p.stderr)
            return p
        self.w.run = run

    def files(self, files):
        for name, data in files.items():
            (self.repo / name).write_bytes(data)

    def tree(self, git=False):
        """Everything in the checkout: type, mode and content (or target) of each entry."""
        out = {}
        for d, dirs, names in os.walk(self.repo):
            if not git and ".git" in dirs:
                dirs.remove(".git")
            for n in [*names, *(x for x in dirs if os.path.islink(os.path.join(d, x)))]:
                p = pathlib.Path(d, n)
                st = p.lstat()
                out[str(p.relative_to(self.repo))] = (st.st_mode, os.readlink(p) if p.is_symlink() else p.read_bytes())
        return out

    def go(self, *args, rc=0, ref="alpha", **kw):
        p = self.w.run("init", "--project", ref, *args, "--json", **kw)
        self.assertEqual(p.returncode, rc, p.stdout + p.stderr)
        self.assertNotIn("Traceback", p.stderr)
        return json.loads(p.stdout) if rc == 0 else p

    def do(self, *more, h=None, **kw):
        return self.go("--apply", "--plan-hash", h or self.hash(), *more, **kw)

    def undo(self, h, *more, **kw):
        return self.go("--rollback", "--plan-hash", h, *more, **kw)

    def status(self, ref="alpha"):
        return json.loads(self.w.run("bootstrap", "status", "--project", ref, "--json", check=True).stdout)

    def onboarding(self, ref="alpha"):
        o = self.record(ref)["onboarding"]
        return o["state"], o["plan_hash"]

    def dump(self, pid):
        out = super().dump(pid)
        with contextlib.closing(sqlite3.connect(self.db)) as c:
            ops = c.execute("SELECT * FROM bootstrap_operations WHERE project_id = ? ORDER BY seq", (pid,)).fetchall()
            events = c.execute("SELECT e.* FROM bootstrap_events e JOIN bootstrap_operations o USING (operation_id) WHERE o.project_id = ? "
                               "ORDER BY e.seq", (pid,)).fetchall()
        return {**out, "operations": ops, "events": events}


class Brownfield(Base):
    def test_apply_reapply_and_rollback_of_every_fixture(self):
        pristine = self.w.tmp / "pristine"
        shutil.copytree(self.w.root, pristine / "dev", symlinks=True)
        shutil.copytree(self.w.ghome, pristine / "state")
        for what, files in BROWNFIELD.items():
            with self.subTest(what):
                for src, dst in ((pristine / "dev", self.w.root), (pristine / "state", self.w.ghome)):
                    shutil.rmtree(dst)
                    shutil.copytree(src, dst, symlinks=True)
                self.files(files)
                for name, mode in zip(files, (0o600, 0o755)):
                    (self.repo / name).chmod(mode)
                before, plan = self.tree(git=True), self.init()
                h, entries = plan["plan_hash"], {f["path"]: f for f in plan["plan"]["files"]}
                out = self.do(h=h)
                self.assertEqual((out["action"], out["plan_hash"]), ("applied", h))
                after = self.tree(git=True)
                changed = {n for n in after if after[n] != before.get(n)}
                self.assertEqual(changed, {n for n, f in entries.items() if f["action"] in ("create", "modify")})  # AC1
                self.assertLessEqual(set(before), set(after))
                for name, f in entries.items():
                    self.assertEqual(bootstrap.sha256(after[name][1]), f["after_sha256"])
                    if name in before:  # AC2: the operator's text and permissions
                        self.assertEqual(after[name][0], before[name][0])
                        kept = before[name][1] if b"older block" not in before[name][1] else b"# Mine\n"
                        self.assertTrue(after[name][1].startswith(kept))
                    else:
                        self.assertEqual(stat.S_IMODE(after[name][0]), 0o666 & ~self.umask())
                self.assertEqual(after["AGENTS.md"][1].count(BEGIN.encode()), 1)
                self.assertEqual({f["action"] for f in self.init()["plan"]["files"]}, {"unchanged"})
                dump = self.dump(self.a)
                self.assertEqual(self.do(h=h)["action"], "unchanged")  # AC5
                self.assertEqual((self.tree(git=True), self.dump(self.a)), (after, dump))
                self.assertEqual(self.undo(h)["action"], "rolled-back")
                self.assertEqual(self.tree(git=True), before)

    def test_nothing_else_in_the_world_is_touched(self):
        self.files(BROWNFIELD["both"])
        self.trap_env()
        h, before = self.hash(), self.everything()
        self.do(h=h)
        self.go("--verify")
        after = self.everything()
        changed = {p for p in before.keys() | after.keys() if before.get(p) != after.get(p) and not p.startswith(str(self.w.ghome))}
        self.assertEqual(changed, {str(self.repo), str(self.repo / "AGENTS.md"), str(self.repo / "CLAUDE.md")})  # the directory's own mtime
        self.assertEqual({os.path.basename(p) for p in after.keys() - before.keys()}, {f"project-{self.a}.lock"})
        self.undo(h)
        self.assertNotIn(b"synthetic-secret", b"".join(f.read_bytes() for f in self.w.db_files()))

    def trap_env(self):
        self.write({".env.local": "TOKEN=synthetic-secret\n"})

    @staticmethod
    def umask():
        now = os.umask(0)
        os.umask(now)
        return now

    def test_new_files_follow_the_umask_of_the_operator(self):
        h = self.hash()
        p = subprocess.run(["/bin/sh", "-c", 'umask 027; exec "$@"', "sh", str(self.w.cli), "init", "--project", "alpha", "--apply", "--plan-hash", h],
                           env=self.w.env(), capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(stat.S_IMODE((self.repo / "AGENTS.md").stat().st_mode), 0o640)
        self.assertIn(h, p.stdout)
        self.assertIn("not an approval", p.stdout)

    def test_a_skipped_file_is_left_alone(self):
        self.files({"AGENTS.md": b"# Mine\n"})
        (self.repo / "CLAUDE.md").symlink_to("AGENTS.md")
        h = self.hash()
        out = self.do(h=h)
        self.assertEqual(out["files"], {"AGENTS.md": "done", "CLAUDE.md": "skip"})
        self.assertTrue((self.repo / "CLAUDE.md").is_symlink())
        self.assertEqual(self.do(h=h)["action"], "unchanged")
        self.undo(h)
        self.assertEqual((self.repo / "AGENTS.md").read_bytes(), b"# Mine\n")

    def test_another_spelling_of_the_name_is_the_same_file(self):
        self.files({"agents.md": b"# Mine\n"})
        if not (self.repo / "AGENTS.md").exists():
            self.skipTest("this filesystem distinguishes case")
        h = self.hash()
        self.do(h=h)
        self.assertIn("agents.md", os.listdir(self.repo))
        self.assertTrue((self.repo / "agents.md").read_bytes().startswith(b"# Mine\n"))
        self.undo(h)
        self.assertEqual((self.repo / "agents.md").read_bytes(), b"# Mine\n")

    def attributes(self, path):
        if sys.platform == "darwin":
            lines = subprocess.run(["/bin/ls", "-le@", str(path)], capture_output=True, text=True, check=True).stdout.splitlines()[1:]
            return [line.split() for line in lines]
        return {n: os.getxattr(path, n) for n in os.listxattr(path)}

    def test_extended_attributes_and_acls_are_preserved(self):
        self.files({"AGENTS.md": b"# Mine\n"})
        f = self.repo / "AGENTS.md"
        if sys.platform == "darwin":
            subprocess.run(["/usr/bin/xattr", "-w", "user.greenlight", "kept", f], check=True)
            subprocess.run(["/bin/chmod", "+a", "everyone deny execute", f], check=True)
        else:
            try:
                os.setxattr(f, "user.greenlight", b"kept")
            except OSError:
                self.skipTest("no extended attributes here")
        before = self.attributes(f)
        self.assertIn("user.greenlight", str(before))
        h = self.hash()
        self.do(h=h)
        self.assertEqual(self.attributes(f), before)
        self.undo(h)
        self.assertEqual(self.attributes(f), before)

    @unittest.skipUnless(sys.platform == "darwin", "file flags and delete ACLs are of macOS")
    def test_a_file_that_may_not_be_replaced_is_refused_before_anything_is_written(self):
        flags = ((["/usr/bin/chflags", on], ["/usr/bin/chflags", off]) for on, off in
                 (("uchg", "nouchg"), ("uappnd", "nouappnd"), ("hidden", "nohidden"), ("nodump", "dump"), ("opaque", "noopaque")))
        for protect, release in (*flags,
                                 (["/bin/chmod", "+a", "everyone deny delete"], ["/bin/chmod", "-N"])):
            with self.subTest(protect):
                self.files({"CLAUDE.md": b"# Claude\n"})
                subprocess.run([*protect, self.repo / "CLAUDE.md"], check=True)
                try:
                    h, tree, dump = self.hash(), self.tree(), self.dump(self.a)
                    self.refused(self.do(h=h, rc=1), "CLAUDE.md")
                    self.assertEqual((self.tree(), self.dump(self.a)), (tree, dump))
                finally:
                    subprocess.run([*release, self.repo / "CLAUDE.md"], check=True)


    def test_every_permission_bit_is_preserved(self):
        self.files(BROWNFIELD["both"])
        for name, mode in (("AGENTS.md", 0o6755), ("CLAUDE.md", 0o444)):  # writing to a file clears the first two
            (self.repo / name).chmod(mode)
        before, h = self.tree(), self.hash()
        self.do(h=h)
        self.assertEqual({n: v[0] for n, v in self.tree().items()}, {n: v[0] for n, v in before.items()})
        self.undo(h)
        self.assertEqual(self.tree(), before)

    def test_permissions_that_cannot_be_reproduced_stop_before_the_exchange(self):
        self.files(BROWNFIELD["both"])
        before, h = self.tree(), self.hash()
        with unittest.mock.patch.object(onboarding, "_copy_metadata", lambda src, to: None), unittest.mock.patch.object(os, "fchmod", lambda *_: None):
            self.assertIn("permissions", self.do(h=h, rc=1).stderr)
        self.undo(h)
        self.assertEqual(self.tree(), before)

    def test_a_replaced_file_does_not_inherit_an_acl(self):
        self.files({"AGENTS.md": b"# Mine\n"})
        f = self.repo / "AGENTS.md"
        try:
            if sys.platform == "darwin":
                subprocess.run(["/bin/chmod", "+a", "everyone allow read,file_inherit", self.repo], check=True)
            else:  # POSIX ACL, version 2: the owner, user 65534 (r--), the group, the mask and others
                entries = ((1, 7, -1), (2, 4, 65534), (4, 5, -1), (16, 5, -1), (32, 0, -1))
                os.setxattr(self.repo, "system.posix_acl_default", struct.pack("<I", 2) + b"".join(struct.pack("<HHi", *e) for e in entries))
        except OSError:
            self.skipTest("no ACLs here")
        (self.repo / "new").touch()
        self.assertNotEqual(self.attributes(self.repo / "new"), self.attributes(f))  # what a new file gets
        before = self.attributes(f)
        h = self.hash()
        self.do(h=h)
        self.assertEqual(self.attributes(f), before)
        self.undo(h)
        self.assertEqual(self.attributes(f), before)

    @unittest.skipUnless(sys.platform == "darwin", "macOS ACLs")
    def test_a_new_file_that_could_not_be_read_again_is_not_put_in_place(self):
        subprocess.run(["/bin/chmod", "+a", "everyone deny read,file_inherit,only_inherit", self.repo], check=True)
        before, h = self.tree(), self.hash()
        self.assertIn("cannot be read", self.do(h=h, rc=1).stderr)
        self.undo(h)
        self.assertEqual(self.tree(), before)

    def test_the_group_is_preserved(self):
        self.files({"AGENTS.md": b"# Mine\n"})
        f = self.repo / "AGENTS.md"
        other = next((g for g in os.getgroups() if g != f.stat().st_gid), None)
        if other is None:
            self.skipTest("the user has one group")
        os.chown(f, -1, other)
        self.do()
        self.assertEqual(f.stat().st_gid, other)

    def test_a_file_of_another_user_is_refused(self):
        self.files({"AGENTS.md": b"# Mine\n"})
        fd = os.open(self.repo, os.O_RDONLY)
        self.addCleanup(os.close, fd)
        todo = [onboarding.Step("AGENTS.md", bootstrap.sha256(b"# Mine\n"), "x", None)]
        onboarding.check(fd, todo)
        with unittest.mock.patch.object(os, "geteuid", lambda: os.getuid() + 1), self.assertRaisesRegex(bootstrap.BootstrapError, "another user"):
            onboarding.check(fd, todo)

    def test_the_owner_can_always_read_a_new_file(self):
        umask = os.umask(0o777)
        try:
            h = self.hash()
            self.do(h=h)
        finally:
            os.umask(umask)
        self.assertEqual(stat.S_IMODE((self.repo / "AGENTS.md").stat().st_mode), 0o600)
        self.undo(h)


class Confirmation(Base):
    """AC8: only the plan the operator reviewed, computed again."""

    def nothing_written(self, *args, words=(), rc=1, **kw):
        tree, dump = self.tree(git=True), self.dump(self.a)
        p = self.go(*args, rc=rc, **kw)
        for w in words:
            self.assertIn(w, p.stderr)
        self.assertEqual((self.tree(git=True), self.dump(self.a)), (tree, dump))
        return p

    def test_the_request_must_name_the_plan(self):
        h = self.hash()
        for args in (["--apply"], ["--rollback"], [], ["--plan", "--apply", "--plan-hash", h], ["--plan", "--plan-hash", h], ["--verify", "--plan-hash", h],
                     ["--apply", "--plan-hash", h[:-1]], ["--apply", "--plan-hash", ""], ["--apply", "--plan-hash", h + "\n"], ["--apply", "--plan-hash", h.upper()],
                     ["--apply", "--plan-hash", h, "--keep-changed"], ["--rollback", "--plan-hash", h, "--profile", "cli@1"], ["--verify", "--profile", "cli@1"]):
            self.nothing_written(*args, rc=2)

    def test_any_other_hash_is_refused(self):
        p = self.nothing_written("--apply", "--plan-hash", "sha256:" + "0" * 64, words=["init --plan"])
        self.assertNotIn(self.hash(), p.stderr)  # a refusal is not a review

    def test_every_changed_input_makes_the_plan_stale(self):
        self.files(BROWNFIELD["both"])
        for what, change in {
            "a manifest": lambda: self.write({"go.mod": GREENFIELD["cli"]["go.mod"] + "// x\n"}),
            "an artifact": lambda: self.files({"AGENTS.md": b"# Mine, edited\n"}),
            "an artifact removed": lambda: (self.repo / "CLAUDE.md").unlink(),
            "a new workflow": lambda: self.write({".github/workflows/ci.yml": ""}),
            "the overrides": lambda: self.overrides(self.a, limits={"max_attempts": 1}),
            "the configuration": lambda: self.apply(check=True),
        }.items():
            with self.subTest(what):
                h = self.hash()
                change()
                self.nothing_written("--apply", "--plan-hash", h, words=["init --plan"])
        copy = self.w.own_checkout()
        h = self.hash()
        g = json.loads((copy / "policy/global.json").read_text())
        (copy / "policy/global.json").write_text(json.dumps({**g, "version": 2}))
        self.nothing_written("--apply", "--plan-hash", h)

    def test_a_plan_of_another_project_is_refused(self):
        self.register("b", "beta")
        self.write(GREENFIELD["cli"], self.w.root / "b")
        self.nothing_written("--apply", "--plan-hash", self.hash(ref="beta"))

    def test_an_identity_that_changed_or_cannot_be_checked(self):
        h = self.hash()
        self.nothing_written("--apply", "--plan-hash", h, rc=2, SHIM_NODE_IDS="{}")
        self.w.git("remote", "set-url", "origin", "https://github.com/synthetic/other.git", cwd=self.repo)
        self.nothing_written("--apply", "--plan-hash", h, words=["does not match its record"])

    def test_without_one_clear_profile_the_decision_is_repeated(self):
        self.ambiguous()
        h = self.hash("--profile", "web-react@1")
        self.nothing_written("--apply", "--plan-hash", h, words=["--profile"])
        self.nothing_written("--apply", "--plan-hash", h, "--profile", "cli@1")
        self.do("--profile", "web-react@1", h=h)
        self.assertEqual(self.record()["config"]["profile"]["name"], "web-react")
        self.assertEqual(self.do(h=h)["action"], "unchanged")

    def test_a_blocked_project_is_refused(self):
        h = self.hash()
        self.w.git("remote", "set-url", "origin", "https://github.com/synthetic/other.git", cwd=self.repo)
        self.assertEqual(self.doctor()[0], 1)
        self.w.git("remote", "set-url", "origin", "https://github.com/synthetic/fixture-a.git", cwd=self.repo)
        self.nothing_written("--apply", "--plan-hash", h, words=["BLOCKED"])

    def test_a_same_plan_over_an_edited_result_is_stale_and_keeps_the_edit(self):
        h = self.hash()
        self.do(h=h)
        with open(self.repo / "AGENTS.md", "a") as f:
            f.write("\nmine\n")
        self.nothing_written("--apply", "--plan-hash", h, words=["init --plan"])

    def test_the_same_plan_over_a_partly_removed_result_is_stale(self):
        h = self.hash()
        self.do(h=h)
        (self.repo / "CLAUDE.md").unlink()
        self.nothing_written("--apply", "--plan-hash", h, words=["init --plan"])
        self.do()
        self.assertIn("CLAUDE.md", self.tree())

    def test_without_a_database_nothing_is_created(self):
        for f in self.w.db_files():
            f.unlink()
        for args in (["--apply", "--plan-hash", "sha256:" + "0" * 64], ["--rollback", "--plan-hash", "sha256:" + "0" * 64], ["--verify"]):
            self.go(*args, rc=1)
        self.assertEqual(self.w.run("bootstrap", "status", "--project", "alpha").returncode, 1)
        self.assertEqual(self.w.db_files(), [])


class Separation(Base):
    """AC7: applied configuration, verified onboarding and human approval are three facts."""

    def facts(self, out):
        return {k: out[k] for k in ("lifecycle", "onboarding", "approved")}

    def test_each_command_moves_only_its_own_fact(self):
        self.assertEqual(self.onboarding(), ("none", None))
        h, proposed = self.hash(), self.init()["plan"]["config"]["proposed"]
        out = self.do(h=h)
        self.assertEqual(self.facts(out), {"lifecycle": "REGISTERED", "onboarding": "applied", "approved": False})
        rec = self.record()
        self.assertEqual((rec["config"]["effective_config_hash"], rec["policy"]["policy_hash"]), (proposed["effective_config_hash"], proposed["policy_hash"]))
        self.assertEqual(self.onboarding(), ("applied", h))
        self.assertEqual(rec["onboarding"]["doctor"]["status"], "unknown")
        out = self.go("--verify")
        self.assertEqual(self.facts(out), {"lifecycle": "REGISTERED", "onboarding": "verified", "approved": False})
        self.assertEqual(self.onboarding(), ("verified", h))
        rec = self.record()
        self.assertEqual((rec["lifecycle"], rec["config"]["approved_hash"], rec["credentials"], rec["merge"]),
                         ("REGISTERED", None, {"worker": None, "gate": None}, {"mode": "human-only"}))
        revision = rec["revision"]
        self.go("--verify")
        self.assertEqual(self.record()["revision"], revision)  # nothing new to say
        self.assertEqual(self.doctor()[0], 0)
        self.assertEqual(self.onboarding(), ("verified", h))
        self.assertEqual(self.do(h=h)["onboarding"], "verified")

    def test_configuration_alone_is_not_onboarding(self):
        self.apply(check=True)
        self.assertEqual(self.onboarding(), ("none", None))
        self.go("--verify", rc=1)
        h = self.hash()
        self.do(h=h)
        self.assertEqual(self.onboarding(), ("applied", h))

    def test_onboarding_with_nothing_to_write_is_still_recorded(self):
        self.apply(check=True)
        for f in self.init()["plan"]["files"]:
            self.write({f["path"]: f["text"]})
        tree, h = self.tree(), self.hash()
        self.assertEqual(self.do(h=h)["action"], "applied")
        self.assertEqual((self.tree(), self.onboarding()), (tree, ("applied", h)))
        self.assertEqual(self.do(h=h)["action"], "unchanged")

    def test_a_plan_that_only_changes_the_configuration(self):
        first = self.hash()
        self.do(h=first)
        tree = self.tree()
        self.overrides(self.a, limits={"max_attempts": 1})
        second = self.hash()
        out = self.do(h=second)
        self.assertEqual((out["action"], self.record()["limits"]["max_attempts"], self.tree()), ("applied", 1, tree))
        history = json.loads(self.w.run("config", "history", "--project", "alpha", check=True).stdout)
        self.write({"Makefile": "lint:\n"})
        self.do()  # and one that does not change it adds no revision of it
        self.assertEqual(json.loads(self.w.run("config", "history", "--project", "alpha", check=True).stdout), history)

    def test_a_file_that_can_no_longer_be_managed_is_not_verified(self):
        self.do()
        self.files({"AGENTS.md": b"\xff"})
        err = self.go("--verify", rc=1).stderr
        self.assertIn("AGENTS.md: is not UTF-8 text", err)

    def test_a_record_that_changed_during_the_check(self):
        """doctor does not take the lock: what it writes in the meantime stops the operation, not the other way round."""
        h, real = self.hash(), bootstrap._discovery

        def look(*a):
            self.doctor()
            return real(*a)
        for args in ((*APPLY, h), ("--verify",)):
            with unittest.mock.patch.object(bootstrap, "_discovery", look):
                self.refused(self.go(*args, rc=1), "changed")
            self.assertNotIn(self.onboarding()[0], ("planned", "verified"))
            self.do(h=h)

    def test_a_failed_verification_says_why_and_never_blocks(self):
        h = self.hash()
        self.do(h=h)
        self.go("--verify")
        for what, change in {"AGENTS.md": lambda: self.files({"AGENTS.md": b"# Mine\n"}),
                             "CLAUDE.md": lambda: (self.repo / "CLAUDE.md").unlink()}.items():
            change()
            p = self.go("--verify", rc=1)
            self.assertIn(what, p.stderr)
            self.assertEqual((self.onboarding(), self.record()["lifecycle"]), (("applied", h), "REGISTERED"))

    def test_an_edit_outside_the_block_is_not_a_failure(self):
        self.do()
        with open(self.repo / "AGENTS.md", "a") as f:
            f.write("\nmine\n")
        self.assertEqual(self.go("--verify")["onboarding"], "verified")

    def test_a_new_configuration_is_not_verified(self):
        h = self.hash()
        self.do(h=h)
        self.go("--verify")
        self.overrides(self.a, limits={"max_attempts": 1})
        self.go("--verify", rc=1)
        self.apply(check=True)
        self.assertEqual(self.onboarding(), ("applied", h))
        self.assertEqual(self.go("--verify")["onboarding"], "verified")
        self.overrides(self.a, limits={"max_attempts": 1}, add_required_checks=[])
        self.apply(check=True)

    def test_verification_that_cannot_be_done_records_nothing(self):
        h = self.hash()
        self.do(h=h)
        self.go("--verify")
        dump = self.dump(self.a)
        self.go("--verify", rc=2, SHIM_NODE_IDS="{}")
        self.assertEqual(self.dump(self.a), dump)

    def test_another_identity_is_not_verified(self):
        h = self.hash()
        self.do(h=h)
        self.go("--verify")
        self.w.git("remote", "set-url", "origin", "https://github.com/synthetic/other.git", cwd=self.repo)
        self.assertIn("does not match its record", self.go("--verify", rc=1).stderr)
        self.assertEqual((self.onboarding(), self.record()["lifecycle"]), (("applied", h), "REGISTERED"))

    def test_a_checkout_that_is_gone_is_not_verified(self):
        h = self.hash()
        self.do(h=h)
        self.go("--verify")
        self.repo.rename(self.w.root / "moved")
        self.go("--verify", rc=1)
        self.assertEqual(self.onboarding(), ("applied", h))

    def test_a_verification_that_cannot_be_recorded(self):
        self.do()
        with unittest.mock.patch.object(registry.Store, "record_verification", side_effect=sqlite3.OperationalError("database or disk is full")):
            self.go("--verify", rc=2)

    def test_ready_is_out_of_reach(self):
        self.do()
        self.go("--verify")
        self.assertEqual(self.doctor()[0], 0)
        store = registry.Store(self.db, cli.schema.Validator.from_dir(cli.SCHEMAS), create=False)
        self.addCleanup(store.close)
        with self.assertRaises(registry.RegistryError):
            store.set_lifecycle("alpha", "READY", [])
        for state in ("none", "applied"):
            with self.assertRaises(registry.ImmutableField):
                store.update("alpha", lambda r: r["onboarding"].update(state=state), "forged")
        with self.assertRaises(registry.ImmutableField):
            store.update("alpha", lambda r: r["onboarding"].update(plan_hash=None), "forged")


class Verification(Base):
    """R1: `verified` needs positive evidence of every artifact. A reviewed plan is not evidence."""

    SKIPPED = {
        "CLAUDE.md is a link to AGENTS.md": ("CLAUDE.md", lambda t: (t.files({"AGENTS.md": b"# Mine\n"}), (t.repo / "CLAUDE.md").symlink_to("AGENTS.md"))),
        "AGENTS.md is a link to CLAUDE.md": ("AGENTS.md", lambda t: (t.files({"CLAUDE.md": b"# Claude\n"}), (t.repo / "AGENTS.md").symlink_to("CLAUDE.md"))),
        "a link that leads nowhere": ("CLAUDE.md", lambda t: (t.repo / "CLAUDE.md").symlink_to("nowhere")),
        "not text": ("AGENTS.md", lambda t: t.files({"AGENTS.md": b"\xff"})),
        "damaged markers": ("AGENTS.md", lambda t: t.files({"AGENTS.md": BEGIN.encode() + b"\n"})),
        "another hard link": ("CLAUDE.md", lambda t: (t.files({"CLAUDE.md": b"@AGENTS.md\n"}), os.link(t.repo / "CLAUDE.md", t.w.tmp / "link"))),
        "a directory": ("CLAUDE.md", lambda t: (t.repo / "CLAUDE.md").mkdir()),
    }

    def unreadable(self, name):
        path = self.repo / name
        mode = path.stat().st_mode
        path.chmod(0)
        self.addCleanup(lambda: path.exists() and path.chmod(mode))
        return path, mode

    def test_a_skipped_artifact_is_never_verified_and_never_touched(self):
        for what, (name, make) in self.SKIPPED.items():
            with self.subTest(what):
                shutil.rmtree(self.w.tmp)
                shutil.copytree(self.fresh[2], self.w.tmp, symlinks=True)
                make(self)
                h = self.hash("--profile", "cli@1")
                self.do("--profile", "cli@1", h=h)
                tree = self.tree()
                err = self.go("--verify", rc=1).stderr
                self.assertIn(name, err)
                self.assertIn("not verified", err)
                self.assertEqual((self.onboarding(), self.tree()), (("applied", h), tree))
                self.assertEqual(self.do(h=h)["onboarding"], "applied")  # and saying it again changes nothing

    def test_the_plan_says_that_a_skipped_artifact_cannot_be_verified(self):
        self.assertEqual(self.init()["notes"], [])
        (self.repo / "CLAUDE.md").symlink_to("AGENTS.md")
        out = self.init("--profile", "cli@1")
        self.assertTrue([n for n in out["notes"] if "CLAUDE.md" in n and "verified" in n], out["notes"])

    def test_once_the_operator_makes_it_manageable_it_can_be_verified(self):
        self.files({"AGENTS.md": b"# Mine\n"})
        (self.repo / "CLAUDE.md").symlink_to("AGENTS.md")
        self.do()
        self.go("--verify", rc=1)
        (self.repo / "CLAUDE.md").unlink()
        self.go("--verify", rc=1)  # absent
        self.do()
        self.assertEqual(self.go("--verify")["onboarding"], "verified")

    def test_only_an_answer_about_both_artifacts_is_evidence(self):
        ok = [bootstrap.Seen({"path": p, "action": "unchanged", "change": None, "reason": ""}) for p in onboarding.ARTIFACTS]
        self.assertEqual(cli._evidence(ok, False), ([], []))
        for partial in ([], ok[:1], ok[1:]):
            wrong, unread = cli._evidence(partial, False)
            self.assertEqual((len(wrong), unread), (2 - len(partial), []))
            self.assertIn("no evidence", wrong[0])
        self.assertEqual(cli._evidence([ok[0], ok[1]._replace(read=False)], False), ([], ["CLAUDE.md"]))

    def test_what_cannot_be_read_is_neither_verified_nor_a_failure(self):
        self.write({"api/README": "x", "App.xcodeproj/project.pbxproj": "", ".github/workflows/ci.yml": ""})
        h = self.hash("--profile", "cli@1")
        self.do("--profile", "cli@1", h=h)
        for state in ("applied", "verified"):  # what was recorded stays
            # 0400 on a directory: its names can be listed, and nothing about them can be asked
            for name, bits in (("AGENTS.md", 0), ("CLAUDE.md", 0), ("go.mod", 0), ("api", 0), ("api", 0o400), ("App.xcodeproj", 0o400),
                               (".github", 0), (".", 0), (".", 0o400)):
                with self.subTest(name, state=state, bits=bits):
                    path, mode = self.unreadable(name)
                    path.chmod(bits)
                    dump = self.dump(self.a)
                    self.assertIn(name.strip("."), self.go("--verify", rc=2).stderr)
                    self.assertEqual((self.dump(self.a), self.onboarding()), (dump, (state, h)))
                    path.chmod(mode)
            self.go("--verify")

    def test_what_discovery_does_not_use_is_no_failure_to_read(self):
        h = self.hash()
        self.do(h=h)
        outside = self.w.tmp / "elsewhere"
        outside.mkdir()
        (self.repo / "docs").symlink_to(outside)  # questions for a plan, and nothing that the artifacts rest on
        self.write({"web/package.json": "{"})
        self.assertEqual(self.go("--verify")["onboarding"], "verified")
        os.link(self.repo / "go.mod", self.w.tmp / "link")  # now a plan would not list its commands
        self.differs(h, "AGENTS.md: does not have", absent=["not checked"])

    def test_a_block_in_the_other_file_is_not_greenlights(self):
        h = self.hash()
        self.do(h=h)
        self.files({"CLAUDE.md": OLD_BLOCK.encode()})
        self.unreadable("go.mod")
        self.differs(h, "CLAUDE.md: does not have")

    def test_a_checkout_replaced_meanwhile_proves_nothing(self):
        h, real = self.hash(), bootstrap.gitio.git
        self.do(h=h)
        self.go("--verify")

        def git(args, *a, **kw):
            if "for-each-ref" in args:
                self.repo.rename(self.w.root / "old")
                shutil.copytree(self.w.root / "old", self.repo)
                (self.w.root / "old/CLAUDE.md").unlink()
            return real(args, *a, **kw)
        with unittest.mock.patch.object(bootstrap.gitio, "git", git):
            self.assertIn("replaced", self.go("--verify", rc=2).stderr)
        self.assertEqual(self.onboarding(), ("verified", h))

    def test_a_disk_that_fails_is_not_a_failed_verification(self):
        h = self.hash()
        self.do(h=h)
        self.go("--verify")
        dump, real_list, real_stat = self.dump(self.a), os.listdir, os.stat

        def listing(fd):
            if isinstance(fd, int):
                raise OSError(errno.EIO, "Input/output error")
            return real_list(fd)

        def inspecting(path, *a, **kw):
            if path == "go.mod":
                raise OSError(errno.EIO, "Input/output error")
            return real_stat(path, *a, **kw)
        for name, fake in (("listdir", listing), ("stat", inspecting)):
            with self.subTest(name), unittest.mock.patch.object(os, name, fake):
                self.go("--verify", rc=2)
            self.assertEqual(self.dump(self.a), dump)
        with unittest.mock.patch.object(bootstrap.gitio, "git", side_effect=bootstrap.gitio.GitError("git for-each-ref failed")):
            self.go("--verify", rc=2)
        self.assertEqual(self.dump(self.a), dump)

    def test_a_proven_difference_is_recorded_also_when_something_else_cannot_be_read(self):
        h = self.hash()
        self.do(h=h)
        self.go("--verify")
        self.unreadable("go.mod")
        (self.repo / "CLAUDE.md").write_bytes(b"# no import\n")
        err = self.go("--verify", rc=1).stderr
        for part in ("CLAUDE.md", "go.mod"):
            self.assertIn(part, err)
        self.assertNotIn("AGENTS.md:", err)  # its block depends on what could not be read: no proof
        self.assertEqual(self.onboarding(), ("applied", h))

    def differs(self, h, *parts, absent=()):
        """A proven difference: recorded, exit 1, and the message names what else could not be looked at."""
        err = self.go("--verify", rc=1).stderr
        for part in parts:
            self.assertIn(part, err)
        for part in absent:
            self.assertNotIn(part, err)
        self.assertEqual(self.onboarding(), ("applied", h))

    def test_one_artifact_that_cannot_be_read_does_not_hide_the_other(self):
        h = self.hash()
        self.do(h=h)
        text = (self.repo / "AGENTS.md").read_text()
        for unread, other, change in (("AGENTS.md", "CLAUDE.md", lambda: (self.repo / "CLAUDE.md").unlink()),
                                      ("CLAUDE.md", "AGENTS.md", lambda: self.write({"AGENTS.md": text.replace("One ticket", "Two tickets")}))):
            with self.subTest(unread):
                self.go("--verify")
                change()
                path, mode = self.unreadable(unread)
                self.differs(h, f"{other}: does not have", f"{unread} cannot be read")
                path.chmod(mode)
                self.write({"AGENTS.md": text, "CLAUDE.md": "@AGENTS.md\n"})

    def test_a_configuration_that_cannot_be_judged_does_not_hide_an_artifact(self):
        copy = self.w.own_checkout()
        h = self.hash()
        self.do(h=h)
        self.go("--verify")
        profiles = copy / "policy/profiles"
        profiles.chmod(0)
        self.addCleanup(profiles.chmod, 0o755)
        self.go("--verify", rc=2)
        self.assertEqual(self.onboarding(), ("verified", h))
        (self.repo / "CLAUDE.md").unlink()
        self.differs(h, "CLAUDE.md", "not checked: policy: profile: cli.v1.json cannot be read")

    def test_overrides_that_are_not_valid_are_a_difference_and_unreadable_ones_are_not(self):
        h = self.hash()
        self.do(h=h)
        self.go("--verify")
        path = self.overrides_path(self.a)
        path.write_text("{}")
        path.chmod(0)
        self.go("--verify", rc=2)
        self.assertEqual(self.onboarding(), ("verified", h))
        path.chmod(0o600)
        path.write_text("{")
        self.differs(h, "overrides")

    def test_a_block_that_would_be_too_large_because_of_what_was_not_read_is_no_proof(self):
        """The extra command comes from a lockfile that could not be looked at; without it the file is as planned."""
        self.write({"package.json": json.dumps({"scripts": {"test": "x"}, "devDependencies": {"x": "1"}}), "package-lock.json": "{}", "yarn.lock": ""})
        h = self.hash("--profile", "cli@1")
        self.do("--profile", "cli@1", h=h)
        text = (self.repo / "AGENTS.md").read_text()
        (self.repo / "AGENTS.md").write_text("x" * (bootstrap.MAX_BYTES - len(text) - 1) + "\n" + text)
        self.go("--verify")
        real = os.stat

        def inspecting(path, *a, **kw):
            if path == "yarn.lock":
                raise OSError(errno.EIO, "Input/output error")
            return real(path, *a, **kw)
        with unittest.mock.patch.object(os, "stat", inspecting):
            self.go("--verify", rc=2)
        self.assertEqual(self.onboarding(), ("verified", h))

    def test_a_file_at_the_limit_without_what_the_plan_writes_is_a_difference(self):
        """Also when discovery is incomplete: there is no block, or no import, whatever the block would say."""
        h = self.hash()
        self.do(h=h)
        good = {n: (self.repo / n).read_bytes() for n in onboarding.ARTIFACTS}
        path, _ = self.unreadable("go.mod")
        for name in onboarding.ARTIFACTS:
            with self.subTest(name):
                path.chmod(0o644)
                self.files(good)
                self.go("--verify")
                self.files({name: b"x" * bootstrap.MAX_BYTES})
                path.chmod(0)
                self.differs(h, name, "go.mod cannot be read")

    def test_a_read_error_of_one_artifact_does_not_hide_the_other(self):
        h, real = self.hash(), bootstrap._read
        self.do(h=h)

        def read(fd, name):
            if name == broken:
                raise OSError(errno.EIO, "Input/output error")
            return real(fd, name)
        good = {n: (self.repo / n).read_bytes() for n in onboarding.ARTIFACTS}
        for broken, other in (("CLAUDE.md", "AGENTS.md"), ("AGENTS.md", "CLAUDE.md")):
            with self.subTest(broken), unittest.mock.patch.object(bootstrap, "_read", read):
                self.files(good)
                self.go("--verify", rc=2)
                self.files({other: b"\xff"})
                self.differs(h, other, f"{broken} cannot be read")
        # and a plan is what it was: without a manageable AGENTS.md, the other file does not matter
        self.files({"AGENTS.md": b"\xff"})
        plan = self.init("--profile", "cli@1")["plan_hash"]
        broken = "CLAUDE.md"
        with unittest.mock.patch.object(bootstrap, "_read", read):
            self.assertEqual(self.init("--profile", "cli@1")["plan_hash"], plan)
            self.files(good)
            for broken in onboarding.ARTIFACTS:
                self.refused(self.w.run("init", "--project", "alpha", "--plan", "--json"), "changed while it was being read")

    def test_a_failed_discovery_does_not_hide_an_artifact(self):
        h = self.hash()
        self.do(h=h)
        self.go("--verify")
        with unittest.mock.patch.object(bootstrap, "MAX_ENTRIES", 1):
            self.go("--verify", rc=2)
            self.assertEqual(self.onboarding(), ("verified", h))
            (self.repo / "CLAUDE.md").unlink()
            self.differs(h, "CLAUDE.md: does not have", "refuses to guess", absent=["AGENTS.md:"])

    def test_only_the_applied_profile_is_needed(self):
        copy = self.w.own_checkout()
        h = self.hash()
        self.do(h=h)
        (copy / "policy/profiles/web-react.v1.json").chmod(0)
        self.assertEqual(self.go("--verify")["onboarding"], "verified")
        self.overrides(self.a, limits={"max_attempts": 1})
        self.differs(h, "overrides", absent=["not checked"])

    def test_no_part_of_the_configuration_hides_another(self):
        copy = self.w.own_checkout()
        h = self.hash()
        self.do(h=h)
        profile, shipped = copy / "policy/profiles/cli.v1.json", copy / "policy/global.json"
        original = json.loads(shipped.read_text())
        for what, change in {"overrides": lambda: self.overrides(self.a, limits={"max_attempts": 1}),
                             "global": lambda: shipped.write_text(json.dumps({**original, "version": 2}))}.items():
            with self.subTest(what):
                self.go("--verify")
                change()
                profile.chmod(0)
                self.differs(h, what, "cli.v1.json cannot be read")
                profile.chmod(0o644)
                shipped.write_text(json.dumps(original))
                self.overrides_path(self.a).unlink(missing_ok=True)

    def test_a_policy_older_than_one_used_on_this_host_is_a_difference(self):
        """Another project already has version 2: going back to 1 is what a plan would refuse too."""
        copy = self.w.own_checkout()
        h = self.hash()
        self.do(h=h)
        self.go("--verify")
        shipped = copy / "policy/global.json"
        first = shipped.read_text()
        shipped.write_text(json.dumps({**json.loads(first), "version": 2}))
        self.register("b", "beta")
        self.apply("beta", check=True)
        shipped.write_text(first)
        self.init(rc=1)
        for mode in (0o644, 0):  # also when the profile cannot be read now
            (copy / "policy/profiles/cli.v1.json").chmod(mode)
            self.differs(h, "older" if mode else "cli.v1.json cannot be read")
        (copy / "policy/profiles/cli.v1.json").chmod(0o644)

    def test_an_identity_that_cannot_be_checked_does_not_hide_the_configuration(self):
        h = self.hash()
        self.do(h=h)
        self.go("--verify")
        err = self.go("--verify", rc=2, SHIM_NODE_IDS="{}").stderr
        self.assertEqual(err.count("could not be verified"), 1)
        self.overrides_path(self.a).write_text("{")
        err = self.go("--verify", rc=1, SHIM_NODE_IDS="{}").stderr
        self.assertIn("overrides", err)
        self.assertIn("node_id", err)
        self.assertEqual(self.onboarding(), ("applied", h))

    def test_a_git_that_does_not_start_does_not_hide_an_artifact(self):
        h, real = self.hash(), bootstrap.gitio.git
        self.do(h=h)
        self.go("--verify")

        def git(args, *a, **kw):
            if "for-each-ref" in args:
                raise executables.ProgramError("git is not there")
            return real(args, *a, **kw)
        with unittest.mock.patch.object(bootstrap.gitio, "git", git):
            self.go("--verify", rc=2)
            (self.repo / "CLAUDE.md").unlink()
            self.differs(h, "CLAUDE.md", "git is not there")

    def test_only_a_listing_without_the_name_proves_that_a_file_is_absent(self):
        h, real_open = self.hash(), os.open
        self.do(h=h)
        self.go("--verify")

        def opened(path, *a, **kw):
            if path == "AGENTS.md":
                raise FileNotFoundError(errno.ENOENT, "No such file or directory")
            return real_open(path, *a, **kw)
        with unittest.mock.patch.object(os, "open", opened):
            self.go("--verify", rc=2)
        self.assertEqual(self.onboarding(), ("verified", h))
        (self.repo / "AGENTS.md").unlink()
        with unittest.mock.patch.object(bootstrap, "_listed", side_effect=OSError(errno.EIO, "Input/output error")):
            self.go("--verify", rc=2)
        self.differs(h, "AGENTS.md: does not have")

    def test_a_blocked_project_is_not_verified(self):
        h = self.hash()
        self.do(h=h)
        for repo in ("other", "fixture-a"):
            self.w.git("remote", "set-url", "origin", f"https://github.com/synthetic/{repo}.git", cwd=self.repo)
            self.doctor()
        self.differs(h, "BLOCKED")

    def test_the_registry_itself_refuses_to_verify_what_is_not_finished(self):
        h, plan = self.hash(), self.init()["plan"]
        store = registry.Store(self.db, cli.schema.Validator.from_dir(cli.SCHEMAS), create=False)
        self.addCleanup(store.close)
        with self.assertRaises(registry.RegistryError):
            store.record_verification(store.get("alpha"), True)
        store.begin_bootstrap(store.get("alpha"), "apply", h, {"plan": plan, "replaced": {}})
        for verified in (True, False):
            with self.assertRaises(registry.RegistryError):
                store.record_verification(store.get("alpha"), verified)
        self.assertEqual(self.onboarding(), ("planned", h))

    def test_nor_a_second_operation_over_a_finished_one(self):
        self.do()
        h, plan = self.hash(), self.init()["plan"]
        store = registry.Store(self.db, cli.schema.Validator.from_dir(cli.SCHEMAS), create=False)
        self.addCleanup(store.close)
        store.begin_bootstrap(store.get("alpha"), "apply", h, {"plan": plan, "replaced": {}})
        with self.assertRaises(registry.RegistryError):
            store.record_verification(store.get("alpha"), True)
        self.assertEqual(self.onboarding(), ("planned", h))


class Rollback(Base):
    def test_the_configuration_stays(self):
        h = self.hash()
        self.do(h=h)
        config = self.record()["config"]
        out = self.undo(h)
        self.assertEqual((self.record()["config"], self.onboarding(), out["onboarding"]), (config, ("none", None), "none"))
        dump = self.dump(self.a)
        self.assertEqual(self.undo(h)["action"], "unchanged")
        self.assertEqual(self.dump(self.a), dump)
        self.refused(self.undo("sha256:" + "0" * 64, rc=1), "last")
        self.do()  # and it can be applied again
        self.assertEqual(self.onboarding()[0], "applied")

    def test_only_the_last_plan_can_be_undone_and_each_one_in_turn(self):
        self.files(BROWNFIELD["both"])
        trees, hashes = [self.tree()], [self.hash()]
        self.do(h=hashes[0])
        trees.append(self.tree())
        self.write({"Makefile": "lint:\n"})
        makefile = self.tree()["Makefile"]
        hashes.append(self.hash())
        self.do(h=hashes[1])
        self.assertNotEqual(self.tree()["AGENTS.md"], trees[1]["AGENTS.md"])
        for wrong in (hashes[0], "sha256:" + "0" * 64):
            self.refused(self.undo(wrong, rc=1), "last")
        self.go("--verify")
        self.undo(hashes[1])
        self.assertEqual((self.tree(), self.onboarding()), ({**trees[1], "Makefile": makefile}, ("applied", hashes[0])))
        self.undo(hashes[0])
        self.assertEqual((self.tree(), self.onboarding()), ({**trees[0], "Makefile": makefile}, ("none", None)))

    def test_the_same_plan_applied_twice_is_undone_twice(self):
        self.apply(check=True)
        before, h = self.tree(), self.hash()
        self.do(h=h)
        for name in ("AGENTS.md", "CLAUDE.md"):
            (self.repo / name).unlink()
        self.assertEqual(self.do(h=h)["action"], "applied")
        self.assertEqual(self.undo(h)["onboarding"], "applied")
        self.assertEqual(self.undo(h)["onboarding"], "none")
        self.assertEqual(self.undo(h)["action"], "unchanged")
        self.assertEqual(self.tree(), before)

    def test_an_edited_file_stops_the_whole_rollback(self):
        for edited in ("AGENTS.md", "CLAUDE.md"):
            with self.subTest(edited):
                self.files(BROWNFIELD["both"])
                h = self.hash()
                self.do(h=h)
                with open(self.repo / edited, "a") as f:
                    f.write("later\n")
                tree, dump = self.tree(), self.dump(self.a)
                self.refused(self.undo(h, rc=1), edited, "--keep-changed")
                self.assertEqual((self.tree(), self.dump(self.a)), (tree, dump))
                out = self.undo(h, "--keep-changed")
                self.assertEqual(out["files"][edited], "kept")
                other = {"AGENTS.md": "CLAUDE.md", "CLAUDE.md": "AGENTS.md"}[edited]
                self.assertEqual(self.tree()[edited], tree[edited])
                self.assertEqual((self.repo / other).read_bytes(), BROWNFIELD["both"][other])
                self.assertEqual(self.onboarding(), ("none", None))

    def test_a_file_the_operator_removed_or_restored(self):
        self.files(BROWNFIELD["only AGENTS.md"])
        h = self.hash()
        self.do(h=h)
        (self.repo / "CLAUDE.md").unlink()  # as before: nothing to undo
        self.undo(h)
        self.assertNotIn("CLAUDE.md", self.tree())
        h = self.hash()
        self.do(h=h)
        (self.repo / "AGENTS.md").unlink()
        self.refused(self.undo(h, rc=1), "AGENTS.md")
        self.undo(h, "--keep-changed")
        self.assertNotIn("AGENTS.md", self.tree())

    def test_permissions_changed_later_are_kept(self):
        self.files(BROWNFIELD["both"])
        h = self.hash()
        self.do(h=h)
        (self.repo / "AGENTS.md").chmod(0o600)
        self.undo(h)
        self.assertEqual(stat.S_IMODE((self.repo / "AGENTS.md").stat().st_mode), 0o600)

    def test_a_checkout_replaced_during_the_check_is_not_written_to(self):
        rec, env = self.record(), self.w.env()

        def swap(result):
            def call(*_):
                self.repo.rename(self.w.root / "old")
                shutil.copytree(self.w.root / "old", self.repo)
                return result
            return call
        with unittest.mock.patch.object(identity, "recheck", swap(([], None))), self.assertRaisesRegex(bootstrap.BootstrapError, "replaced"), \
                bootstrap.checkout(rec, self.w.roots, self.w.ghome, env):
            self.fail("given a directory that was not checked")
        shutil.rmtree(self.w.root / "old")
        with unittest.mock.patch.object(identity, "recheck", lambda *_: ([], None)), bootstrap.checkout(rec, self.w.roots, self.w.ghome, env) as fd, \
                unittest.mock.patch.object(bootstrap.gitio, "git", swap("")), self.assertRaisesRegex(bootstrap.BootstrapError, "replaced"):
            bootstrap.look(rec, fd, env)

    def permissions(self):
        """Ways of changing who may do what with CLAUDE.md, and how to take each back."""
        f = self.repo / "CLAUDE.md"
        mode = stat.S_IMODE(f.stat().st_mode)
        yield "wider", lambda: f.chmod(mode | 0o111), lambda: f.chmod(mode)
        yield "narrower", lambda: f.chmod(0o600), lambda: f.chmod(mode)
        gid = f.stat().st_gid
        other = next((g for g in os.getgroups() if g != gid), None)
        if other is not None:
            yield "group", lambda: os.chown(f, -1, other), lambda: (os.chown(f, -1, gid), f.chmod(mode))
        if sys.platform == "darwin":
            yield "acl", lambda: subprocess.run(["/bin/chmod", "+a", "everyone deny execute", f], check=True), lambda: subprocess.run(["/bin/chmod", "-N", f], check=True)
            yield "protected", lambda: subprocess.run(["/bin/chmod", "+a", "everyone deny delete", f], check=True), lambda: subprocess.run(["/bin/chmod", "-N", f], check=True)
            yield "flag", lambda: os.chflags(f, stat.UF_HIDDEN), lambda: os.chflags(f, 0)
        else:
            f.chmod(0o644)
            try:  # version 2: the owner rw-, user 65534 r--, the group, the mask and others r--; the mode stays 0644
                acl = struct.pack("<I", 2) + b"".join(struct.pack("<HHi", *e) for e in ((1, 6, -1), (2, 4, 65534), (4, 4, -1), (16, 4, -1), (32, 4, -1)))
                os.setxattr(f, "system.posix_acl_access", acl)
                os.removexattr(f, "system.posix_acl_access")
            except OSError:
                return
            finally:
                f.chmod(mode)
            if self.nodump(f, True):
                self.nodump(f, False)
                yield "flag", lambda: self.nodump(f, True), lambda: self.nodump(f, False)
            yield "acl", lambda: os.setxattr(f, "system.posix_acl_access", acl), lambda: (os.removexattr(f, "system.posix_acl_access"), f.chmod(mode))

    def test_permissions_changed_on_a_created_file_stop_the_rollback(self):
        """R2: the file is Greenlight's, but its permissions are now a decision of the operator."""
        self.files(BROWNFIELD["only AGENTS.md"])
        before, h = self.tree(), self.hash()
        self.do(h=h)
        applied = self.tree()
        for what, change, back in list(self.permissions()):
            with self.subTest(what):
                change()
                tree, dump, attributes = self.tree(), self.dump(self.a), self.attributes("CLAUDE.md")
                self.refused(self.undo(h, rc=1), "CLAUDE.md", "--keep-changed", "Nothing was undone")
                self.assertEqual((self.tree(), self.dump(self.a), self.attributes("CLAUDE.md")), (tree, dump, attributes))
                back()
                self.assertEqual(self.tree(), applied)
        self.undo(h)  # as Greenlight left it again
        self.assertEqual(self.tree(), before)

    @unittest.skipUnless(sys.platform == "darwin", "macOS ACLs")
    def test_a_flag_of_the_whole_acl_is_a_permission_too(self):
        subprocess.run(["/bin/chmod", "+a", "everyone deny execute,file_inherit,only_inherit", self.repo], check=True)
        h = self.hash()
        self.do(h=h)
        entries = self.attributes("CLAUDE.md")
        self.assertIn("inherited", str(entries))
        self.no_inherit(self.repo / "CLAUDE.md")
        self.assertEqual(self.attributes("CLAUDE.md"), entries)  # ls does not even show it
        self.refused(self.undo(h, rc=1), "CLAUDE.md")

    def test_keep_changed_keeps_a_file_whose_permissions_changed(self):
        self.files(BROWNFIELD["only AGENTS.md"])
        for what in ("wider", "narrower", "group", "acl", "protected", "flag"):
            with self.subTest(what):
                h = self.hash()
                self.do(h=h)
                case = next((c for c in self.permissions() if c[0] == what), None)
                if case is None:
                    self.undo(h)
                    continue
                case[1]()
                kept, attributes = self.tree()["CLAUDE.md"], self.attributes("CLAUDE.md")
                self.assertEqual(self.undo(h, "--keep-changed")["files"], {"CLAUDE.md": "kept", "AGENTS.md": "done"})
                self.assertEqual((self.tree()["CLAUDE.md"], self.attributes("CLAUDE.md")), (kept, attributes))
                self.assertEqual(((self.repo / "AGENTS.md").read_bytes(), self.onboarding()), (b"# Mine\n", ("none", None)))
                case[2]()
                (self.repo / "CLAUDE.md").unlink()

    @staticmethod
    def no_inherit(path):
        """The same entries, and a flag of the whole list."""
        with open(path, "rb") as f, onboarding._mac_acl(f.fileno()) as (libc, acl):
            flags = ctypes.c_void_p()
            assert libc.acl_get_flagset_np(acl, ctypes.byref(flags)) == 0 and libc.acl_add_flag_np(flags, 1 << 17) == 0
            onboarding._libc("acl_set_fd_np", f.fileno(), acl, 0x100)

    @staticmethod
    def nodump(path, on) -> bool:
        """chattr +d / -d (Linux): the one flag that the owner may set. False when the filesystem has none."""
        with open(path, "rb") as f:
            try:
                now, = struct.unpack("l", fcntl.ioctl(f, 0x80086601, struct.pack("l", 0)))
                fcntl.ioctl(f, 0x40086602, struct.pack("l", now | 0x40 if on else now & ~0x40))
            except OSError:
                return False
        return True

    def attributes(self, name):
        return Brownfield.attributes(self, self.repo / name)

    def test_keep_changed_also_keeps_a_modified_file_that_is_protected_now(self):
        self.files(BROWNFIELD["both"])
        h = self.hash()
        self.do(h=h)
        if sys.platform == "darwin":
            os.chflags(self.repo / "AGENTS.md", stat.UF_HIDDEN)
        elif not self.nodump(self.repo / "AGENTS.md", True):
            self.skipTest("this filesystem has no flags")
        tree = self.tree()
        self.refused(self.undo(h, rc=1), "AGENTS.md")
        self.assertEqual(self.tree(), tree)
        self.assertEqual(self.undo(h, "--keep-changed")["files"], {"AGENTS.md": "kept", "CLAUDE.md": "done"})
        self.assertEqual((self.tree()["AGENTS.md"], self.tree()["CLAUDE.md"][1]), (tree["AGENTS.md"], BROWNFIELD["both"]["CLAUDE.md"]))

    def test_a_replaced_file_is_not_followed(self):
        h = self.hash()
        self.do(h=h)
        outside = self.w.tmp / "outside.md"
        shutil.move(self.repo / "AGENTS.md", outside)
        (self.repo / "AGENTS.md").symlink_to(outside)
        data = outside.read_bytes()
        self.refused(self.undo(h, rc=1), "AGENTS.md")
        self.undo(h, "--keep-changed")
        self.assertTrue((self.repo / "AGENTS.md").is_symlink())
        self.assertEqual(outside.read_bytes(), data)

    def test_a_file_that_was_right_already_is_not_greenlights(self):
        """Killed between the two files; then the operator writes the second one, as it was planned."""
        f = Faults.make(self)
        f.child(f.kill, HALFWAY - 2, *APPLY, f.h)
        self.files({"CLAUDE.md": b"@AGENTS.md\n"})
        for finish in ([], [*APPLY]):
            f.save()
            if finish:
                self.assertEqual(self.do(h=f.h)["files"], {"AGENTS.md": "done", "CLAUDE.md": "kept"})
            self.undo(f.h)
            self.assertEqual(self.tree(), {**f.before, "CLAUDE.md": self.tree()["CLAUDE.md"]})
            f.restore()

    def test_a_blocked_project_can_be_rolled_back_and_stays_blocked(self):
        h = self.hash()
        before = self.tree()
        self.do(h=h)
        origin = "https://github.com/synthetic/fixture-a.git"
        self.w.git("remote", "set-url", "origin", "https://github.com/synthetic/other.git", cwd=self.repo)
        self.doctor()
        self.refused(self.undo(h, rc=1), "does not match its record")
        self.w.git("remote", "set-url", "origin", origin, cwd=self.repo)
        self.assertEqual(self.undo(h)["lifecycle"], "BLOCKED")
        self.assertEqual({k: v for k, v in self.tree().items()}, before)

    def test_nothing_to_undo(self):
        self.refused(self.undo(self.hash(), rc=1), "last")


class Manifest(Base):
    def test_the_status_shows_what_was_planned_and_what_was_done(self):
        self.files({"AGENTS.md": f"# Private\n{OLD_BLOCK}".encode()})
        self.assertEqual(self.status()["operations"], [])
        h = self.hash()
        op = self.do(h=h)["operation_id"]
        self.undo(h)
        out = self.status()
        self.assertEqual([(o["kind"], o["plan_hash"], o["finished"]) for o in out["operations"]], [("apply", h, True), ("rollback", h, True)])
        first, second = out["operations"]
        self.assertEqual((first["operation_id"], second["undoes"]), (op, op))
        self.assertEqual([(f["path"], f["action"]) for f in first["files"]], [("AGENTS.md", "modify"), ("CLAUDE.md", "create")])
        steps = [(e["step"], e["status"]) for e in first["events"]]
        self.assertEqual(steps, [(p, s) for p in ("AGENTS.md", "CLAUDE.md") for s in ("intent", "staged", "done")] + [("operation", "done")])
        steps = [(e["step"], e["status"]) for e in second["events"]]
        self.assertEqual(steps, [(p, s) for p in ("CLAUDE.md", "AGENTS.md") for s in ("intent", "staged", "done")] + [("operation", "done")])
        self.assertNotIn("Private", json.dumps(out))
        self.assertNotIn("an older block", json.dumps(out))
        self.assertEqual((out["configured"], out["onboarding"], out["approved"], out["pending"]), (True, "none", False, None))
        self.assertEqual(first["profile"], {"name": "cli", "version": 1})
        self.assertEqual(first["config"]["effective_config_hash"], self.record()["config"]["effective_config_hash"])
        self.assertEqual((second["profile"], second["config"], second["files"]), (None, None, None))
        lines = self.w.run("bootstrap", "status", "--project", "alpha", check=True).stdout.splitlines()
        self.assertEqual([line for line in lines if not line.startswith("20")],
                         ["'alpha' REGISTERED", f"configuration applied: {out['effective_config_hash']}", "onboarding: none", "approved: no",
                          "  done AGENTS.md", "  done CLAUDE.md", "  done CLAUDE.md", "  done AGENTS.md"])
        self.assertEqual([line.split(" ", 1)[1] for line in lines if line.startswith("20")], [f"apply {h}: finished", f"rollback {h}: finished"])

    def test_the_status_is_read_at_one_moment(self):
        """An apply that starts between the two reads must not look like an inconsistent registry."""
        h, real = self.hash(), registry.load_operations

        def late(conn, rec):
            subprocess.Popen([str(CLI), "init", "--project", "alpha", "--apply", "--plan-hash", h], env=self.w.env(),
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            time.sleep(1.5)
            return real(conn, rec)
        with unittest.mock.patch.object(registry, "load_operations", late):
            p = forked(self.w, ["bootstrap", "status", "--project", "alpha"])
        self.assertEqual(p.returncode, 0, p.stderr)
        until = time.monotonic() + 30
        while self.onboarding()[0] != "applied" and time.monotonic() < until:
            time.sleep(0.1)
        self.assertEqual(self.onboarding()[0], "applied")
        with registry.project_lock(self.w.ghome, self.a, 10):  # and that process is over
            pass

    def test_the_history_is_append_only(self):
        self.do()
        for s in ("UPDATE bootstrap_operations SET plan_hash = 'x'", "DELETE FROM bootstrap_operations", "DELETE FROM bootstrap_events",
                  "UPDATE bootstrap_events SET status = 'x'", "INSERT OR REPLACE INTO bootstrap_events SELECT * FROM bootstrap_events",
                  "INSERT OR REPLACE INTO bootstrap_operations SELECT * FROM bootstrap_operations"):
            with self.subTest(s), self.assertRaises(sqlite3.IntegrityError):
                self.sql(s)

    def test_an_altered_rollback_is_refused(self):
        self.files(BROWNFIELD["both"])
        hashes = []
        for change in ({}, {"Makefile": "lint:\n"}):
            self.write(change)
            hashes.append(self.hash())
            self.do(h=hashes[-1])
        self.undo(hashes[1])
        saved = self.db.read_bytes()
        last = "WHERE kind = 'rollback'"
        first = "(SELECT operation_id FROM bootstrap_operations WHERE seq = 1)"
        for s in (f"UPDATE bootstrap_operations SET undoes = NULL {last}", f"UPDATE bootstrap_operations SET undoes = {first} {last}",
                  f"UPDATE bootstrap_operations SET plan_hash = '{hashes[0]}' {last}", f"UPDATE bootstrap_operations SET undoes = {first}, plan_hash = '{hashes[0]}' {last}",
                  f"UPDATE bootstrap_operations SET manifest_json = '{{}}' {last}", "UPDATE bootstrap_operations SET undoes = operation_id WHERE seq = 1",
                  f"DELETE FROM bootstrap_events WHERE step = 'operation' AND operation_id = {first}"):
            with self.subTest(s):
                self.sql("DROP TRIGGER bootstrap_operations_no_update", "DROP TRIGGER bootstrap_events_no_delete", s)
                self.refused(self.w.run("bootstrap", "status", "--project", "alpha"), "inconsistent")
                for f in self.w.db_files():
                    f.unlink()
                self.db.write_bytes(saved)

    def test_the_text_output(self):
        def lines(*args):
            return self.w.run("init", "--project", "alpha", *args, check=True).stdout.splitlines()
        self.assertIn("configuration applied: no", self.w.run("bootstrap", "status", "--project", "alpha", check=True).stdout)
        h = self.hash()
        self.assertEqual(lines(*APPLY, h), [f"applied: 'alpha' {h}", "  done AGENTS.md", "  done CLAUDE.md",
                                            "onboarding: applied; REGISTERED; this is not an approval, and the project is not READY"])
        self.assertEqual(lines(*ROLLBACK, h), [f"rolled-back: 'alpha' {h}", "  done CLAUDE.md", "  done AGENTS.md",
                                               "onboarding: none; REGISTERED; the configuration stays as it is"])
        self.assertEqual(lines(*ROLLBACK, h)[0], f"unchanged: 'alpha' {h}")

    def test_the_record_must_name_the_plan_that_is_applied(self):
        self.do()
        with contextlib.closing(sqlite3.connect(self.db)) as c:
            c.execute("BEGIN")
            rec = self.record()
            registry.load_operations(c, rec)
            for wrong in ({"plan_hash": None}, {"plan_hash": "sha256:" + "0" * 64}, {"state": "none"}, {"state": "planned"}):
                with self.assertRaises(registry.InconsistentRecord):
                    registry.load_operations(c, {**rec, "onboarding": {**rec["onboarding"], **wrong}})

    def test_an_altered_history_is_refused(self):
        h = self.hash()
        self.do(h=h)
        tree = self.tree()
        drop = "DROP TRIGGER bootstrap_operations_no_update", "DROP TRIGGER bootstrap_events_no_delete"
        saved = self.db.read_bytes()
        for s in ("UPDATE bootstrap_operations SET manifest_json = replace(manifest_json, 'AGENTS.md', '../evil.md')",
                  "UPDATE bootstrap_operations SET manifest_json = '{'", "UPDATE bootstrap_operations SET manifest_json = NULL",
                  "UPDATE bootstrap_operations SET kind = 'rollback'", "DELETE FROM bootstrap_events WHERE step = 'operation'"):
            with self.subTest(s):
                self.sql(*drop, s)
                self.refused(self.undo(h, rc=1), "inconsistent")
                self.refused(self.w.run("bootstrap", "status", "--project", "alpha"), "inconsistent")
                self.assertEqual(self.tree(), tree)
                for f in self.w.db_files():
                    f.unlink()
                self.db.write_bytes(saved)

    def test_a_database_from_p3_is_used_as_it_is(self):
        self.sql(*(f"DROP TABLE bootstrap_{t}" for t in ("events", "operations")))
        before = self.w.snapshot()
        self.status()
        self.hash()
        self.assertEqual(self.w.snapshot(), before)
        self.do()
        self.assertEqual(self.onboarding()[0], "applied")


class Exclusion(Base):
    """AC4."""

    @contextlib.contextmanager
    def held(self, pid):
        fd = os.open(self.w.ghome / f"project-{pid}.lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def test_one_operation_per_project_at_a_time(self):
        b = self.register("b", "beta")
        self.write(GREENFIELD["cli"], self.w.root / "b")
        h, hb = self.hash(), self.hash(ref="beta")
        tree = self.tree()
        with self.held(self.a):
            for args in (["--apply", "--plan-hash", h], ["--rollback", "--plan-hash", h], ["--verify"]):
                self.refused(self.go(*args, rc=1), "another operation")
            self.assertEqual(self.tree(), tree)
            self.go("--apply", "--plan-hash", hb, ref="beta")
        with self.held(b):
            self.do(h=h)

    def test_config_apply_waits_for_the_project(self):
        with self.held(self.a):
            p = subprocess.Popen([str(self.w.cli), "config", "apply", "--project", "alpha", "--profile", "cli@1"], env=self.w.env(),
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            with self.assertRaises(subprocess.TimeoutExpired):
                p.wait(1.5)
        p.communicate(timeout=30)
        self.assertEqual(p.returncode, 0)

    def test_racing_applies_write_once(self):
        self.files(BROWNFIELD["both"])
        h = self.hash()
        argv = [str(self.w.cli), "init", "--project", "alpha", "--apply", "--plan-hash", h]
        ps = [subprocess.Popen(argv, env=self.w.env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(4)]
        out = [(*p.communicate(timeout=60), p.returncode) for p in ps]
        self.assertIn(0, [rc for *_, rc in out])
        for _, err, rc in out:
            self.assertIn(rc, (0, 1))
            if rc:
                self.assertIn("another operation", err)
        self.assertEqual((self.repo / "AGENTS.md").read_text().count(BEGIN), 1)
        self.assertEqual((self.repo / "CLAUDE.md").read_text().count("@AGENTS.md"), 1)
        self.assertEqual(len(self.status()["operations"]), 1)

    def test_the_lock_ends_with_the_operation(self):
        before = len(os.listdir("/dev/fd"))
        for _ in range(2):
            with registry.project_lock(self.w.ghome, self.a), self.assertRaises(registry.RegistryError), registry.project_lock(self.w.ghome, self.a):
                pass
        self.assertEqual(len(os.listdir("/dev/fd")), before)

    def test_an_unsafe_lock_file_is_refused(self):
        (self.w.ghome / f"project-{self.a}.lock").symlink_to(self.repo / "README.md")
        self.go("--apply", "--plan-hash", self.hash(), rc=2)


class Settling(unittest.TestCase):
    """What becomes of the file beside the artifact, for every state an interruption and an operator can leave."""
    TMP = ".greenlight-x-AGENTS.md"

    def setUp(self):
        self.dir = pathlib.Path(tempfile.mkdtemp(prefix="greenlight-core-"))
        self.addCleanup(shutil.rmtree, self.dir)
        self.fd = os.open(self.dir, os.O_RDONLY)
        self.addCleanup(os.close, self.fd)
        self.log = []

    def note(self, status, access=None):
        self.log.append(status)

    def step(self, old, new):
        return onboarding.Step("AGENTS.md", *(None if x is None else bootstrap.sha256(x) for x in (old, new)), None)

    def put(self, target, tmp):
        for name, data in (("AGENTS.md", target), (self.TMP, tmp)):
            (self.dir / name).unlink(missing_ok=True)
            if data is not None:
                (self.dir / name).write_bytes(data)

    def got(self):
        return tuple((self.dir / n).read_bytes() if (self.dir / n).exists() else None for n in ("AGENTS.md", self.TMP))

    def test_every_state(self):
        old, new, edit, other = b"old", b"new", b"edit", b"other"
        change, removal = self.step(old, new), self.step(old, None)
        for step, status, target, tmp, then, log in (
                (change, "staged", old, None, old, []),
                (change, None, old, b"ne", old, []),
                (change, "intent", old, b"ne", old, []),
                (change, "intent", edit, b"ne", edit, []),
                (change, "staged", old, new, old, ["intent"]),
                (change, "staged", None, new, None, ["intent"]),
                (change, "staged", new, new, new, ["intent"]),
                (change, "staged", new, old, new, []),
                (change, "staged", other, old, other, []),
                (change, "staged", None, old, None, []),
                (change, "staged", new, edit, edit, ["displaced"]),
                (change, "staged", None, edit, edit, ["displaced"]),
                (change, "displaced", new, edit, edit, ["displaced"]),
                (change, "displaced", edit, new, edit, ["intent"]),
                (change, "displaced", edit, old, "refused", []),  # a second edit, back to what it was
                (change, "staged", other, edit, "refused", []),
                (removal, "staged", None, old, None, ["done"]),
                (removal, "done", old, old, old, []),
                (removal, "staged", other, old, other, ["done"]),
                (removal, "staged", None, edit, edit, ["displaced"]),
                (removal, "staged", other, edit, "refused", []),
                (removal, "staged", old, None, old, [])):
            with self.subTest(status=status, target=target, tmp=tmp, removal=step is removal):
                self.log.clear()
                self.put(target, tmp)
                if then == "refused":
                    with self.assertRaisesRegex(bootstrap.BootstrapError, self.TMP):
                        onboarding._settle(self.fd, step, self.TMP, status, self.note)
                    self.assertEqual(self.got(), (target, tmp))
                else:
                    onboarding._settle(self.fd, step, self.TMP, status, self.note)
                    self.assertEqual(self.got(), (then, None))
                self.assertEqual(self.log, log)

    def test_other_permissions_are_an_edit(self):
        self.put(b"new", b"old")
        for displaced in (b"old", b"new"):  # even when the content is what was planned
            self.log.clear()
            self.put(b"new", displaced)
            for name in ("AGENTS.md", self.TMP):
                (self.dir / name).chmod(0o640)
            access = onboarding._access(self.fd, self.TMP)
            (self.dir / self.TMP).chmod(0o600)
            onboarding._settle(self.fd, self.step(b"old", b"new"), self.TMP, "staged", self.note, access)
            self.assertEqual((self.got(), self.log), ((displaced, None), ["displaced"]))
            self.assertEqual(stat.S_IMODE((self.dir / "AGENTS.md").stat().st_mode), 0o600)

    def test_stopped_while_settling_and_settled_again(self):
        """Every call fails once, before or after its effect; the next attempt starts from what is recorded."""
        change, removal = self.step(b"old", b"new"), self.step(b"old", None)
        for step, target in ((change, b"new"), (change, None), (removal, None)):
            for name in ("_rename", "log", "unlink"):
                for effect in (False, True):
                    with self.subTest(step=step.new, target=target, stopped_at=name, effect=effect):
                        self.put(target, b"edit")
                        self.log[:] = ["staged"]
                        stop = [True]

                        def stopping(real):
                            def call(*a, **kw):
                                if not stop:
                                    return real(*a, **kw)
                                stop.clear()
                                if effect:
                                    real(*a, **kw)
                                raise OSError
                            return call
                        with unittest.mock.patch.object(onboarding, "_rename", stopping(onboarding._rename)) if name == "_rename" else \
                                unittest.mock.patch.object(os, "unlink", stopping(os.unlink)) if name == "unlink" else contextlib.nullcontext(), \
                                contextlib.suppress(OSError, bootstrap.BootstrapError):
                            onboarding._settle(self.fd, step, self.TMP, "staged", stopping(self.note) if name == "log" else self.note)
                        onboarding._settle(self.fd, step, self.TMP, self.log[-1], self.note)
                        self.assertEqual(self.got(), (b"edit", None))
                        self.assertNotIn(self.log[-1], ("staged", "done"))  # what is there is not Greenlight's

    def test_an_edit_while_putting_back_is_kept_too(self):
        self.put(b"new", b"edit")
        real = onboarding._rename

        def rename(*a):
            (self.dir / "AGENTS.md").write_bytes(b"new, edited")
            real(*a)
        with unittest.mock.patch.object(onboarding, "_rename", rename), self.assertRaisesRegex(bootstrap.BootstrapError, self.TMP):
            onboarding._settle(self.fd, self.step(b"old", b"new"), self.TMP, "staged", self.note)
        self.assertEqual(self.got(), (b"edit", b"new, edited"))

    def test_permissions_changed_while_putting_back_are_kept_too(self):
        self.put(b"new", b"edit")
        (self.dir / "AGENTS.md").chmod(0o640)
        access, real = onboarding._access(self.fd, "AGENTS.md"), onboarding._rename

        def rename(*a):
            (self.dir / "AGENTS.md").chmod(0o600)
            real(*a)
        for _ in range(2):  # and the next attempt does not remove it either
            with unittest.mock.patch.object(onboarding, "_rename", rename), self.assertRaisesRegex(bootstrap.BootstrapError, self.TMP):
                onboarding._settle(self.fd, self.step(b"old", b"new"), self.TMP, self.log[-1] if self.log else "staged", self.note, access)
            self.assertEqual(self.got(), (b"edit", b"new"))

    def test_a_file_that_changes_while_it_is_looked_at_is_not_removed(self):
        self.put(None, b"old")
        access, real = onboarding._access(self.fd, self.TMP), onboarding._access

        def looked(fd, name):
            answer = real(fd, name)
            (self.dir / name).chmod(0o600)  # what was read is not so any more
            return answer
        time.sleep(0.02)
        with unittest.mock.patch.object(onboarding, "_access", looked):
            onboarding._settle(self.fd, self.step(b"old", None), self.TMP, "staged", self.note, access)
        self.assertEqual((self.got(), self.log), ((b"old", None), ["displaced"]))
        self.assertEqual(stat.S_IMODE((self.dir / "AGENTS.md").stat().st_mode), 0o600)

    def test_a_flag_that_greenlight_gave_it_does_not_keep_a_file(self):
        """A file created in a directory with chattr +d has the flag from the start."""
        self.put(b"old", None)
        with unittest.mock.patch.object(onboarding, "_flags", lambda f: 0x40):
            access = onboarding._access(self.fd, "AGENTS.md")
            onboarding.check(self.fd, [self.step(b"old", None)._replace(access=access)])
            with self.assertRaisesRegex(bootstrap.BootstrapError, "flags"):
                onboarding.check(self.fd, [self.step(b"old", b"new")])

    def test_what_cannot_go_back_is_said(self):
        self.put(None, b"edit")
        for _ in range(2):
            with unittest.mock.patch.object(onboarding, "_rename", side_effect=PermissionError(errno.EACCES, "Permission denied")), \
                    self.assertRaisesRegex(bootstrap.BootstrapError, f"put back.*{self.TMP}"):
                onboarding._settle(self.fd, self.step(b"old", None), self.TMP, self.log[-1] if self.log else "staged", self.note)
            self.assertEqual(self.got(), (None, b"edit"))
        onboarding._settle(self.fd, self.step(b"old", None), self.TMP, self.log[-1], self.note)
        self.assertEqual(self.got(), (b"edit", None))

    def test_a_group_that_changes_while_it_is_copied_is_an_edit_not_a_failure(self):
        self.put(b"old", None)
        path, real = self.dir / "AGENTS.md", onboarding._copy_metadata
        other = next((g for g in os.getgroups() if g != path.stat().st_gid), None)
        if other is None:
            self.skipTest("the user has one group")

        def copy(src, to):
            os.chown(path, -1, other)
            real(src, to)
        with unittest.mock.patch.object(onboarding, "_copy_metadata", copy):
            onboarding._take(self.fd, self.step(b"old", b"new"), self.TMP, b"new", 0o022, self.note)
        self.assertEqual((self.got(), path.stat().st_gid, self.log[-1]), ((b"old", None), other, "intent"))

    def test_writing_uses_a_name_that_is_free_and_leaves_no_descriptor(self):
        step = self.step(b"old", b"new")
        self.put(b"old", None)
        before = len(os.listdir("/dev/fd"))
        onboarding._write(self.fd, step, self.TMP, b"new", 0o022)
        self.assertEqual((self.got(), len(os.listdir("/dev/fd"))), ((b"old", b"new"), before))
        outside = self.dir / "outside"
        for present in (lambda: (self.dir / self.TMP).write_bytes(b"x"), lambda: (self.dir / self.TMP).symlink_to(outside)):
            (self.dir / self.TMP).unlink()
            present()
            with self.assertRaises(FileExistsError):
                onboarding._write(self.fd, step, self.TMP, b"new", 0o022)
        self.assertFalse(outside.exists())
        self.assertEqual(len(os.listdir("/dev/fd")), before)

    @unittest.skipUnless(sys.platform == "darwin", "macOS ACLs")
    def test_an_acl_that_cannot_be_read_is_an_error(self):
        self.put(b"old", b"new")
        to = os.open(self.dir / self.TMP, os.O_RDWR)
        self.addCleanup(os.close, to)
        with self.assertRaises(OSError):
            onboarding._copy_acl(9999, to)

    def test_a_file_that_changed_after_it_was_copied_is_not_replaced(self):
        """Any change shows in the ctime, also one that neither the content nor the mode would tell."""
        self.put(b"old", None)
        path = self.dir / "AGENTS.md"

        def log(status, access=None):
            self.note(status)
            if status == "staged":
                time.sleep(0.02)
                os.link(path, self.dir / "x")
                os.unlink(self.dir / "x")
        onboarding._take(self.fd, self.step(b"old", b"new"), self.TMP, b"new", 0o022, log)
        self.assertEqual((self.got(), self.log), ((b"old", None), ["intent", "staged", "intent"]))

    @unittest.skipUnless(sys.platform == "darwin", "file flags are of macOS")
    def test_a_flag_set_meanwhile_is_an_edit(self):
        self.put(b"new", b"old")
        access = onboarding._access(self.fd, self.TMP)
        os.chflags(self.dir / self.TMP, stat.UF_HIDDEN)
        onboarding._settle(self.fd, self.step(b"old", b"new"), self.TMP, "staged", self.note, access)
        self.assertEqual((self.got(), (self.dir / "AGENTS.md").stat().st_flags & stat.UF_HIDDEN), ((b"old", None), stat.UF_HIDDEN))

    def test_every_flag_someone_can_set_counts(self):
        def flags(value):  # some only root can set
            if sys.platform == "darwin":
                return unittest.mock.patch.object(os, "fstat", lambda f: unittest.mock.Mock(st_flags=value))
            return unittest.mock.patch.object(fcntl, "ioctl", lambda f, request, buffer: struct.pack("l", value))
        names = {"immutable": 0x10, "append only": 0x20, "no dump": 0x40, "no atime": 0x80, "sync": 0x8, "verity": 0x100000}
        if sys.platform == "darwin":
            names = {n: getattr(stat, n) for n in ("UF_NODUMP", "UF_IMMUTABLE", "UF_APPEND", "UF_OPAQUE", "UF_HIDDEN", "SF_ARCHIVED", "SF_IMMUTABLE", "SF_APPEND")}
        for name, value in names.items():
            with flags(value):
                self.assertTrue(onboarding._flags(self.fd), name)
        with flags(stat.UF_COMPRESSED if sys.platform == "darwin" else 0x80000):  # how it is stored: compressed; extents
            self.assertFalse(onboarding._flags(self.fd))

    @unittest.skipIf(sys.platform == "darwin", "Linux file flags")
    def test_a_filesystem_without_flags_has_none_and_a_failure_is_a_failure(self):
        for e in (errno.ENOTTY, errno.EOPNOTSUPP):
            with unittest.mock.patch.object(fcntl, "ioctl", side_effect=OSError(e, "")):
                self.assertEqual(onboarding._flags(self.fd), 0)
        with unittest.mock.patch.object(fcntl, "ioctl", side_effect=OSError(errno.EIO, "")), self.assertRaises(OSError):
            onboarding._flags(self.fd)

    def test_looking_leaves_no_descriptor(self):
        self.put(b"old", None)
        before = len(os.listdir("/dev/fd"))
        step = self.step(b"old", None)
        onboarding.check(self.fd, [step._replace(access=onboarding._access(self.fd, "AGENTS.md"))])
        self.assertEqual(len(os.listdir("/dev/fd")), before)

    def test_a_manifest_is_not_authority_over_other_files(self):
        entry = {"path": "../evil.md", "action": "create", "before_sha256": None, "after_sha256": "x", "change": "create", "text": "x"}
        with self.assertRaises(registry.InconsistentRecord):
            onboarding.steps({"plan": {"files": [entry]}, "replaced": {}})

    def test_a_plan_that_does_not_give_what_it_promises(self):
        self.put(b"old", None)
        op = {"operation_id": "x", "last": {}, "access": {}}
        step = self.step(b"old", b"new")._replace(make=lambda old: b"something else")
        with self.assertRaises(registry.InconsistentRecord), onboarding.open_operation("h", "apply"):
            onboarding.perform(unittest.mock.Mock(), op, self.fd, [step], 0o022)
        self.assertEqual(self.got(), (b"old", None))

    def test_only_the_result_of_the_plan_is_recognized(self):
        f = {"path": "AGENTS.md", "action": "modify", "before_sha256": "a", "after_sha256": "b"}
        done = {**f, "action": "unchanged", "before_sha256": "b"}
        config = {"action": "apply", "current": 0, "proposed": 1}
        applied = {"files": [f], "config": config}
        now = {"files": [done], "config": {"action": "unchanged", "current": 1, "proposed": 1}}
        self.assertEqual(onboarding.as_planned(now, applied), applied)
        for other in ({**now, "files": [{**done, "before_sha256": "c"}]}, {**now, "config": {"action": "apply", "current": 1, "proposed": 2}},
                      {**now, "config": {"action": "apply", "current": 2, "proposed": 1}}):
            self.assertNotEqual(onboarding.as_planned(other, applied), applied)

    def test_a_created_file_without_a_record_of_its_permissions_is_not_removed(self):
        self.put(b"new", None)
        entry = {"path": "AGENTS.md", "action": "create", "change": "create", "text": "new", "before_sha256": None, "after_sha256": bootstrap.sha256(b"new")}
        op = {"manifest": {"plan": {"files": [entry]}, "replaced": {}}, "last": {"AGENTS.md": "done"}, "access": {}}
        with self.assertRaisesRegex(bootstrap.BootstrapError, "permissions"):
            onboarding.check(self.fd, onboarding.to_undo(op))
        op["access"]["AGENTS.md"] = onboarding._access(self.fd, "AGENTS.md")
        onboarding.check(self.fd, onboarding.to_undo(op))

    def test_a_rename_never_replaces(self):
        self.put(b"old", b"new")
        with self.assertRaises(FileExistsError):
            onboarding._rename(self.fd, self.TMP, "AGENTS.md", onboarding._NEW_NAME)
        self.assertEqual(self.got(), (b"old", b"new"))


# ------------------------------------------------------------------------------------------ faults
class Faults(Base):
    """Runs `main()` in a fork where something happens just before the n-th write: a kill, an error, or an edit.

    For a kill and an edit, right after one write is the same moment as right before the next. An error is also
    raised after each one: a call that had its effect and still failed.
    """

    def setUp(self):
        super().setUp()
        self.prepare()

    @classmethod
    def make(cls, test):
        """The same tools for a test of another class."""
        f = cls()
        f.w, f.a, f.db, f.repo = test.w, test.a, test.db, test.repo
        f.prepare()
        return f

    def prepare(self):
        self.files({"AGENTS.md": f"# Mine\n\n{OLD_BLOCK}\nafter\n".encode()})  # a replaced block, and a file to create
        self.before = self.tree()
        self.h = self.hash()
        self.saved = self.w.tmp / "saved"
        self.save()

    def save(self):
        shutil.rmtree(self.saved, ignore_errors=True)
        shutil.copytree(self.repo, self.saved / "repo", symlinks=True)
        shutil.copytree(self.w.ghome, self.saved / "state")

    def restore(self):
        for src, dst in ((self.saved / "repo", self.repo), (self.saved / "state", self.w.ghome)):
            shutil.rmtree(dst)
            shutil.copytree(src, dst, symlinks=True)

    def child(self, action, n, *args):
        """(return code or -signal, stderr, points passed) of `greenlight init --project alpha <args>`."""
        p = forked(self.w, ["init", "--project", "alpha", *args], lambda argv: self.with_faults(action, n, argv))
        err = p.stderr
        self.assertNotIn("Traceback", err)
        points = [line for line in err.splitlines() if line.startswith("points=")]
        return p.returncode, err, int(points[0][7:]) if points else None

    @staticmethod
    def with_faults(action, n, argv):
        real = {k: getattr(os, k) for k in ("open", "write", "fsync", "unlink", "fchmod")}
        rename, connect, count = onboarding._rename, sqlite3.connect, [0]

        def point(error=lambda: OSError(errno.ENOSPC, "No space left on device")):
            count[0] += 1
            if count[0] == n:
                action(error)

        def after(*error):
            if action is Faults.broken:
                point(*error)

        def around(f):
            def call(*a, **kw):
                point()
                out = f(*a, **kw)
                after()
                return out
            return call

        def opened(path, flags, *a, **kw):
            return (around(real["open"]) if flags & os.O_CREAT else real["open"])(path, flags, *a, **kw)

        def write(fd, data):
            point()
            part = real["write"](fd, data[:300])  # so a longer file is incomplete between two of them
            after()
            return part

        class Connection(sqlite3.Connection):
            def execute(self, sql, *a):
                if sql != "COMMIT":
                    return super().execute(sql, *a)
                point(lambda: sqlite3.OperationalError("disk I/O error"))
                out = super().execute(sql, *a)
                after(lambda: sqlite3.OperationalError("disk I/O error"))
                return out

        with unittest.mock.patch.multiple(os, open=opened, write=write, **{k: around(real[k]) for k in ("fsync", "unlink", "fchmod")}), \
                unittest.mock.patch.object(onboarding, "_rename", around(rename)), \
                unittest.mock.patch.object(registry.sqlite3, "connect", lambda *a, **kw: connect(*a, factory=Connection, **kw)), \
                unittest.mock.patch.object(identity, "recheck", lambda *a: ([], None)):  # covered by the CLI tests; here it is only slow
            rc = cli.main(argv)
        print(f"points={count[0]}", file=sys.stderr)
        return rc

    def each_point(self, action, *args, least):
        """Every point of the operation, one per round, from the same start. Yields (n, return code, stderr)."""
        self.restore()
        self.point = 0
        rc, err, points = self.child(action, 0, *args)
        self.assertEqual(rc, 0, err)
        self.assertGreaterEqual(points, least)
        for n in range(1, points + 1):
            self.restore()
            self.point = n
            yield n, *self.child(action, n, *args)[:2]

    def _formatMessage(self, msg, standard):
        return f"at point {getattr(self, 'point', '-')}: {super()._formatMessage(msg, standard)}"

    def finish(self, *args, rc=0):
        got, err, _ = self.child(lambda _: None, 0, *args)
        self.assertEqual(got, rc, err)
        return err

    def pending(self):
        with registry.snapshot(self.db) as conn:
            rec, _ = registry.load_one(conn, cli.schema.Validator.from_dir(cli.SCHEMAS), "alpha")
            return rec, registry.load_operations(conn, rec)[1:]

    # actions
    @staticmethod
    def kill(_):
        os.kill(os.getpid(), signal.SIGKILL)

    @staticmethod
    def broken(error):
        raise error()

    def applied_once(self):
        tree = self.tree()
        self.assertEqual(set(tree), {*self.before, "CLAUDE.md"})  # and no temporary file
        self.assertEqual(tree["AGENTS.md"][1].count(BEGIN.encode()), 1)
        self.assertTrue(tree["AGENTS.md"][1].startswith(b"# Mine\n\n") and tree["AGENTS.md"][1].endswith(b"\nafter\n"))
        self.assertEqual(tree["CLAUDE.md"][1], b"@AGENTS.md\n")
        rec, (stack, pending) = self.pending()
        self.assertEqual((rec["onboarding"]["state"], rec["onboarding"]["plan_hash"], rec["lifecycle"], len(stack), pending),
                         ("applied", self.h, "REGISTERED", 1, None))
        self.assertIsNotNone(rec["config"]["effective_config_hash"])

    def undone(self):
        self.assertEqual(self.tree(), self.before)
        rec, (stack, pending) = self.pending()
        self.assertEqual((rec["onboarding"]["state"], rec["onboarding"]["plan_hash"], stack, pending), ("none", None, [], None))


APPLY, ROLLBACK = ("--apply", "--plan-hash"), ("--rollback", "--plan-hash")
HALFWAY = 19  # AGENTS.md is written, CLAUDE.md is not


class Interrupted(Faults):
    """AC6: at every write, a kill and an error; then both ways out."""

    def intact(self):
        """Half way, every file is whole: as it was, or as planned."""
        data = (self.repo / "AGENTS.md").read_bytes()
        self.assertTrue(data == self.before["AGENTS.md"][1] or b"an older block" not in data and data.endswith(b"\nafter\n"))
        if (self.repo / "CLAUDE.md").exists():
            self.assertEqual((self.repo / "CLAUDE.md").read_bytes(), b"@AGENTS.md\n")

    def test_killed_applying_then_finished(self):
        for _, rc, _ in self.each_point(self.kill, *APPLY, self.h, least=26):
            self.assertEqual(rc, -signal.SIGKILL)
            self.intact()
            self.finish(*APPLY, self.h)
            self.applied_once()

    def test_killed_applying_then_rolled_back(self):
        started = 0
        for _, rc, _ in self.each_point(self.kill, *APPLY, self.h, least=26):
            self.assertEqual(rc, -signal.SIGKILL)
            _, (stack, pending) = self.pending()
            self.finish(*ROLLBACK, self.h, rc=0 if stack or pending else 1)
            started += bool(stack or pending)
            self.undone()
        self.assertGreater(started, 20)

    def test_failed_applying_then_finished_or_rolled_back(self):
        for n, rc, err in self.each_point(self.broken, *APPLY, self.h, least=45):
            self.assertIn(rc, (1, 2), err)
            self.intact()
            if rc == 2 and "--rollback" in err:
                self.assertRegex(err, r"writing failed \((No space left on device|disk I/O error)\)\. The operation is unfinished")
            _, (_, pending) = self.pending()
            if pending and "registry database" not in err:
                self.assertTrue("--rollback" in err or "bootstrap status" in err, err)
            if n % 2:
                self.finish(*APPLY, self.h)
                self.applied_once()
            elif pending:
                self.finish(*ROLLBACK, self.h)
                self.undone()

    def test_killed_rolling_back_then_finished(self):
        self.finish(*APPLY, self.h)
        self.save()
        for _, rc, _ in self.each_point(self.kill, *ROLLBACK, self.h, least=20):
            self.assertEqual(rc, -signal.SIGKILL)
            _, (_, pending) = self.pending()
            if pending:
                self.assertEqual(pending["kind"], "rollback")
                err = self.finish(*APPLY, self.h, rc=1)
                self.assertIn("rollback", err)
                self.assertNotIn("or undo it", err)
            self.finish(*ROLLBACK, self.h)
            self.undone()

    def test_the_second_of_two_operations_interrupted(self):
        self.finish(*APPLY, self.h)
        first = self.tree()
        self.write({"Makefile": "lint:\n"})
        self.h = self.hash()
        self.save()
        for n in (7, 13, 15, 16):  # before and after the exchange, and with nothing left but to say so
            self.restore()
            self.child(self.kill, n, *APPLY, self.h)
            self.assertIn("UNFINISHED", self.w.run("bootstrap", "status", "--project", "alpha", check=True).stdout)
            self.assertEqual(self.do(h=self.h)["action"], "applied")
            self.assertEqual(self.onboarding(), ("applied", self.h))
            self.child(self.kill, n, *ROLLBACK, self.h)
            self.finish(*ROLLBACK, self.h)
            self.assertEqual(self.tree()["AGENTS.md"], first["AGENTS.md"])
            self.assertEqual((self.onboarding()[0], len(self.pending()[1][0])), ("applied", 1))

    def test_a_chosen_profile_is_remembered_by_the_operation(self):
        self.ambiguous()
        self.h = self.hash("--profile", "web-react@1")
        self.child(self.kill, HALFWAY, *APPLY, self.h, "--profile", "web-react@1")
        self.finish(*APPLY, self.h)
        self.assertEqual(self.record()["config"]["profile"]["name"], "web-react")

    def test_a_rollback_that_fails_says_how_to_go_on(self):
        self.finish(*APPLY, self.h)
        rc, err, _ = self.child(self.broken, 12, *ROLLBACK, self.h)
        self.assertEqual(rc, 2)
        self.assertIn("The rollback is unfinished: repeat init --rollback", err)

    def test_nothing_unfinished_is_ever_eligible(self):
        """Before, during and after a kill at every write: never verified, approved or runnable, and nothing says so."""
        self.finish(*APPLY, self.h)
        self.finish("--verify")
        self.write({"Makefile": "lint:\n"})  # from here a second plan, over a verified first one
        second = self.hash()
        self.save()
        for args in ((*APPLY, second), (*ROLLBACK, self.h)):
            seen = set()
            for _ in self.each_point(self.kill, *args, least=12):
                rec, (_, pending) = self.pending()
                self.assertEqual((rec["lifecycle"], rec["config"]["approved_hash"], rec["credentials"]), ("REGISTERED", None, {"worker": None, "gate": None}))
                seen.add(rec["onboarding"]["state"])
                if pending:
                    self.assertEqual(rec["onboarding"]["state"], "planned")
                    self.assertIn("unfinished", self.finish("--verify", rc=1))
                    self.assertEqual(self.pending()[0]["onboarding"]["state"], "planned")
            self.assertEqual(seen, {"verified", "planned"})  # as it was, or unfinished

    def test_killed_twice(self):
        for first in (8, 14, 17, 22):
            for second in range(3, 27, 4):
                with self.subTest(first=first, second=second):
                    self.restore()
                    self.child(self.kill, first, *APPLY, self.h)
                    self.child(self.kill, second, *(APPLY if second % 8 == 3 else ROLLBACK), self.h)
                    _, (stack, pending) = self.pending()
                    if pending and pending["kind"] == "rollback":
                        self.finish(*ROLLBACK, self.h)
                    elif stack or pending:
                        self.finish(*APPLY, self.h)
                        self.applied_once()
                        continue
                    self.undone()

    def test_an_unfinished_operation_allows_only_its_own_two_ways_out(self):
        self.child(self.kill, HALFWAY, *APPLY, self.h)
        self.assertIn(BEGIN, (self.repo / "AGENTS.md").read_text())
        self.assertNotIn("CLAUDE.md", self.tree())
        out = self.status()
        self.assertEqual((out["pending"], out["onboarding"]), (out["operations"][0]["operation_id"], "planned"))
        self.assertFalse(out["operations"][0]["finished"])
        self.assertIn("or undo it with --rollback", self.finish("--verify", rc=1))
        plan = self.init(rc=1)
        self.assertEqual((plan["status"], plan["plan_hash"]), ("blocked", None))
        self.assertIn("unfinished", plan["blockers"][0])
        for args in ((*APPLY, "sha256:" + "0" * 64), (*ROLLBACK, "sha256:" + "0" * 64), ("--verify",)):
            self.assertIn("unfinished", self.finish(*args, rc=1))
        self.write({"go.mod": GREENFIELD["cli"]["go.mod"] + "// moved on\n"})
        self.assertIn("--rollback", self.finish(*APPLY, self.h, rc=1))  # its inputs changed
        go_mod = self.tree()["go.mod"]
        self.finish(*ROLLBACK, self.h)
        self.assertEqual(self.tree(), {**self.before, "go.mod": go_mod})

    def test_a_project_blocked_meanwhile_is_not_finished(self):
        def block(_):
            for repo in ("other", "fixture-a"):
                self.w.git("remote", "set-url", "origin", f"https://github.com/synthetic/{repo}.git", cwd=self.repo)
                self.w.run("doctor", "--project", "alpha", cwd=None)  # its own process: nothing is replaced there
        rc, err, _ = self.child(block, HALFWAY, *APPLY, self.h)
        self.assertEqual(rc, 1)
        self.assertIn("is BLOCKED now", err)
        self.assertIn("BLOCKED", self.finish(*APPLY, self.h, rc=1))
        self.finish(*ROLLBACK, self.h)
        self.undone()
        self.assertEqual(self.record()["lifecycle"], "BLOCKED")

    def test_the_policy_may_not_change_before_the_end(self):
        """The configuration is recorded last: a refusal there leaves an operation to finish or undo."""
        with unittest.mock.patch.object(registry, "next_config", side_effect=self.changing(registry.next_config)):
            rc, err, _ = self.child(lambda _: None, 0, *APPLY, self.h)
        self.assertEqual(rc, 1)
        self.assertIn("--rollback", err)
        self.assertIsNone(self.record()["config"]["effective_config_hash"])
        self.finish(*ROLLBACK, self.h)
        self.undone()

    @staticmethod
    def changing(real):
        def next_config(conn, validator, ref, shipped, overrides):
            if conn.in_transaction:
                overrides = {"schema_version": 1, "project_id": ref, "restrict": {"limits": {"max_attempts": 1}}}
            return real(conn, validator, ref, shipped, overrides)
        return next_config


    def test_what_cannot_be_kept_is_checked_again_when_resuming(self):
        self.child(self.kill, HALFWAY - 12, *APPLY, self.h)
        (self.repo / "AGENTS.md").chmod(0o640)
        with unittest.mock.patch.object(onboarding, "_refusal", lambda fd, step: "is protected" if step.path == "AGENTS.md" else None):
            self.assertIn("is protected", self.finish(*APPLY, self.h, rc=1))
        self.finish(*APPLY, self.h)
        self.assertEqual(stat.S_IMODE((self.repo / "AGENTS.md").stat().st_mode), 0o640)

    def test_overrides_changed_before_the_end(self):
        rc, err, _ = self.child(lambda _: self.overrides(self.a), HALFWAY, *APPLY, self.h)
        self.assertEqual(rc, 1)
        self.assertIn("overrides", err)
        self.assertIn("--rollback", err)
        self.assertIsNone(self.record()["config"]["effective_config_hash"])
        self.finish(*ROLLBACK, self.h)
        self.undone()

    def test_a_file_replaced_before_the_manifest_is_written(self):
        artifact, away = self.repo / "AGENTS.md", self.w.tmp / "AGENTS.md"
        for change in (lambda: artifact.symlink_to(away), lambda: artifact.write_bytes(away.read_bytes() + b"edit"), lambda: None):
            self.restore()

            def swapped(fd, todo, keep=False):
                artifact.rename(away)
                change()
            with unittest.mock.patch.object(onboarding, "check", swapped):
                self.assertIn("AGENTS.md", self.finish(*APPLY, self.h, rc=1))
            self.assertIsNone(self.pending()[1][1])

    def test_an_operation_that_cannot_be_recorded(self):
        with unittest.mock.patch.object(registry.Store, "begin_bootstrap", side_effect=sqlite3.OperationalError("database or disk is full")):
            self.assertIn("could not be recorded", self.finish(*APPLY, self.h, rc=2))
        self.undone()


class Raced(Faults):
    """AC3: the operator edits a file at every point of the operation. Whatever happens, no edit is lost."""

    def edit(self, how, name="AGENTS.md"):
        path, other = str(self.repo / name), str(self.w.tmp / "editor.tmp")
        real_open, replace = os.open, os.replace

        def action(_):
            if how == "chmod":
                os.stat(path).st_mode & 0o777 == 0o644 and os.chmod(path, 0o604)
                return
            if how == "delete":
                with contextlib.suppress(FileNotFoundError):
                    os.remove(path)
                return
            with contextlib.suppress(FileNotFoundError), open(path, "rb") as f:
                data = f.read()
                fd = real_open(path if how == "in place" else other, os.O_WRONLY | os.O_TRUNC | (os.O_CREAT if how != "in place" else 0), 0o644)
                with os.fdopen(fd, "wb") as f:
                    f.write(b"OPERATOR\n" + data)
                if how != "in place":
                    replace(other, path)
        return action

    def kept(self, err):
        """The edit is in the file, or in a file the message names."""
        places = [n for n in self.tree() if b"OPERATOR" in self.tree()[n][1]]
        self.assertTrue(places, err)
        for n in places:
            self.assertTrue(n == "AGENTS.md" or n in err, (places, err))
        self.assertEqual([n for n in self.tree() if n.startswith(".greenlight-") and n not in err], [])

    def test_edits_while_applying(self):
        for how in ("in place", "by rename"):
            stopped = 0
            for _, rc, err in self.each_point(self.edit(how), *APPLY, self.h, least=26):
                self.assertIn(rc, (0, 1), err)
                self.kept(err)
                if rc:
                    stopped += 1
                    self.assertTrue("AGENTS.md" in err or "init --plan" in err, err)
                    _, (_, pending) = self.pending()
                    if pending:  # not a dead end
                        self.finish(*ROLLBACK, self.h, "--keep-changed")
                        self.kept("")
            self.assertGreater(stopped, 5)

    def test_edits_while_rolling_back(self):
        self.finish(*APPLY, self.h)
        self.save()
        for how in ("in place", "by rename"):
            for _, rc, err in self.each_point(self.edit(how), *ROLLBACK, self.h, least=20):
                self.assertIn(rc, (0, 1), err)
                self.kept(err)
                _, (_, pending) = self.pending()
                if pending:
                    self.finish(*ROLLBACK, self.h, "--keep-changed")
                    self.kept("")

    def test_a_file_deleted_meanwhile_never_crashes(self):
        for _, rc, err in self.each_point(self.edit("delete"), *APPLY, self.h, least=26):
            self.assertIn(rc, (0, 1), err)
            _, (_, pending) = self.pending()
            if pending:
                self.finish(*ROLLBACK, self.h, "--keep-changed")

    def test_permissions_changed_meanwhile_are_never_lost(self):
        (self.repo / "AGENTS.md").chmod(0o644)
        self.before = self.tree()
        self.save()
        for args in (APPLY, ROLLBACK):
            for _, rc, err in self.each_point(self.edit("chmod"), *args, self.h, least=20):
                self.assertIn(rc, (0, 1), err)
                self.assertEqual(stat.S_IMODE((self.repo / "AGENTS.md").stat().st_mode), 0o604)
                if rc:
                    self.finish(*args, self.h)  # the content was not touched: just again
                    self.assertEqual(stat.S_IMODE((self.repo / "AGENTS.md").stat().st_mode), 0o604)
            self.restore()
            if args is APPLY:
                self.finish(*APPLY, self.h)
                self.save()

    def test_a_created_file_whose_permissions_change_while_rolling_back(self):
        """R2, at every write: it is never removed once it changed, and what was removed before stays removed."""
        self.finish(*APPLY, self.h)
        self.save()
        path = self.repo / "CLAUDE.md"

        def chmod(_):
            path.exists() and path.chmod(0o604)
        stopped = 0
        for _, rc, err in self.each_point(chmod, *ROLLBACK, self.h, least=20):
            if path.exists():
                stopped += 1
                self.assertEqual((rc, stat.S_IMODE(path.stat().st_mode)), (1, 0o604))
                self.assertIn("CLAUDE.md", err)
                self.assertIn("CLAUDE.md", self.finish(*ROLLBACK, self.h, rc=1))
                self.finish(*ROLLBACK, self.h, "--keep-changed")
                self.assertEqual((path.read_bytes(), stat.S_IMODE(path.stat().st_mode)), (b"@AGENTS.md\n", 0o604))
                self.assertEqual(self.tree()["AGENTS.md"], self.before["AGENTS.md"])
            else:
                self.assertEqual(rc, 0, err)
                self.undone()
        self.assertGreater(stopped, 5)

    @unittest.skipUnless(sys.platform == "darwin", "macOS ACLs")
    def test_an_acl_set_in_the_last_instant_is_found(self):
        """Between the last look at a file and its replacement or removal, in each direction."""
        self.finish(*APPLY, self.h)
        applied = self.w.tmp / "applied"
        shutil.copytree(self.repo, applied, symlinks=True)
        self.save()
        real = onboarding._rename
        for name in ("CLAUDE.md", "AGENTS.md"):
            self.restore()
            path, once = self.repo / name, [True]

            def rename(fd, a, b, flag, path=path, name=name, once=once):
                if name in (a, b) and once:
                    once.clear()
                    subprocess.run(["/bin/chmod", "+a", "everyone deny execute", path], check=True)
                real(fd, a, b, flag)
            with unittest.mock.patch.object(onboarding, "_rename", rename):
                self.assertIn(name, self.finish(*ROLLBACK, self.h, rc=1))
            self.assertTrue(self.acl(path))
            self.assertEqual(path.read_bytes(), (applied / name).read_bytes())
            self.finish(*ROLLBACK, self.h, "--keep-changed")
            self.assertTrue(self.acl(path))

    def acl(self, path):
        return subprocess.run(["/bin/ls", "-le", path], capture_output=True, text=True, check=True).stdout.count("deny execute")

    def test_a_created_file_whose_permissions_change_after_a_kill(self):
        for args in (APPLY, ROLLBACK):
            self.restore()
            if args is ROLLBACK:
                self.finish(*APPLY, self.h)
                self.save()
            stopped = 0
            for _ in self.each_point(self.kill, *args, self.h, least=20):
                path = self.repo / "CLAUDE.md"
                _, (_, pending) = self.pending()
                if not (pending and path.exists()):
                    continue
                stopped += 1
                path.chmod(0o604)
                agents = (self.repo / "AGENTS.md").read_bytes()
                self.assertIn("CLAUDE.md", self.finish(*ROLLBACK, self.h, rc=1))
                self.assertEqual((path.exists(), (self.repo / "AGENTS.md").read_bytes()), (True, agents))
                self.finish(*ROLLBACK, self.h, "--keep-changed")
                self.assertEqual((stat.S_IMODE(path.stat().st_mode), self.tree()["AGENTS.md"]), (0o604, self.before["AGENTS.md"]))
                self.assertEqual(self.pending()[1], ([], None))
            self.assertGreater(stopped, 1)

    def test_a_file_deleted_after_a_kill_stays_deleted(self):
        for n, *_ in self.each_point(self.kill, *APPLY, self.h, least=26):
            (self.repo / "AGENTS.md").unlink()
            _, (_, pending) = self.pending()
            if pending:
                self.finish(*ROLLBACK, self.h, "--keep-changed")
                self.assertEqual(set(self.tree()), set(self.before) - {"AGENTS.md"})

    def test_what_was_undone_by_hand_after_a_kill_is_not_done_again(self):
        original, stopped = self.before["AGENTS.md"][1], 0
        for _ in self.each_point(self.kill, *APPLY, self.h, least=26):
            _, (_, pending) = self.pending()
            written = (self.repo / "AGENTS.md").read_bytes() != original
            if not (pending and written):
                continue
            stopped += 1
            created = (self.repo / "CLAUDE.md").exists()
            (self.repo / "CLAUDE.md").unlink() if created else (self.repo / "AGENTS.md").write_bytes(original)
            tree = {n: v for n, v in self.tree().items() if not n.startswith(".greenlight-")}
            self.assertIn("CLAUDE.md" if created else "AGENTS.md", self.finish(*APPLY, self.h, rc=1))
            self.assertEqual(self.tree(), tree)
            self.finish(*ROLLBACK, self.h)
            self.undone()
        self.assertGreater(stopped, 8)

    def test_a_file_made_again_after_its_removal_stays(self):
        self.finish(*APPLY, self.h)
        self.save()
        again = 0
        for _ in self.each_point(self.kill, *ROLLBACK, self.h, least=20):
            _, (_, pending) = self.pending()
            if pending and not (self.repo / "CLAUDE.md").exists() and pending["last"].get("CLAUDE.md") == "done":
                again += 1
                self.files({"CLAUDE.md": b"@AGENTS.md\n"})
                self.assertIn("CLAUDE.md", self.finish(*ROLLBACK, self.h, rc=1))
                self.finish(*ROLLBACK, self.h, "--keep-changed")
                self.assertEqual((self.repo / "CLAUDE.md").read_bytes(), b"@AGENTS.md\n")
        self.assertGreater(again, 8)

    def test_permissions_changed_just_before_a_kill(self):
        """Between the last look and the exchange, which is where only the record can tell."""
        (self.repo / "AGENTS.md").chmod(0o644)
        self.before = self.tree()
        self.save()
        real = onboarding._rename

        def rename(*a):
            os.chmod(self.repo / "AGENTS.md", 0o600)
            real(*a)
            os.kill(os.getpid(), signal.SIGKILL)
        with unittest.mock.patch.object(onboarding, "_rename", rename):
            self.child(self.kill, 0, *APPLY, self.h)
        self.finish(*APPLY, self.h)
        self.assertEqual(stat.S_IMODE((self.repo / "AGENTS.md").stat().st_mode), 0o600)
        self.assertEqual((self.repo / "AGENTS.md").read_text().count(BEGIN), 1)

    def test_the_operator_writes_the_same_content_meanwhile(self):
        """Then the file is the operator's: a rollback does not remove it."""
        theirs = 0
        for _, rc, err in self.each_point(lambda _: self.create(_, b"@AGENTS.md\n"), *APPLY, self.h, least=26):
            if rc:
                self.assertIn("init --plan", err)
                continue
            theirs += 1
            self.finish(*ROLLBACK, self.h)
            self.assertEqual(self.tree().get("CLAUDE.md", (0, b"gone"))[1], b"gone" if self.point > 23 else b"@AGENTS.md\n")
        self.assertGreater(theirs, 15)

    def create(self, _, data=b"OPERATOR\n"):
        if not (self.repo / "CLAUDE.md").exists():
            (self.w.tmp / "editor.tmp").write_bytes(data)
            os.replace(self.w.tmp / "editor.tmp", self.repo / "CLAUDE.md")

    def test_a_file_created_meanwhile_is_not_replaced(self):
        stopped = 0
        for _, rc, err in self.each_point(self.create, *APPLY, self.h, least=26):
            data = (self.repo / "CLAUDE.md").read_bytes()
            if rc:
                stopped += 1
                self.assertEqual(data, b"OPERATOR\n")
                self.assertTrue("CLAUDE.md" in err or "init --plan" in err, err)
            else:
                self.assertEqual(data, b"@AGENTS.md\n")
        self.assertGreater(stopped, 15)

    def test_an_edit_in_the_displaced_file_after_a_kill(self):
        """Killed right after the swap: what was displaced is judged by the next run, not deleted."""
        swapped = 0
        for _ in self.each_point(self.kill, *APPLY, self.h, least=26):
            left = [n for n in self.tree() if n.startswith(".greenlight-")]
            if left and self.tree()[left[0]][1] == self.before["AGENTS.md"][1]:
                swapped += 1
                (self.repo / left[0]).write_bytes(b"OPERATOR\n" + self.before["AGENTS.md"][1])
                err = self.finish(*APPLY, self.h, rc=1)
                self.kept(err)
                self.assertEqual((self.repo / "AGENTS.md").read_bytes(), b"OPERATOR\n" + self.before["AGENTS.md"][1])
        self.assertGreater(swapped, 0)


if __name__ == "__main__":
    unittest.main()
