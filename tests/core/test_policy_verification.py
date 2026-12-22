"""A policy that could not be read is neither drift nor a pass; one that was read and differs still blocks (P3.2)."""
import contextlib
import json
import os
import pathlib
import shutil
import socket
import unittest
import unittest.mock

from greenlight_core import cli, policy, schema, statefiles
from support import ROOT, World

V = schema.Validator.from_dir(ROOT / "schemas" / "v1")
GLOBAL, CLI = "global.json", "profiles/cli.v1.json"


class Case(unittest.TestCase):
    def setUp(self):
        self.w = World()
        self.addCleanup(self.w.close)
        self.w.configure()
        self.policy = self.w.own_checkout() / "policy"
        self.addCleanup(self.reopen)
        self.repo = self.w.repo("a")
        (self.repo / "go.mod").write_text("module x\n\nrequire github.com/spf13/cobra v1.8.1\n")
        self.w.run("register", "--repo", str(self.repo), "--name", "alpha", check=True)
        self.apply(check=True)
        self.w.run("doctor", "--project", "alpha", check=True)

    def reopen(self):
        for p in (self.policy, self.policy / "profiles"):
            if p.is_dir() and not p.is_symlink():
                p.chmod(0o755)

    def apply(self, *more, **kw):
        return self.w.run("config", "apply", "--project", "alpha", "--profile", "cli@1", *more, **kw)

    def record(self):
        return json.loads(self.w.run("projects", "show", "alpha", check=True).stdout)

    def edit(self, rel, **change):
        doc = json.loads((self.policy / rel).read_text())
        (self.policy / rel).write_text(json.dumps({**doc, **change}))

    def not_root(self):
        if os.geteuid() == 0:
            self.skipTest("root reads everything")

    def environment_error(self, *args, words=()):
        p = self.w.run(*args)
        self.assertEqual((p.returncode, p.stdout), (2, ""), f"{args} {p.stderr}")
        self.assertNotIn("refused", p.stderr)
        self.assertNotIn("state directory", p.stderr)
        self.assertNotIn("Traceback", p.stderr)
        for word in words:
            self.assertIn(word, p.stderr)
        return p.stderr

    def blocked(self, *words):
        p = self.w.run("doctor", "--project", "alpha", "--json")
        out, rec = json.loads(p.stdout), self.record()
        self.assertEqual((p.returncode, out["status"], rec["lifecycle"], rec["blocked_reasons"]), (1, "failing", "BLOCKED", out["reasons"]), out)
        for word in words:
            self.assertIn(word, " | ".join(out["reasons"]))
        return out


class Failure(Case):
    """AC1: it exists, and it could not be read."""

    DOCTOR, APPLY, PLAN = ("doctor", "--project", "alpha"), ("config", "apply", "--project", "alpha", "--profile", "cli@1"), ("config", "apply", "--project", "alpha", "--profile", "cli@1", "--plan")
    INIT, DISCOVER = ("init", "--project", "alpha", "--plan"), ("bootstrap", "discover", "--project", "alpha")

    def unverified(self, name, *commands):
        before = self.w.snapshot()
        self.environment_error(*self.DOCTOR, words=("could not be verified", "nothing was recorded", name))
        self.environment_error(*self.DOCTOR, "--json", words=(name,))
        for command in commands:
            self.assertRegex(self.environment_error(*command), "cannot be (read|listed)")
        self.assertEqual(self.w.snapshot(), before)

    def test_a_closed_document_or_directory(self):
        self.not_root()
        every = (self.APPLY, self.PLAN, self.INIT)
        for rel, mode, name, commands in ((GLOBAL, 0, "global.json", every), (CLI, 0, "cli.v1.json", every), ("profiles", 0, "cli.v1.json", (*every, self.DISCOVER)),
                                          ("profiles", 0o600, "cli.v1.json", every), (".", 0, "global.json", (*every, self.DISCOVER)), (".", 0o600, "global.json", every)):
            with self.subTest(rel=rel, mode=oct(mode)):
                path = self.policy / rel
                old = path.stat().st_mode
                path.chmod(mode)
                try:
                    self.unverified(name, *commands)
                finally:
                    path.chmod(old)
                self.w.run(*self.DOCTOR, check=True)
        self.assertEqual(self.record()["lifecycle"], "REGISTERED")

    def test_a_link_that_leads_nowhere_now(self):
        """The name is there. What it stands for may be on a disk that is not mounted."""
        for rel in (GLOBAL, CLI, "profiles"):
            for target in ("/gone/away", pathlib.Path(rel).name):  # dangling, and a loop
                with self.subTest(rel=rel, target=target):
                    path, kept = self.policy / rel, self.w.tmp / "kept"
                    path.rename(kept)
                    path.symlink_to(target)
                    self.unverified(path.name if rel != "profiles" else "cli.v1.json", self.APPLY, self.PLAN, self.INIT, *([self.DISCOVER] if rel == "profiles" else []))
                    path.unlink()
                    kept.rename(path)
                    self.w.run(*self.DOCTOR, check=True)

    def test_a_profile_nobody_chose_is_not_reported_as_refused(self):
        self.not_root()
        path = self.policy / "profiles/mobile.v1.json"
        path.chmod(0)
        self.environment_error(*self.INIT, words=("mobile.v1.json",))
        self.w.run(*self.DOCTOR, check=True)  # it has nothing to do with this project
        path.chmod(0o644)

    def test_a_blocked_project_stays_as_it_was(self):
        self.not_root()
        self.edit(GLOBAL, version=2)
        reasons = self.blocked()["reasons"]
        (self.policy / GLOBAL).chmod(0)
        self.unverified("global.json")
        self.assertEqual((self.record()["lifecycle"], self.record()["blocked_reasons"]), ("BLOCKED", reasons))


class Proof(Case):
    """AC2: it was read, or it is known not to be there."""

    def test_what_was_read_and_differs(self):
        def a_socket(path):
            here = os.getcwd()
            os.chdir(path.parent)  # the whole path is too long for a socket's name
            try:
                with socket.socket(socket.AF_UNIX) as s:
                    s.bind(path.name)
            finally:
                os.chdir(here)

        def replace(rel, make):
            path = self.policy / rel
            path.unlink()
            make(path)
        for i, (damage, words) in enumerate((
                (lambda: self.edit(GLOBAL, version=2), "global in force is not the one applied"),
                (lambda: self.edit(CLI, restrict={}), "profile in force is not the one applied"),
                (lambda: self.edit(CLI, name="mobile"), "declares mobile"),
                (lambda: (self.policy / GLOBAL).write_text("{"), "global: not valid JSON"),
                (lambda: (self.policy / GLOBAL).write_text(""), "global: not valid JSON"),
                (lambda: (self.policy / CLI).write_bytes(b"\xff"), "profile: not valid JSON"),
                (lambda: self.edit(GLOBAL, more=1), "global: "),
                (lambda: (self.policy / GLOBAL).unlink(), "global.json does not exist"),
                (lambda: (self.policy / CLI).unlink(), "cli.v1.json does not exist"),
                (lambda: shutil.rmtree(self.policy / "profiles"), "cli.v1.json does not exist"),
                (lambda: shutil.rmtree(self.policy), "global.json does not exist"),
                (lambda: (shutil.rmtree(self.policy / "profiles"), (self.policy / "profiles").write_text("")), "cli.v1.json does not exist"),
                (lambda: replace(GLOBAL, pathlib.Path.mkdir), "global.json is not a regular file"),
                (lambda: replace(CLI, os.mkfifo), "cli.v1.json is not a regular file"),
                (lambda: replace(GLOBAL, a_socket), "global.json is not a regular file"))):
            with self.subTest(i, words=words):
                if i:
                    self.setUp()
                damage()
                self.assertIsNone(self.blocked(f"policy: {words}" if ":" in words or "in force" in words else words)["unverified"])

    def test_the_same_content_in_another_form_is_no_difference(self):
        doc = json.loads((self.policy / GLOBAL).read_text())
        doc["capabilities"].reverse()
        elsewhere = self.w.tmp / "elsewhere.json"
        elsewhere.write_text(json.dumps(doc))
        (self.policy / GLOBAL).unlink()
        (self.policy / GLOBAL).symlink_to(elsewhere)  # a link that can be read is read
        self.w.run("doctor", "--project", "alpha", check=True)


class Together(Case):
    """AC3: each document on its own, and none hides another."""

    def test_a_proof_in_one_document_and_a_failure_in_the_other(self):
        self.not_root()
        for i, (changed, closed, kind) in enumerate(((GLOBAL, CLI, "global"), (CLI, GLOBAL, "profile"))):
            with self.subTest(changed=changed):
                if i:
                    self.setUp()
                self.edit(changed, **({"version": 2} if changed == GLOBAL else {"restrict": {}}))
                (self.policy / closed).chmod(0)
                out = self.blocked(f"policy: {kind} in force is not the one applied")
                self.assertEqual(len(out["reasons"]), 1)
                self.assertIn(pathlib.Path(closed).name, out["unverified"])

    def test_two_differences_are_two_reasons(self):
        self.edit(GLOBAL, version=2)
        (self.policy / CLI).write_text("{")
        self.assertEqual(len(self.blocked("global in force", "profile: not valid JSON")["reasons"]), 2)

    def test_with_the_identity(self):
        self.not_root()
        gh = self.w.tmp / "no-gh"
        gh.write_text("#!/bin/sh\nexit 1\n")
        gh.chmod(0o755)
        for rel in (GLOBAL, CLI):
            (self.policy / rel).chmod(0)
        before = self.w.snapshot()
        p = self.w.run("doctor", "--project", "alpha", GH_BIN=str(gh))
        self.assertEqual((p.returncode, p.stdout), (2, ""))
        for word in ("node_id", "global.json", "cli.v1.json"):  # everything that could not be checked
            self.assertIn(word, p.stderr)
        self.assertEqual(self.w.snapshot(), before)
        self.w.git("remote", "remove", "origin", cwd=self.repo)
        out = self.blocked("provisional changed")
        self.assertNotIn("policy", " ".join(out["reasons"]))
        self.assertIn("global.json", out["unverified"])


class Disk(Case):
    """The failures a test cannot cause with permissions: the same functions, with a disk that fails."""

    def failing(self, victim, where, error):
        real = {"open": os.open, "read": os.read, "listdir": os.listdir}
        victims = set()

        def opened(path, *a, **kw):
            if where == "open" and str(path) == str(victim):
                raise error
            fd = real["open"](path, *a, **kw)
            victims.add(fd) if str(path) == str(victim) else victims.discard(fd)
            return fd

        def read(fd, n):
            if where == "read" and fd in victims:
                raise error
            return real["read"](fd, n)
        stack = contextlib.ExitStack()
        stack.enter_context(unittest.mock.patch.object(os, "open", opened))
        stack.enter_context(unittest.mock.patch.object(os, "read", read))
        return stack

    def inputs(self):
        return {**policy.read(V, self.policy, "cli", 1), "overrides": None}

    def test_every_failure_of_the_disk_is_unverified(self):
        inputs = self.inputs()
        for rel in (GLOBAL, CLI):
            # ENOENT too: from the open, while the listing still has the name; and from a read, after it was opened
            for where, error in (("open", OSError(5, "Input/output error")), ("read", OSError(5, "Input/output error")), ("open", FileNotFoundError(2, "No such file or directory")),
                                 ("read", FileNotFoundError(2, "No such file or directory")), ("open", OSError(24, "Too many open files"))):
                with self.subTest(rel=rel, where=where, error=str(error)):
                    with self.failing(self.policy / rel, where, error):
                        reasons, why = policy.drift(V, self.policy, inputs)
                        with self.assertRaises(policy.Unavailable):
                            policy.read(V, self.policy, "cli", 1)
                    self.assertEqual(reasons, [])
                    self.assertIn(pathlib.Path(rel).name, why)
        self.assertEqual(policy.drift(V, self.policy, inputs), ([], None))

    def test_what_was_opened_is_what_counts(self):
        """Replaced between the look and the opening, even by something that says the same."""
        inputs, real = self.inputs(), os.open
        text = (self.policy / GLOBAL).read_bytes()

        def a_directory():
            return real(self.policy, os.O_RDONLY)

        def a_pipe():
            r, w = os.pipe()
            os.write(w, text)
            os.close(w)
            return r
        for other in (a_directory, a_pipe):
            with unittest.mock.patch.object(os, "open", lambda p, *a, other=other, **kw: other() if str(p) == str(self.policy / GLOBAL) else real(p, *a, **kw)):
                self.assertEqual(policy.drift(V, self.policy, inputs), (["policy: global: global.json is not a regular file"], None))

    def test_a_pipe_put_there_after_the_look_does_not_hang(self):
        path, real = self.policy / GLOBAL, os.stat
        inputs, before = self.inputs(), os.stat(path)
        path.unlink()
        os.mkfifo(path)
        with unittest.mock.patch.object(os, "stat", lambda p, *a, **kw: before if str(p) == str(path) else real(p, *a, **kw)):
            self.assertEqual(policy.drift(V, self.policy, inputs), (["policy: global: global.json is not a regular file"], None))

    def test_an_error_on_closing_hides_nothing(self):
        inputs = self.inputs()
        self.edit(CLI, restrict={})
        real = os.close

        def close(fd):
            real(fd)
            raise OSError(5, "Input/output error")
        with unittest.mock.patch.object(os, "close", close):
            reasons, why = policy.drift(V, self.policy, inputs)
        self.assertEqual((len(reasons), why), (1, None))
        self.assertIn("profile in force", reasons[0])

    def test_a_missing_file_is_a_proof_only_if_its_directory_was_listed(self):
        inputs = self.inputs()
        (self.policy / CLI).unlink()
        self.assertEqual(policy.drift(V, self.policy, inputs), (["policy: profile: cli.v1.json does not exist"], None))
        with unittest.mock.patch.object(os, "listdir", side_effect=OSError(5, "Input/output error")):
            reasons, why = policy.drift(V, self.policy, inputs)
        self.assertEqual(reasons, [])
        self.assertIn("cli.v1.json", why)

    def test_the_list_of_profiles(self):
        with unittest.mock.patch.object(os, "listdir", side_effect=OSError(5, "Input/output error")), self.assertRaisesRegex(policy.Unavailable, "profiles"):
            policy.latest(self.policy)
        self.assertEqual(policy.latest(self.policy)["cli"], 1)

    def test_no_descriptor_is_left_open(self):
        before = len(os.listdir("/dev/fd"))
        policy.read(V, self.policy, "cli", 1)
        (self.policy / GLOBAL).unlink()
        os.mkfifo(self.policy / GLOBAL)
        with self.assertRaises(policy.PolicyError):
            policy.read(V, self.policy, "cli", 1)
        self.assertEqual(len(os.listdir("/dev/fd")), before)


class Overrides(Case):
    """AC4: a file that exists is never "no overrides"."""

    def setUp(self):
        super().setUp()
        self.pid = self.record()["project_id"]
        self.file = self.w.ghome / f"overrides-{self.pid}.json"
        self.file.write_text(json.dumps({"schema_version": 1, "project_id": self.pid, "restrict": {"limits": {"max_attempts": 1}}}))

    def test_a_closed_file(self):
        self.not_root()
        self.file.chmod(0)
        before = self.w.snapshot()
        for command in (Failure.APPLY, Failure.PLAN, Failure.INIT):
            self.assertIn(self.file.name, self.w.run(*command).stderr)
            self.assertEqual(self.w.run(*command).returncode, 2, command)
        self.assertEqual(self.w.snapshot(), before)
        self.file.chmod(0o600)
        self.apply(check=True)
        self.assertEqual(self.record()["limits"]["max_attempts"], 1)

    def vanish(self):
        raise FileNotFoundError(2, "No such file or directory")

    def test_a_disk_that_fails(self):
        self.assertEqual(cli._read_overrides(self.w.ghome, V, self.pid)["restrict"], {"limits": {"max_attempts": 1}})
        for error in (OSError(5, "Input/output error"), FileNotFoundError(2, "No such file or directory")):
            class Failing:
                def __init__(self, fd, mode):
                    self.fd = fd

                def __enter__(self):
                    return self

                def __exit__(self, *_):
                    os.close(self.fd)

                def read(self, error=error):
                    raise error
            with unittest.mock.patch.object(os, "fdopen", Failing), self.assertRaisesRegex(statefiles.StateError, "could not be read"):
                cli._read_overrides(self.w.ghome, V, self.pid)
            with unittest.mock.patch.object(os, "lstat", side_effect=OSError(5, "Input/output error")), self.assertRaisesRegex(statefiles.StateError, "Input/output error"):
                cli._read_overrides(self.w.ghome, V, self.pid)
        real = os.open
        with unittest.mock.patch.object(os, "open", lambda p, *a, **kw: self.vanish() if str(p) == str(self.file) else real(p, *a, **kw)):
            with self.assertRaisesRegex(statefiles.StateError, "disappeared"):  # it was there a moment ago
                cli._read_overrides(self.w.ghome, V, self.pid)
        with unittest.mock.patch.object(os, "lstat", side_effect=FileNotFoundError(2, "No such file or directory")):
            with self.assertRaisesRegex(statefiles.StateError, "cannot be told"):  # its directory still lists it
                cli._read_overrides(self.w.ghome, V, self.pid)
        self.file.unlink()
        for error in (OSError(5, "Input/output error"), NotADirectoryError(20, "Not a directory"), FileNotFoundError(2, "No such file or directory")):
            with unittest.mock.patch.object(os, "listdir", side_effect=error), self.assertRaisesRegex(statefiles.StateError, "cannot be told"):
                cli._read_overrides(self.w.ghome, V, self.pid)
        self.assertIsNone(cli._read_overrides(self.w.ghome, V, self.pid))


if __name__ == "__main__":
    unittest.main()
