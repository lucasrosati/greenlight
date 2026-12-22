"""doctor tells a proven difference from an identity it could not check (P3.1)."""
import contextlib
import json
import os
import shlex
import shutil
import unittest
import unittest.mock

from greenlight_core import executables, gitio, identity, paths
from support import World

OTHER = "https://github.com/synthetic/other.git"


class Case(unittest.TestCase):
    def setUp(self):
        self.w = World()
        self.addCleanup(self.w.close)
        self.w.configure()
        self.repo = self.w.repo("a")
        self.w.run("register", "--repo", str(self.repo), "--name", "alpha", check=True)
        self.w.run("doctor", "--project", "alpha", check=True)
        self.git = executables.find("git", {})

    def record(self):
        return json.loads(self.w.run("projects", "show", "alpha", check=True).stdout)

    def script(self, name, body):
        path = self.w.tmp / name
        path.write_text(f"#!/bin/sh\n{body}\n")
        path.chmod(0o755)
        return str(path)

    def in_process(self, **patches):
        """(reasons, unverified) of recheck, with something replaced."""
        rec, roots = self.record(), paths.authorized_roots([str(self.w.root)], home=self.w.home, greenlight_home=self.w.ghome)
        with contextlib_patches(patches):
            return identity.recheck(rec, roots, self.w.ghome, self.w.env())

    def unverified(self, why="", **env):
        """Not drift and not a pass: exit 2, a reason, and not one byte recorded. Then everything works again."""
        before = self.w.snapshot()
        for more in ([], ["--json"]):
            p = self.w.run("doctor", "--project", "alpha", *more, **env)
            self.assertEqual((p.returncode, p.stdout), (2, ""), p.stderr)
            self.assertIn("could not be verified", p.stderr)
            self.assertIn("nothing was recorded", p.stderr)
            self.assertIn(why, p.stderr)
        self.assertEqual(self.w.snapshot(), before)

    def blocked(self, *words, **env):
        p = self.w.run("doctor", "--project", "alpha", "--json", **env)
        out = json.loads(p.stdout)
        rec = self.record()
        self.assertEqual((p.returncode, out["status"], rec["lifecycle"]), (1, "failing", "BLOCKED"), out)
        self.assertEqual(rec["blocked_reasons"], out["reasons"])
        for w in words:
            self.assertIn(w, " ".join(out["reasons"]))
        return out

    def recovers(self):
        self.w.run("doctor", "--project", "alpha", check=True)
        self.assertEqual(self.record()["lifecycle"], "REGISTERED")


def contextlib_patches(patches):

    stack = contextlib.ExitStack()
    for target, value in patches.items():
        module, name = target.split("__")
        stack.enter_context(unittest.mock.patch.object({"gitio": gitio, "identity": identity, "executables": executables, "paths": paths, "os": os}[module], name, value))
    return stack


class Output(Case):
    def test_text_and_exit_code_of_each_result(self):
        def text(**env):
            p = self.w.run("doctor", "--project", "alpha", **env)
            return p.returncode, p.stdout
        rc, out = text()
        self.assertEqual((rc, out.count("\n")), (0, 1))
        self.assertIn("doctor 'alpha': ok — REGISTERED (not READY", out)
        self.assertNotIn("not verified", out)
        self.w.git("remote", "set-url", "origin", OTHER, cwd=self.repo)
        rc, out = text(GH_BIN=self.script("gh", "exit 1"))
        self.assertEqual(rc, 1)
        self.assertIn("doctor 'alpha': failing", out)
        self.assertIn("\n  - identity: canonical_remote changed", out)
        self.assertIn("\n  not verified: could not resolve the GitHub node_id", out)
        self.w.git("remote", "set-url", "origin", "https://github.com/synthetic/fixture-a.git", cwd=self.repo)
        rc, out = text()  # everything matches again, and the block stays
        self.assertEqual(rc, 1)
        self.assertIn("doctor 'alpha': ok — checks pass, but the project stays BLOCKED", out)

    def test_no_descriptor_is_left_open(self):
        before = len(os.listdir("/dev/fd"))
        self.assertEqual(self.in_process(), ([], None))
        self.assertEqual(len(os.listdir("/dev/fd")), before)


class Unverified(Case):
    """Nothing was proven, so nothing is recorded."""

    def test_gh_that_fails(self):
        for body in ("echo 'HTTP 404' >&2; exit 1", "exit 4", "kill -9 $$", "exit 0", "echo '{\"message\": \"rate limit\"}'", "echo R_ok; exit 1"):
            with self.subTest(body):
                self.unverified("node_id of github.com/synthetic/fixture-a", GH_BIN=self.script("gh", body))
        self.recovers()

    def test_git_that_fails_or_is_killed(self):
        real = shlex.quote(self.git)
        for body in ("exit 128", "kill -9 $$", f'case "$*" in *rev-parse*) exit 128;; esac; exec {real} "$@"', f'case "$*" in *remote*origin*) exit 128;; esac; exec {real} "$@"',
                     f'case "$*" in *show-toplevel*) exit 0;; esac; exec {real} "$@"', f'case "$*" in *" config "*) kill -9 $$;; esac; exec {real} "$@"'):
            with self.subTest(body):
                self.unverified(GREENLIGHT_GIT=self.script("git", body))
        self.recovers()

    def test_git_that_fails_once_is_no_proof_of_a_malformed_config(self):
        real = executables.run
        for fails in ({1}, {1, 3}, {1, 2, 3}):  # the question, the same text again, another text
            calls = []

            def run(name, args, env, **kw):
                calls.append(args)
                return executables.subprocess.CompletedProcess(args, 128, "", "") if len(calls) in fails else real(name, args, env, **kw)
            reasons, why = self.in_process(executables__run=run)
            self.assertEqual(reasons, [], fails)
            self.assertIn(".git/config", why)

    def test_a_killed_git_is_not_one_of_the_two_refusals(self):
        real = executables.run
        (self.repo / ".git/config").write_text("[broken")
        for killed in (1, 2, 3, None):
            calls = []

            def run(name, args, env, **kw):
                calls.append(args)
                return executables.subprocess.CompletedProcess(args, -9, "", "") if len(calls) == killed else real(name, args, env, **kw)
            reasons, why = self.in_process(executables__run=run)
            self.assertEqual((bool(reasons), bool(why)), (killed is None, killed is not None), killed)

    def test_timeouts(self):
        real = executables.run

        def slow(program, only=""):
            def run(name, args, env, **kw):
                if name == program and only in " ".join(args):
                    raise executables.subprocess.TimeoutExpired(name, 1)
                return real(name, args, env, **kw)
            return run
        for program, only in (("gh", ""), ("git", ""), ("git", "config"), ("git", "rev-parse"), ("git", "show-toplevel"), ("git", "remote.origin.url")):
            with self.subTest(program=program, only=only):
                reasons, why = self.in_process(executables__run=slow(program, only))
                self.assertEqual(reasons, [])
                self.assertTrue(why)

    def test_a_checkout_that_cannot_be_read(self):
        if os.geteuid() == 0:
            self.skipTest("root reads everything")
        for path, mode in ((self.w.root, 0o600), (self.repo, 0o600), (self.repo / ".git", 0), (self.repo / ".git", 0o400), (self.repo / ".git", 0o300), (self.repo / ".git/config", 0), (self.repo / ".git/HEAD", 0)):
            with self.subTest(path=str(path), mode=oct(mode)):
                old = path.stat().st_mode
                path.chmod(mode)
                try:
                    self.unverified()
                finally:
                    path.chmod(old)
        self.recovers()

    def test_a_failing_disk_is_not_a_missing_checkout(self):
        real_stat, real_lstat = os.stat, os.lstat

        def failing(real, victim):
            def call(path, *a, **kw):
                if str(path) == str(victim):
                    raise OSError(5, "Input/output error")
                return real(path, *a, **kw)
            return call
        for patch in ({"os__stat": failing(real_stat, self.repo)}, {"os__lstat": failing(real_lstat, self.repo / ".git")}):
            reasons, why = self.in_process(**patch)
            self.assertEqual(reasons, [])
            self.assertIn("Input/output error", why)

    def test_a_config_that_cannot_be_read_is_not_a_removed_remote(self):
        """git answers `not found` (1) for a file it cannot open, and 128 for one it cannot read."""
        config = str(self.repo / ".git/config")
        real_open, real_read = os.open, os.read
        for fails_at in (1, 2):  # it is read for the settings that are refused, and for the remote
            calls = []

            def failing(path, *a, **kw):
                if str(path) == config:
                    calls.append(path)
                    if len(calls) == fails_at:
                        raise OSError(5, "Input/output error")
                return real_open(path, *a, **kw)
            reasons, why = self.in_process(os__open=failing)
            self.assertEqual(reasons, [], fails_at)
            self.assertIn("Input/output error", why)
        victims = set()

        def opened(path, *a, **kw):
            fd = real_open(path, *a, **kw)
            victims.add(fd) if str(path) == config else victims.discard(fd)
            return fd

        def read(fd, n):
            if fd in victims:
                raise OSError(5, "Input/output error")
            return real_read(fd, n)
        reasons, why = self.in_process(os__open=opened, os__read=read)
        self.assertEqual(reasons, [])
        self.assertIn("Input/output error", why)
        def vanished(fd, n):
            if fd in victims:
                raise FileNotFoundError(2, "No such file or directory")  # after it was opened: not an absence
            return real_read(fd, n)
        reasons, why = self.in_process(os__open=opened, os__read=vanished)
        self.assertEqual(reasons, [])
        self.assertIn("config cannot be read", why)
        (self.repo / ".git/config").unlink()
        os.mkfifo(config)
        self.unverified("config is not a regular file")

    def test_a_blocked_project_stays_as_it_was(self):
        self.w.git("remote", "set-url", "origin", OTHER, cwd=self.repo)
        self.blocked("canonical_remote")
        self.w.git("remote", "set-url", "origin", "https://github.com/synthetic/fixture-a.git", cwd=self.repo)
        self.unverified(GH_BIN=self.script("gh", "exit 1"))
        self.assertEqual(self.record()["lifecycle"], "BLOCKED")

    def test_discover_and_plan_say_the_same_and_exit_the_same(self):
        gh = self.script("gh", "exit 1")
        for args in (["bootstrap", "discover", "--project", "alpha"], ["init", "--project", "alpha", "--plan"]):
            p = self.w.run(*args, GH_BIN=gh)
            self.assertEqual((p.returncode, p.stdout), (2, ""))
            self.assertIn("could not be verified", p.stderr)
            self.assertNotIn("does not match its record", p.stderr)


class Proven(Case):
    """What was read and differs still blocks, whatever else fails."""

    def test_a_changed_remote_needs_no_gh(self):
        for i, body in enumerate(("exit 1", "echo R_other")):
            self.setUp() if i else None
            self.w.git("remote", "set-url", "origin", OTHER, cwd=self.repo)
            out = self.blocked("canonical_remote changed (github.com/synthetic/fixture-a -> github.com/synthetic/other)", GH_BIN=self.script("gh", body))
            self.assertEqual(bool(out["unverified"]), body == "exit 1")
            self.assertEqual("node_id" in " ".join(out["reasons"]), body != "exit 1")

    def test_a_removed_remote(self):
        self.w.git("remote", "remove", "origin", cwd=self.repo)
        self.assertIsNone(self.blocked("provisional changed", GH_BIN=self.script("gh", "exit 1"))["unverified"])

    def test_a_remote_added_to_a_project_without_one(self):
        repo = self.w.repo("local", remote=None)
        self.w.run("register", "--repo", str(repo), "--name", "local", check=True)
        self.w.run("doctor", "--project", "local", check=True, GH_BIN=self.script("gh", "exit 1"))
        self.w.git("remote", "add", "origin", OTHER, cwd=repo)
        p = self.w.run("doctor", "--project", "local", "--json", GH_BIN=self.script("gh", "exit 1"))
        self.assertEqual((p.returncode, json.loads(p.stdout)["lifecycle"]), (1, "BLOCKED"))

    def test_another_repository_behind_the_same_name(self):
        self.w.node_ids["synthetic/fixture-a"] = "R_recreated"
        self.blocked("node_id changed (R_synthA -> R_recreated)")

    def test_an_unsupported_or_ambiguous_remote(self):
        for i, change in enumerate((("set-url", "origin", "https://example.invalid/a/b.git"), ("set-url", "--add", "origin", OTHER))):
            self.setUp() if i else None
            self.w.git("remote", *change, cwd=self.repo)
            self.blocked("identity: ", GH_BIN=self.script("gh", "exit 1"))

    def test_what_is_no_longer_that_checkout(self):
        def file_instead(d):
            shutil.rmtree(d)
            d.write_text("")
        for i, change in enumerate((
                lambda: self.repo.rename(self.w.root / "moved"), lambda: file_instead(self.repo), lambda: shutil.rmtree(self.repo / ".git"), lambda: file_instead(self.repo / ".git"),
                lambda: (self.repo / ".git/HEAD").unlink(), lambda: shutil.rmtree(self.repo / ".git/objects"), lambda: shutil.rmtree(self.repo / ".git/refs"),
                lambda: (self.repo / ".git/config").write_text("[broken"), lambda: self.w.git("config", "core.bare", "true", cwd=self.repo),
                lambda: self.w.git("config", "include.path", "x", cwd=self.repo))):
            with self.subTest(i):
                self.setUp() if i else None
                change()
                self.assertIsNone(self.blocked("checkout: ", GH_BIN=self.script("gh", "exit 1"))["unverified"])

    def test_a_proof_is_not_lost_when_git_fails_afterwards(self):
        real = shlex.quote(self.git)
        for i, body in enumerate(("kill -9 $$", f'case "$*" in *rev-parse*) exit 128;; esac; exec {real} "$@"')):
            for change, words in ((lambda: (self.repo.rename(self.w.root / "b"), self.repo.symlink_to("b")), "resolves elsewhere"),
                                  (lambda: (self.repo / ".git/HEAD").unlink(), "not a git repository")):
                with self.subTest(body=body, words=words):
                    self.setUp()
                    change()
                    self.blocked(words, GREENLIGHT_GIT=self.script("git", body))

    def test_missing_metadata_is_a_proof_even_if_the_rest_cannot_be_inspected(self):
        shutil.rmtree(self.repo / ".git/objects")
        real = os.lstat

        def failing(path, *a, **kw):
            if str(path).startswith(str(self.repo / ".git") + "/"):
                raise OSError(5, "Input/output error")
            return real(path, *a, **kw)
        reasons, why = self.in_process(os__lstat=failing)
        self.assertEqual((reasons, why), ([f"checkout: not a git repository: {self.repo}"], None))

    def test_a_replaced_checkout_reports_everything_that_differs(self):
        other = self.w.repo("b", remote=OTHER, node_id="R_b")
        self.repo.rename(self.w.root / "old")
        self.repo.symlink_to(other)
        self.blocked("resolves elsewhere", "canonical_remote changed", "node_id changed")

    def test_policy_drift_still_blocks_when_the_identity_cannot_be_checked(self):
        copy = self.w.own_checkout()
        self.w.run("config", "apply", "--project", "alpha", "--profile", "cli@1", check=True)
        g = json.loads((copy / "policy/global.json").read_text())
        (copy / "policy/global.json").write_text(json.dumps({**g, "version": 2}))
        out = self.blocked("policy: global", GH_BIN=self.script("gh", "exit 1"))
        self.assertIn("node_id", out["unverified"])
        self.assertNotIn("node_id", " ".join(out["reasons"]))


if __name__ == "__main__":
    unittest.main()
