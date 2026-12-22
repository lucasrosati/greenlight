"""init --apply, --rollback, --verify and bootstrap status (P4): brownfield fixtures, recovery and races.

Commands run in a fork of the test process, through the same `main()` and with real git; only the tests that need
it (umask, races between processes, another policy) go through bin/greenlight, which the other modules cover. The
fault tests also replace the system calls that write and interrupt one of them. Every repository is synthetic.
"""
import contextlib
import copy
import errno
import fcntl
import json
import os
import pathlib
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import traceback
import unittest
import unittest.mock
import urllib.request  # noqa: F401 — pathlib imports it for as_uri(); once here, not in every fork

from greenlight_core import bootstrap, cli, identity, onboarding, registry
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
        self.assertEqual(self.go("--verify")["onboarding"], "verified")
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
        for protect, release in ((["/usr/bin/chflags", "uchg"], ["/usr/bin/chflags", "nouchg"]),
                                 (["/usr/bin/chflags", "hidden"], ["/usr/bin/chflags", "nohidden"]),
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
        self.assertNotIn("Private", json.dumps(out))
        self.assertNotIn("an older block", json.dumps(out))
        self.assertEqual((out["configured"], out["onboarding"], out["approved"], out["pending"]), (True, "none", False, None))
        text = self.w.run("bootstrap", "status", "--project", "alpha", check=True).stdout
        for part in (h, "rollback", "approved: no", "AGENTS.md"):
            self.assertIn(part, text)

    def test_the_history_is_append_only(self):
        self.do()
        for s in ("UPDATE bootstrap_operations SET plan_hash = 'x'", "DELETE FROM bootstrap_operations", "DELETE FROM bootstrap_events",
                  "UPDATE bootstrap_events SET status = 'x'", "INSERT OR REPLACE INTO bootstrap_events SELECT * FROM bootstrap_events",
                  "INSERT OR REPLACE INTO bootstrap_operations SELECT * FROM bootstrap_operations"):
            with self.subTest(s), self.assertRaises(sqlite3.IntegrityError):
                self.sql(s)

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

    def test_an_unsafe_lock_file_is_refused(self):
        (self.w.ghome / f"project-{self.a}.lock").symlink_to(self.repo / "README.md")
        self.go("--apply", "--plan-hash", self.hash(), rc=2)


# ------------------------------------------------------------------------------------------ faults
class Faults(Base):
    """Runs `main()` in a fork where something happens just before the n-th write: a kill, an error, or an edit.

    For a kill and an edit, right after one write is the same moment as right before the next. An error is also
    raised after each one: a call that had its effect and still failed.
    """

    def setUp(self):
        super().setUp()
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
            _, (_, pending) = self.pending()
            if pending and "registry database" not in err:
                self.assertIn("--rollback", err)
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
                self.assertIn("rollback", self.finish(*APPLY, self.h, rc=1))
            self.finish(*ROLLBACK, self.h)
            self.undone()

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


class Raced(Faults):
    """AC3: the operator edits a file at every point of the operation. Whatever happens, no edit is lost."""

    def edit(self, how, name="AGENTS.md"):
        path, other = str(self.repo / name), str(self.w.tmp / "editor.tmp")
        real_open, replace = os.open, os.replace

        def action(_):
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

    def create(self, _):
        if not (self.repo / "CLAUDE.md").exists():
            (self.w.tmp / "editor.tmp").write_bytes(b"OPERATOR\n")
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
