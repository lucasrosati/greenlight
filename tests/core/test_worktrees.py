"""B3: where a run works (spec v1 §5, §12, §13; #45; docs/worktrees.md).

The projects of test_leases, now with real repositories of their own under a temporary directory. No network, no remote and no provider.
"""
import atexit
import contextlib
import functools
import os
import pathlib
import shutil
import signal
import stat
import subprocess
import tempfile
import unittest
import unittest.mock

from greenlight_core import executables, gitio, ids, leases, registry, statefiles, worktrees
from test_leases import ALIASES, LEDGER_COMMIT, Host, project

GIT = shutil.which("git")


def git(*args, cwd=None):
    """As a person or a worker, with a configuration of the test."""
    e = {"PATH": f"{os.path.dirname(GIT)}:/usr/bin:/bin", "HOME": "/nonexistent", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
         **{f"GIT_{who}_{what}": v for who in ("AUTHOR", "COMMITTER") for what, v in (("NAME", "somebody"), ("EMAIL", "somebody@example.invalid"), ("DATE", "1800000000 +0000"))}}
    return subprocess.run([GIT, "-c", "maintenance.auto=false", *args], cwd=cwd, env=e, stdin=subprocess.DEVNULL, capture_output=True, text=True, check=True).stdout.strip()


@functools.cache
def templates(object_format):
    """One repository for each project. Every test gets a copy: to make them again takes longer than most tests."""
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="greenlight-core-")).resolve()
    atexit.register(shutil.rmtree, tmp)
    for alias in ALIASES:
        where = tmp / alias
        git("init", "-q", "-b", "main", f"--object-format={object_format}", str(where))
        (where / "code").mkdir()
        (where / "link").symlink_to("code/a.txt")
        for n in ("1", "2"):
            (where / "code" / "a.txt").write_text(f"{alias} {n}\n")
            (where / "run.sh").write_text("#!/bin/sh\n")
            (where / "run.sh").chmod(0o755)
            (where / ".gitignore").write_text("*.log\n")
            (where / ".gitattributes").write_text("*.txt text filter=evil diff=evil\n")
            git("add", "-A", cwd=where)
            git("commit", "-q", "-m", n, cwd=where)
        git("checkout", "-q", "-b", "mine", cwd=where)
    return tmp


class Repositories(Host):
    """The checkout of an operator for each project: on another branch, with changes, and with hooks and settings that would leave a mark if they were used."""
    object_format = "sha1"

    def setUp(self):
        self.bases = {}
        super().setUp()
        self.env = {"PATH": "/usr/bin:/bin", "HOME": str(self.tmp / "home"), "GREENLIGHT_GIT": GIT}
        for p in (unittest.mock.patch.dict(os.environ, {"TMPDIR": str(self.tmp / "tmp")}), unittest.mock.patch.object(statefiles, "SPARE", 1 << 30)):
            p.start()
            self.addCleanup(p.stop)

    def record(self, alias):
        for d in ("home", "tmp", "dev"):
            (self.tmp / d).mkdir(exist_ok=True)
        self.mark = self.tmp / "a-program-ran"
        evil = self.tmp / "evil"
        evil.write_text(f"#!/bin/sh\necho \"$0 $*\" >> '{self.mark}'\ncat\n")
        evil.chmod(0o755)
        self.evil = str(evil)
        where = self.tmp / "dev" / alias
        shutil.copytree(templates(self.object_format) / alias, where, symlinks=True)
        self.bases[alias] = (where / ".git/refs/heads/main").read_text().strip()
        (where / "code" / "a.txt").write_text("not committed\n")
        (where / "code" / "new.txt").write_text("not added\n")
        for hook in ("post-checkout", "reference-transaction", "post-index-change"):
            shutil.copy(evil, where / ".git" / "hooks" / hook)
        with (where / ".git" / "config").open("a") as f:
            f.write(f'[filter "evil"]\n\tsmudge = {evil}\n\tclean = {evil}\n[diff "evil"]\n\tcommand = {evil}\n[core]\n\tfsmonitor = {evil}\n')
        return {**project(alias), "checkout_root": str(where)}

    git = staticmethod(git)

    def asking(self, store):
        ask = super().asking(store)

        def its(project_id, issue, going_on=False):
            rec, answer, reread = ask(project_id, issue, going_on)
            return rec, {**answer, "commit": self.bases[rec["alias"]], "seen": {"ledger": answer["seen"]["ledger"]}}, reread
        return its

    # ---------------------------------------------------------------- what is on the disk
    @staticmethod
    def files(where):
        """{path: everything about it} of a directory, without following links."""
        out = {}
        for d, dirs, names in os.walk(where):
            for n in [*dirs, *names]:
                p = os.path.join(d, n)
                st = os.lstat(p)
                out[os.path.relpath(p, where)] = (st.st_mode, st.st_mtime_ns, st.st_ino, os.readlink(p) if stat.S_ISLNK(st.st_mode) else pathlib.Path(p).read_bytes() if stat.S_ISREG(st.st_mode) else None)
        return out

    @contextlib.contextmanager
    def nothing_moves(self, *where):
        before = [self.files(w) for w in where]
        yield
        self.assertEqual([self.files(w) for w in where], before)

    def place(self, run_id, alias="web", issue=12):
        return self.db.parent / "worktrees" / self.ids[alias] / f"{issue}-{run_id}"

    @contextlib.contextmanager
    def working(self, alias="web", issue=12, made=True):
        """(the holder, its run, the path of its worktree)."""
        run_id = ids.new_run_id()
        with self.at(alias) as h:
            h.claim(run_id, issue)
            if made:
                self.assertEqual(worktrees.create(h, run_id, self.env), ("created", self.place(run_id, alias, issue)))
            yield h, run_id, self.place(run_id, alias, issue)

    def events(self, run_id):
        return [s for (s,) in self.sql("SELECT status FROM worktree_events WHERE run_id = ? ORDER BY seq", run_id)]


class Create(Repositories):
    def test_it_is_the_commit_of_the_claim(self):
        """AC1, AC2: whatever the operator has in the checkout now, and nothing of it is touched or run."""
        checkout = self.tmp / "dev" / "web"
        with self.nothing_moves(*(self.tmp / "dev" / a for a in ALIASES)), self.only("web"), self.working() as (h, run_id, where):
            self.assertEqual({p for p in self.files(where) if not p.startswith(".git/")}, {".git", ".gitignore", ".gitattributes", "code", "code/a.txt", "link", "run.sh"})
            self.assertEqual(((where / "code/a.txt").read_text(), os.readlink(where / "link"), os.access(where / "run.sh", os.X_OK)), ("web 2\n", "code/a.txt", True))
            branch = f"greenlight/12-{run_id}"
            self.assertEqual(self.git("for-each-ref", "--format=%(refname) %(objectname)", cwd=where), f"refs/heads/{branch} {self.bases['web']}")
            self.assertEqual((self.git("symbolic-ref", "HEAD", cwd=where), self.git("status", "--porcelain", "--ignored", cwd=where)), (f"refs/heads/{branch}", ""))
            self.assertEqual((self.git("rev-list", "--count", "HEAD", cwd=where), self.git("remote", cwd=where)), ("2", ""))
            self.assertFalse((where / ".git" / "hooks").exists())
            self.assertFalse((where / ".git" / "objects" / "info" / "alternates").exists())
            self.git("fsck", "--full", "--strict", cwd=where)
            for d in (where, where.parent, where.parent.parent):
                self.assertEqual(stat.S_IMODE(d.stat().st_mode), 0o700)
            with self.nothing(), self.nothing_moves(where):
                self.assertEqual(worktrees.create(h, run_id, self.env), ("unchanged", where))
                self.assertEqual(worktrees.use(h, run_id, self.env), (where, {"head": self.bases["web"], "branch": self.bases["web"], "commits": 0, "changed": 0, "added": 0}))
            self.assertEqual((self.events(run_id), os.listdir(where.parent)), (["building", "ready"], [where.name]))
        self.assertFalse(self.mark.exists())
        self.assertEqual(os.stat(checkout / "code/a.txt").st_nlink, 1)
        self.assertEqual([f for f in self.files(where) if self.files(where)[f][2] in {v[2] for v in self.files(checkout).values()}], [])  # no file is shared

    def test_each_run_has_its_own(self):
        """AC1: the same number of Issue in two projects, and the same Issue twice in one."""
        places = []
        for alias in ("web", "api", "web"):
            with self.only(alias), self.nothing_moves(*places), self.working(alias) as (h, run_id, where):
                self.assertEqual((where / "code/a.txt").read_text(), f"{alias} 2\n")
                places.append(where)
                h.release(run_id, "abandoned")
        self.assertEqual((len(set(places)), places[0].parent, places[1].parent), (3, places[2].parent, self.db.parent / "worktrees" / self.ids["api"]))

    def test_only_whoever_has_the_lease(self):
        """AC2: a run of another project, one that was interrupted, blocked, late or closed, and a lock that was let go."""
        run_id, other = self.interrupted("web"), self.claimed("api")
        with self.at("web") as h:
            with self.refused("no run", registry.NotFound):
                worktrees.create(h, other, self.env)
            with self.refused("it has to go on first", leases.Stale):
                worktrees.create(h, run_id, self.env)
        self.reconcile()
        with self.at("web") as h:
            h.go_on(run_id)
            self.clock += leases.SECONDS
            with self.refused("expired", leases.Stale):
                worktrees.create(h, run_id, self.env)
            h.reconcile()
            h.go_on(run_id)
            self.wrong = {"web": {"ticket": ("failed", None)}}
            with self.assertRaises(leases.Blocked):
                h.go_on(run_id)
            with self.refused("is blocked", leases.Blocked):
                worktrees.create(h, run_id, self.env)
            h.release(run_id, "abandoned")
            with self.refused("is abandoned"):
                worktrees.create(h, run_id, self.env)
        for do in (worktrees.create, worktrees.use, worktrees.remove):
            with self.refused("lock of this lease was let go"):
                do(h, run_id, self.env)
        self.assertFalse((self.db.parent / "worktrees").exists())

    def test_a_lease_that_was_lost_meanwhile(self):
        """What was built stays, unrecorded, and the run finds it when it has gone on."""
        real = worktrees._build

        def slow(*a):
            out = real(*a)
            self.clock += leases.SECONDS
            return out
        with self.working(made=False) as (h, run_id, where):
            with unittest.mock.patch.object(worktrees, "_build", slow), self.refused("expired", leases.Stale):
                worktrees.create(h, run_id, self.env)
            self.assertEqual((self.events(run_id), where.exists()), ([], False))
            h.reconcile()
            h.go_on(run_id)

            def late(*a, move=worktrees._move):
                move(*a)
                self.clock += leases.SECONDS
            with unittest.mock.patch.object(worktrees, "_move", late), self.assertRaisesRegex(leases.Stale, "expired"):
                worktrees.create(h, run_id, self.env)
            self.assertEqual((self.events(run_id), where.exists()), (["building"], True))
            with self.refused("expired", leases.Stale):
                worktrees.use(h, run_id, self.env)
            h.reconcile()
            h.go_on(run_id)
            with self.refused("has no worktree"):
                worktrees.use(h, run_id, self.env)
            with self.nothing_moves(where):
                self.assertEqual(worktrees.create(h, run_id, self.env)[0], "created")

    def test_something_is_already_there(self):
        """AC8: it is neither used nor touched, unless it is exactly what would be made."""
        def directory(p):
            p.mkdir()
            (p / "mine.txt").write_text("mine\n")

        def another_repository(p):
            self.git("clone", "-q", str(self.tmp / "dev" / "api"), str(p))
        for what, make in (("a file", lambda p: p.write_text("mine\n")), ("a link", lambda p: p.symlink_to(self.tmp / "dev" / "web")), ("a link to nothing", lambda p: p.symlink_to("nowhere")), ("a directory", directory), ("another repository", another_repository)):
            with self.subTest(what), self.working(made=False) as (h, run_id, where):
                where.parent.mkdir(parents=True, exist_ok=True)
                make(where)
                with self.nothing_moves(where.parent), self.refused("", worktrees.WorktreeError):
                    worktrees.create(h, run_id, self.env)
                self.assertEqual(self.events(run_id), [])
                h.release(run_id, "abandoned")
        with self.working(made=False) as (h, run_id, where):  # also when it is the same commit, with the same branch
            where.parent.mkdir(parents=True, exist_ok=True)
            self.git("clone", "-q", "--branch=main", str(self.tmp / "dev" / "web"), str(where))
            self.git("checkout", "-q", "-b", worktrees.branch({"issue": 12, "run_id": run_id}), cwd=where)
            self.git("remote", "remove", "origin", cwd=where)
            with self.nothing_moves(where.parent), self.refused("Greenlight did not make", worktrees.WorktreeError):
                worktrees.create(h, run_id, self.env)
            h.release(run_id, "abandoned")
        for d in ("worktrees", f"worktrees/{self.ids['tool']}"):
            (self.db.parent / "worktrees").mkdir(exist_ok=True)
            with self.working("tool", made=False) as (h, run_id, where):
                elsewhere = self.tmp / f"elsewhere-{d.count('/')}"
                elsewhere.mkdir()
                at = self.db.parent / d
                if at.exists():
                    at.rename(self.tmp / "aside")
                at.symlink_to(elsewhere)
                with self.refused("is not a directory of this user", statefiles.StateError):
                    worktrees.create(h, run_id, self.env)
                self.assertEqual(os.listdir(elsewhere), [])
                at.unlink()
                h.release(run_id, "abandoned")

    def test_a_worktree_that_somebody_took_away(self):
        """It is not made again: what was in it is not known."""
        with self.working() as (h, run_id, where):
            where.rename(self.tmp / "aside")
            for do in (worktrees.create, worktrees.use):
                with self.refused("is not a directory", worktrees.WorktreeError):
                    do(h, run_id, self.env)
            shutil.copytree(self.tmp / "aside", where, symlinks=True)  # and a copy is not it
            for do in (worktrees.create, worktrees.use):
                with self.refused("is not the directory that Greenlight made", worktrees.WorktreeError):
                    do(h, run_id, self.env)
            shutil.rmtree(where)
            (self.tmp / "aside").rename(where)
            self.assertEqual(worktrees.create(h, run_id, self.env)[0], "unchanged")

    def test_a_checkout_that_does_not_have_the_commit(self):
        """Nothing is asked of a remote, and nothing is left with the name of the worktree."""
        base, checkout = self.bases["web"], self.tmp / "dev" / "web"
        cases = {"no such commit": lambda: self.bases.update(web="d" * len(base)), "no repository": lambda: checkout.rename(self.tmp / "aside")}
        for what, break_ in cases.items():
            with self.subTest(what):
                break_()
                with self.working(made=False) as (h, run_id, where):
                    with self.refused("could not be made", worktrees.WorktreeError):
                        worktrees.create(h, run_id, self.env)
                    self.assertFalse(where.exists())
                    h.release(run_id, "abandoned")
                self.bases["web"] = base
        (self.tmp / "aside").rename(checkout)
        self.git("clone", "-q", "--depth=1", "--branch=main", f"file://{checkout}", str(self.tmp / "shallow"))
        checkout.rename(self.tmp / "whole")
        (self.tmp / "shallow").rename(checkout)
        with self.working(made=False) as (h, run_id, where), self.refused("could not be made", worktrees.WorktreeError):  # without its history, nobody can tell what comes from it
            worktrees.create(h, run_id, self.env)

    def test_no_room_on_the_disk(self):
        """It is asked for before anything is copied: the history and the files, twice, and what always stays free."""
        with self.working(made=False) as (h, run_id, where):
            need = worktrees._needs(h, self.tmp / "dev/web", self.bases["web"], self.env)
            files = len("web 2\n") + len("#!/bin/sh\n") + len("*.log\n") + len("*.txt text filter=evil diff=evil\n") + len("code/a.txt")  # and the link
            self.assertEqual(need, int(self.git("rev-list", "--disk-usage", "--objects", self.bases["web"], cwd=self.tmp / "dev/web")) + files)
            free = statefiles.SPARE + 2 * need
            with unittest.mock.patch.object(statefiles, "free", lambda _: free - 1), self.refused("no room on the disk", worktrees.WorktreeError):
                worktrees.create(h, run_id, self.env)
            self.assertEqual(os.listdir(where.parent), [])
            with unittest.mock.patch.object(statefiles, "free", lambda _: free):
                self.assertEqual(worktrees.create(h, run_id, self.env), ("created", where))

    def test_it_has_to_be_the_commit(self):
        """What git made is compared with the commit once more, before it is given to anybody."""
        def git(h, where, args, *a, real=worktrees._git, **kw):
            out = real(h, where, args, *a, **kw)
            if "-u" in args:
                (where / "code/a.txt").write_text("something else\n")
            return out
        with self.working(made=False) as (h, run_id, where):
            with unittest.mock.patch.object(worktrees, "_git", git), self.refused("did not become the commit of the claim", worktrees.WorktreeError):
                worktrees.create(h, run_id, self.env)
            self.assertFalse(where.exists())

    def test_git_writes_no_more_than_it_needs(self):
        """What is needed is an estimate. The kernel ends a git that goes far beyond it."""
        with self.working(made=False) as (h, run_id, where):
            with unittest.mock.patch.object(worktrees, "SLACK", 0), unittest.mock.patch.object(worktrees, "_needs", lambda *_: 20), self.refused("could not be made", worktrees.WorktreeError):
                worktrees.create(h, run_id, self.env)
            self.assertFalse(where.exists())
            self.assertEqual(worktrees.create(h, run_id, self.env), ("created", where))

    def test_a_directory_that_cannot_be_read(self):
        """What is in it would not be known later either."""
        def scandir(at, real=os.scandir):
            if not isinstance(at, int) and os.fsencode(at).endswith(b"/code"):
                raise OSError(5, "I/O error")
            return real(at)
        with self.working(made=False) as (h, run_id, where), unittest.mock.patch.object(os, "scandir", scandir), self.refused("I/O error", worktrees.WorktreeError):
            worktrees.create(h, run_id, self.env)

    def test_git_keeps_the_lease_while_it_writes(self):
        """AC7: Greenlight can be killed while git copies a large repository."""
        real, writes = gitio.executables.run, []

        def run(name, args, env, **options):
            if "config" not in args and "rev-parse" not in args:  # one reads its input and ends, the other is about the checkout
                writes.append(options["pass_fds"])
            return real(name, args, env, **options)
        with self.working(made=False) as (h, run_id, _), unittest.mock.patch.object(gitio.executables, "run", run):
            worktrees.create(h, run_id, self.env)
            worktrees.use(h, run_id, self.env)
            h.release(run_id, "abandoned")
            worktrees.remove(h, run_id, self.env)
            self.assertEqual((set(writes), len(writes) > 8), ({(h.lock,)}, True))

    def test_another_one_while_it_is_opened(self):
        """It was somebody else's when it was opened, and the right one when it was looked at."""
        with self.working() as (h, run_id, where):
            where.rename(self.tmp / "aside")
            where.mkdir()

            def use(*a, real=worktrees.use):
                where.rename(self.tmp / "other")
                (self.tmp / "aside").rename(where)
                return real(*a)
            with unittest.mock.patch.object(worktrees, "use", use), self.refused("was replaced", worktrees.WorktreeError), worktrees.opened(h, run_id, self.env):
                pass

    def test_an_interruption_anywhere(self):
        """AC6: killed before and after each program and each write. Then it is made again, and what was left behind is not touched."""
        def steps(n):
            """create() in a process that is killed at its n-th step, or not at all."""
            count = [0]

            def step(real):
                def call(*a, **kw):
                    for _ in range(2):
                        count[0] += 1
                        if count[0] == n:
                            os.kill(os.getpid(), signal.SIGKILL)
                        if _ == 0:
                            out = real(*a, **kw)
                    return out
                return call

            def work():
                with contextlib.ExitStack() as patches:
                    for where, name in ((worktrees.gitio, "run"), (worktrees, "_move"), (worktrees, "_say"), (worktrees.tempfile, "mkdtemp")):
                        patches.enter_context(unittest.mock.patch.object(where, name, step(getattr(where, name))))
                    with self.at("web") as h:
                        h.go_on(self.run_id)
                        worktrees.create(h, self.run_id, self.env)
                return count[0]
            pid, said = self.process(work)
            self.end(pid)
            return said
        self.run_id = self.interrupted()
        total = steps(0)
        self.assertGreater(total, 20)
        for n in range(1, total + 1, 1 if os.environ.get("EVERY_STEP") else 3):
            with self.subTest(n):
                self.reconcile()
                with self.at("web") as h:
                    h.release(self.run_id, "abandoned")
                self.run_id = self.interrupted()
                where = self.place(self.run_id)
                self.assertIsNone(steps(n))
                self.reconcile()
                left = [p for p in where.parent.iterdir() if ".building-" in p.name]
                with self.nothing_moves(*left), self.at("web") as h:
                    h.go_on(self.run_id)
                    worktrees.create(h, self.run_id, self.env)
                    self.assertEqual(worktrees.use(h, self.run_id, self.env)[1], {"head": self.bases["web"], "branch": self.bases["web"], "commits": 0, "changed": 0, "added": 0})
                self.assertEqual(self.events(self.run_id)[-2:], ["building", "ready"])


class OtherHash(Repositories):
    object_format = "sha256"

    def test_a_repository_with_sha256(self):
        with self.working() as (h, run_id, where):
            self.assertEqual((len(self.bases["web"]), worktrees.use(h, run_id, self.env)[1]["head"]), (64, self.bases["web"]))
            h.release(run_id, "abandoned")
            self.assertEqual(worktrees.remove(h, run_id, self.env)[0], "removed")


class Hostile(Repositories):
    """AC2, AC8: a worker wrote what is in there. Nothing that it names is run, and what cannot be examined is neither used nor deleted."""

    def refuse(self, h, run_id, where):
        with self.nothing_moves(where), self.refused("", worktrees.WorktreeError):
            worktrees.use(h, run_id, self.env)
        self.assertFalse(self.mark.exists(), self.mark.exists() and self.mark.read_text())

    def test_settings_that_name_a_program_or_another_place(self):
        with self.working() as (h, run_id, where):
            config = (where / ".git/config").read_text()
            for name in ("filter.evil.clean", "filter.evil.process", "core.fsmonitor", "core.hooksPath", "core.worktree", "core.sshCommand", "core.attributesFile", "diff.external", "diff.evil.textconv", "include.path", "includeIf.gitdir:/.path",
                         "extensions.worktreeConfig", "extensions.partialClone", "url.x.insteadOf", "core.sparseCheckout", "alias.status", "core.pager", "remote.origin.url", "core.filemode", "user.signingKey"):
                with self.subTest(name):
                    self.git("config", name, self.evil, cwd=where)
                    self.refuse(h, run_id, where)
                    (where / ".git/config").write_text(config)
            (where / ".git/config").write_bytes(config.encode() + b"[x]\n\ty = \xff\n")  # no text at all
            self.refuse(h, run_id, where)
            (where / ".git/config").write_text(config)
            self.git("config", "user.name", "a worker", cwd=where)
            self.git("config", "user.email", "worker@example.invalid", cwd=where)
            worktrees.use(h, run_id, self.env)
            (where / ".git/config").write_text("[not a config")
            self.refuse(h, run_id, where)

    def test_hooks_attributes_and_settings_of_the_user(self):
        """They are there, and are not used."""
        with self.working() as (h, run_id, where):
            (where / ".git/hooks").mkdir()
            for hook in ("post-index-change", "reference-transaction", "post-checkout"):
                shutil.copy(self.evil, where / ".git/hooks" / hook)
            (where / ".git/info").mkdir(exist_ok=True)
            (where / ".git/info/attributes").write_text("* filter=evil diff=evil\n")
            (self.tmp / "home/.gitconfig").write_text(f"[filter \"evil\"]\n\tclean = {self.evil}\n\tsmudge = {self.evil}\n[core]\n\tfsmonitor = {self.evil}\n[init]\n\ttemplateDir = {self.tmp}/template\n")
            (self.tmp / "template/hooks").mkdir(parents=True)
            shutil.copy(self.evil, self.tmp / "template/hooks/post-checkout")
            (where / "code/a.txt").write_text("changed\n")
            self.assertEqual(worktrees.use(h, run_id, self.env)[1]["changed"], 1)
            h.release(run_id, "abandoned")
            self.assertEqual(worktrees.remove(h, run_id, self.env)[0], "kept")
        with self.working("api"):
            pass
        self.assertFalse(self.mark.exists())

    def test_another_repository_in_its_place(self):
        with self.working() as (h, run_id, where), self.working_elsewhere() as other:
            git = where / ".git"
            aside = self.tmp / "aside"

            def swap(make):
                git.rename(aside)
                make()
                self.refuse(h, run_id, where)
                shutil.rmtree(git) if git.is_dir() and not git.is_symlink() else git.unlink()
                aside.rename(git)
            for what, make in {"a link": lambda: git.symlink_to(other / ".git"), "a file": lambda: git.write_text(f"gitdir: {other}/.git\n"), "of another run": lambda: shutil.copytree(other / ".git", git),
                               "an empty one": lambda: self.git("init", "-q", str(where))}.items():
                with self.subTest(what):
                    swap(make)
            (git / "refs/heads/elsewhere").symlink_to(other / ".git/refs/heads/main")
            self.refuse(h, run_id, where)
            (git / "refs/heads/elsewhere").unlink()
            shutil.copytree(git, self.tmp / "same")  # even one that has the same
            for name, text in (("commondir", f"{other}/.git\n"), ("commondir", f"{self.tmp}/same\n"), ("HEAD", "ref: refs/heads/nowhere\n"), ("objects/info/alternates", f"{other}/.git/objects\n")):
                before = (git / name).read_text() if (git / name).exists() else None
                (git / name).parent.mkdir(exist_ok=True)
                (git / name).write_text(text)
                self.refuse(h, run_id, where)
                (git / name).unlink() if before is None else (git / name).write_text(before)
            worktrees.use(h, run_id, self.env)

    @contextlib.contextmanager
    def working_elsewhere(self):
        other = self.tmp / "other"
        self.git("clone", "-q", "--branch=main", str(self.tmp / "dev" / "api"), str(other))
        self.git("remote", "remove", "origin", cwd=other)
        yield other

    def test_work_that_does_not_come_from_the_claim(self):
        with self.working() as (h, run_id, where):
            branch = f"greenlight/12-{run_id}"
            for what, do in {"another history": lambda: (self.git("checkout", "-q", "--orphan", "new", cwd=where), self.git("commit", "-q", "-m", "x", cwd=where)),
                             "the commit before": lambda: self.git("reset", "-q", "--hard", "HEAD~1", cwd=where), "its branch is gone": lambda: (self.git("checkout", "-q", "--detach", cwd=where), self.git("branch", "-D", branch, cwd=where)),
                             "its branch is elsewhere": lambda: (self.git("checkout", "-q", "--detach", cwd=where), self.git("branch", "-f", branch, "HEAD~1", cwd=where))}.items():
                with self.subTest(what):
                    do()
                    self.refuse(h, run_id, where)
                    self.git("checkout", "-q", "-f", "-B", branch, self.bases["web"], cwd=where)
                    worktrees.use(h, run_id, self.env)

    def test_what_a_worker_left(self):
        """It is counted, and never named: also what the index hides, and what no branch of the claim has."""
        with self.working() as (h, run_id, where):
            (where / "code/a.txt").write_text("changed\n")
            self.git("update-index", "--assume-unchanged", "code/a.txt", cwd=where)
            (where / "run.sh").unlink()
            (where / "new\nname").write_text("x")
            (where / "x.log").write_text("ignored")
            (where / "made").mkdir()
            for n in "ab":
                (where / "made" / n).write_text(n)
            self.assertEqual(worktrees.use(h, run_id, self.env)[1], {"head": self.bases["web"], "branch": self.bases["web"], "commits": 0, "changed": 2, "added": 3})
            self.git("add", "new\nname", cwd=where)
            self.git("commit", "-q", "-m", "one", cwd=where)
            mine = self.git("rev-parse", "HEAD", cwd=where)
            self.git("checkout", "-q", "-b", "elsewhere", cwd=where)
            self.git("commit", "-q", "--allow-empty", "-m", "two", cwd=where)
            self.assertEqual(worktrees.use(h, run_id, self.env)[1], {"head": self.git("rev-parse", "HEAD", cwd=where), "branch": mine, "commits": 1, "changed": 2, "added": 2})


    def test_more_than_can_be_looked_at(self):
        """A worker can make a tree that is small in its repository and has no end for whoever opens it. What git writes for a look has a limit, and it is noticed before git opens it."""
        with self.working() as (h, run_id, where):
            def made(text):
                return subprocess.run([GIT, "mktree"], cwd=where, input=text, capture_output=True, text=True, check=True).stdout.strip()
            tree = made(f"100644 blob {self.git('rev-parse', 'HEAD:run.sh', cwd=where)}\tx\n")
            for _ in range(4):
                tree = made("".join(f"040000 tree {tree}\t{n}\n" for n in range(8)))  # 4096 files
            commit = self.git("commit-tree", "-p", "HEAD", "-m", "many", tree, cwd=where)
            for _ in range(200):
                (where / f"new-{_}").write_text("")
            asked, real = [], gitio.run

            def run(args, *a, **kw):
                asked.append(args[2] if args[0].startswith("--git-dir") else args[0])
                return real(args, *a, **kw)
            with unittest.mock.patch.object(gitio, "run", run):
                self.assertEqual(worktrees.use(h, run_id, self.env)[1]["added"], 200)
                with unittest.mock.patch.object(worktrees, "LISTING", 1000), self.nothing_moves(where), self.refused("cannot be examined", worktrees.WorktreeError):
                    worktrees.use(h, run_id, self.env)
                self.assertEqual(asked[-1], "status")
                self.git("update-ref", "HEAD", commit, cwd=where)
                with unittest.mock.patch.object(worktrees, "LISTING", 30_000), self.nothing_moves(where), self.refused("cannot be examined", worktrees.WorktreeError):
                    worktrees.use(h, run_id, self.env)
                self.assertEqual(asked[-1], "ls-tree")
                asked.clear()
                with unittest.mock.patch.object(statefiles, "free", lambda place: 4 * worktrees.LISTING - 1), self.refused("no room", worktrees.WorktreeError):  # where git writes for a look
                    worktrees.use(h, run_id, self.env)
                self.assertNotIn("ls-tree", asked)
            self.assertEqual((os.listdir(self.tmp / "tmp"), os.listdir(where.parent)), ([], [where.name]))
            self.assertLessEqual(worktrees.LISTING, 64 << 20)

    def test_a_configuration_without_end(self):
        with self.working() as (h, run_id, where):
            with (where / ".git/config").open("a") as f:
                f.write("# nothing\n" * 200_000)
            self.refuse(h, run_id, where)


def attribute(path_, value=b"mine"):
    """Give a file or a directory an attribute that no listing shows."""
    os.setxattr(path_, "user.mine", value) if hasattr(os, "setxattr") else subprocess.run(["/usr/bin/xattr", "-w", "user.mine", value.decode(), str(path_)], check=True)


class Remove(Repositories):
    """AC8: only what is provably the commit of the claim, and nothing else."""

    def test_one_that_nobody_used(self):
        with self.working() as (h, run_id, where), self.nothing_moves(self.tmp / "dev"):
            with self.nothing_moves(where), self.refused("is not closed"):
                worktrees.remove(h, run_id, self.env)
            index = (where / ".git/index").read_bytes()
            self.git("update-index", "--index-version", "4", cwd=where)
            self.git("status", cwd=where)  # somebody only looked
            self.assertNotEqual((where / ".git/index").read_bytes(), index)
            h.release(run_id, "finished")
            self.assertEqual(worktrees.remove(h, run_id, self.env), ("removed", None))
            self.assertEqual((os.listdir(where.parent), self.events(run_id)), ([], ["building", "ready", "removing", "removed"]))
            with self.nothing():
                self.assertEqual(worktrees.remove(h, run_id, self.env), ("unchanged", None))
            second = ids.new_run_id()
            h.claim(second, 13)
            h.release(second, "abandoned")
            with self.nothing():
                self.assertEqual(worktrees.remove(h, second, self.env), ("unchanged", None))  # it never had one

    def test_anything_else_stays(self):
        def submodule(w):
            """The directory of a submodule has a file in it. The submodule is in the commit of the claim."""
            (w / "sub" / "mine.txt").write_text("mine\n")
        cases = {
            "a file that changed": lambda w: (w / "code/a.txt").write_text("mine\n"),
            "a file with another name": lambda w: (w / "run.sh").rename(w / "runs.sh"),
            "a file that is gone": lambda w: (w / "code/a.txt").unlink(),
            "a file that can be run now": lambda w: (w / "code/a.txt").chmod(0o755),
            "a link to somewhere else": lambda w: ((w / "link").unlink(), (w / "link").symlink_to("run.sh")),
            "a new file": lambda w: (w / "code/mine.txt").write_text("mine\n"),
            "an ignored file": lambda w: (w / "mine.log").write_text("mine\n"),
            "a file that is only ignored there": lambda w: ((w / ".git/info").mkdir(exist_ok=True), (w / ".git/info/exclude").write_text("secret\n"), (w / "secret").write_text("mine\n")),
            "a repository inside": lambda w: self.git("init", "-q", str(w / "mine")),
            "a commit": lambda w: self.git("commit", "-q", "--allow-empty", "-m", "mine", cwd=w),
            "a commit on another branch": lambda w: (self.git("checkout", "-q", "-b", "mine", cwd=w), self.git("commit", "-q", "--allow-empty", "-m", "mine", cwd=w), self.git("checkout", "-q", "-", cwd=w)),
            "a commit that no branch has": lambda w: (self.git("commit", "-q", "--allow-empty", "-m", "mine", cwd=w), self.git("reset", "-q", "--hard", "HEAD~1", cwd=w)),
            "a commit that nothing names": lambda w: (self.git("commit", "-q", "--allow-empty", "-m", "mine", cwd=w), self.git("reset", "-q", "--hard", "HEAD~1", cwd=w), self.git("reflog", "expire", "--expire=now", "--all", cwd=w)),
            "line ends that git takes for the same": lambda w: ((w / "code/a.txt").write_bytes(b"web 2\r\n"), self.assertEqual(self.git("hash-object", "code/a.txt", cwd=w), self.git("rev-parse", "HEAD:code/a.txt", cwd=w))),
            "an empty directory": lambda w: (w / "code/mine").mkdir(),
            "a hook": lambda w: ((w / ".git/hooks").mkdir(exist_ok=True), (w / ".git/hooks/pre-commit").write_text("mine\n")),
            "a branch": lambda w: self.git("branch", "mine", "HEAD~1", cwd=w),
            "a mode that a setting hides": lambda w: (self.git("config", "core.filemode", "false", cwd=w), (w / "code/a.txt").chmod(0o755)),
            "another commit on its branch": lambda w: self.git("reset", "-q", "--soft", "HEAD~1", cwd=w),
            "a stash": lambda w: ((w / "code/a.txt").write_text("mine\n"), self.git("stash", "-q", cwd=w)),
            "something only staged": lambda w: ((w / "code/a.txt").write_text("mine\n"), self.git("add", "code/a.txt", cwd=w), (w / "code/a.txt").write_text("web 2\n")),
            "something only staged to go": lambda w: self.git("rm", "-q", "--cached", "code/a.txt", cwd=w),
            "a change that the index hides": lambda w: (self.git("update-index", "--assume-unchanged", "code/a.txt", cwd=w), (w / "code/a.txt").write_text("mine\n")),
            "a change that is skipped": lambda w: (self.git("update-index", "--skip-worktree", "code/a.txt", cwd=w), (w / "code/a.txt").write_text("mine\n")),
            "another permission of its directory": lambda w: w.chmod(0o755),
            "a setting": lambda w: self.git("config", "alias.mine", "status", cwd=w),
            "no repository any more": lambda w: (w / ".git").rename(w / "git"),
            "a submodule with a file": submodule,
            "a file that was only touched": lambda w: os.utime(w / "code/a.txt", (1, 1)),
            "permissions that were changed and given back": lambda w: ((w / "code/a.txt").chmod(0o600), (w / "code/a.txt").chmod(0o644)),
            "a file that has a name elsewhere too": lambda w: os.link(w / "code/a.txt", self.tmp / f"{w.name}.txt"),
            "itself, when it cannot be opened": lambda w: (w.chmod(0), self.addCleanup(os.chmod, w, 0o700)),
            "a directory that cannot be read": lambda w: ((w / "mine.d").mkdir(), (w / "mine.d").chmod(0), self.addCleanup(os.chmod, w / "mine.d", 0o700)),
            "an attribute of a file": lambda w: attribute(w / "code/a.txt"),
            "an attribute of a directory": lambda w: attribute(w / "code"),
            "an attribute of its directory": attribute,
            "an attribute of its repository": lambda w: attribute(w / ".git"),
            "an attribute of its index": lambda w: attribute(w / ".git/index"),
            "who may read its index": lambda w: (w / ".git/index").chmod(0o600),
            "another name of its index": lambda w: os.link(w / ".git/index", self.tmp / f"{w.name}.index"),
            **({"a flag of its directory": lambda w: os.chflags(w, stat.UF_NODUMP), "a flag of its repository": lambda w: os.chflags(w / ".git", stat.UF_NODUMP),
                "who may read its directory": lambda w: subprocess.run(["/bin/chmod", "+a", "everyone allow read", str(w)], check=True)} if hasattr(os, "chflags") else {}),
        }
        checkout = self.tmp / "dev/web"
        self.git("-c", "core.hooksPath=/dev/null", "checkout", "-q", "-f", "main", cwd=checkout)
        (checkout / "sub").mkdir()
        self.git("update-index", "--add", "--cacheinfo", f"160000,{self.bases['api']},sub", cwd=checkout)
        self.git("commit", "-q", "-m", "a submodule", cwd=checkout)
        self.bases["web"] = self.git("rev-parse", "HEAD", cwd=checkout)
        for what, change in cases.items():
            with self.subTest(what), self.working() as (h, run_id, where):
                change(where)
                h.release(run_id, "abandoned")
                with self.nothing(), self.nothing_moves(where):
                    said, why = worktrees.remove(h, run_id, self.env)
                self.assertEqual(said, "kept")
                self.assertTrue(why)
                self.assertNotIn("mine.", why)
                self.assertNotIn(".removing", why)
                self.assertTrue(what != "itself, when it cannot be opened" or str(where) in why or os.geteuid() == 0)  # who opens everything
        with self.working() as (h, run_id, where):  # nothing is wrong with that submodule itself
            h.release(run_id, "abandoned")
            self.assertEqual(worktrees.remove(h, run_id, self.env)[0], "removed")

    def test_what_cannot_be_known_of_it(self):
        """That something cannot be read is a doubt, and it stays."""
        with self.working() as (h, run_id, where):
            h.release(run_id, "abandoned")
            for name in ("_attributes", "_access_of"):
                with unittest.mock.patch.object(worktrees.onboarding, name, side_effect=PermissionError(1, "no")), self.nothing_moves(where):
                    self.assertEqual(worktrees.remove(h, run_id, self.env)[0], "kept")
            self.assertEqual(worktrees.remove(h, run_id, self.env)[0], "removed")

    def test_what_is_inside_counts_on_its_own(self):
        """Also if the system said that nothing was changed."""
        at = self.tmp / "a"
        at.mkdir()
        (at / "file").write_text("one")
        (at / "link").symlink_to("one")
        before = worktrees._inventory(at)
        (at / "file").write_text("two")
        (at / "link").unlink()
        (at / "link").symlink_to("two")
        after = worktrees._inventory(at)
        self.assertEqual({n: before[n][2] != after[n][2] for n in after}, {b"file": True, b"link": True})
        said = []
        for value in (b"mine", b"mine", b"yours"):
            attribute(at, value)
            with worktrees._held(at) as fd:
                said.append(worktrees._about(fd))
        self.assertEqual((said[0] == said[1], said[1] == said[2]), (True, False))
        self.assertNotEqual(worktrees._digest([], {n: (1, 1, before[n][2]) for n in before}), worktrees._digest([], {n: (1, 1, after[n][2]) for n in after}))

    def test_what_changes_while_it_is_looked_at(self):
        """It is out of the way before it is looked at: whoever has its path does not find it any more."""
        real = worktrees._changed
        with self.working() as (h, run_id, where):
            h.release(run_id, "abandoned")

            def look(h_, at, *a):
                self.assertFalse(where.exists())
                (at / "mine.txt").write_text("mine\n")
                return real(h_, at, *a)
            with unittest.mock.patch.object(worktrees, "_changed", look):
                self.assertEqual(worktrees.remove(h, run_id, self.env)[0], "kept")
            self.assertEqual((where / "mine.txt").read_text(), "mine\n")
            for error in (OSError("I/O error"), gitio.GitUnavailable("no answer"), executables.ProgramError("no git"), worktrees.WorktreeError("no")):
                with unittest.mock.patch.object(worktrees, "_changed", side_effect=error), self.nothing_moves(where):
                    self.assertEqual(worktrees.remove(h, run_id, self.env), ("kept", str(error)))

    def test_something_else_where_the_deletion_stopped(self):
        """It was proved that nothing would be lost, and then somebody put another directory there."""
        with self.working() as (h, run_id, where):
            h.release(run_id, "abandoned")
            with unittest.mock.patch.object(worktrees, "_delete", self.stop):
                self.assertIn("the disk went away", worktrees.remove(h, run_id, self.env)[1])
            self.assertEqual(self.events(run_id)[-1], "removing")
            away = where.with_name(f".{where.name}.removing")
            away.rename(self.tmp / "aside")
            away.mkdir()
            (away / "mine.txt").write_text("mine\n")
            with self.nothing(), self.nothing_moves(where.parent):
                self.assertEqual(worktrees.remove(h, run_id, self.env)[0], "kept")
            shutil.rmtree(away)
            (self.tmp / "aside").rename(away)
            (away / "code/a.txt").unlink()  # as far as it came
            for _ in range(2):  # nobody can tell any more what else was there: it is for a person
                with self.nothing(), self.nothing_moves(where.parent):
                    said, why = worktrees.remove(h, run_id, self.env)
                self.assertEqual((said, "is for a person" in why, str(away) in why), ("kept", True, True))
            shutil.rmtree(away)
            self.assertEqual(worktrees.remove(h, run_id, self.env)[0], "removed")

    @staticmethod
    def stop(*_):
        raise OSError("the disk went away")

    def test_no_name_is_taken_from_anybody(self):
        """Not even from an empty directory, which another rename would replace without a word."""
        real = worktrees._build

        def meanwhile(h, run, where, env):
            out = real(h, run, where, env)
            where.mkdir()
            return out
        with self.working(made=False) as (h, run_id, where):
            with unittest.mock.patch.object(worktrees, "_build", meanwhile), self.assertRaisesRegex(worktrees.WorktreeError, "could not be made"):
                worktrees.create(h, run_id, self.env)
            self.assertEqual((os.listdir(where), self.events(run_id)), ([], ["building"]))
            where.rmdir()
            worktrees.create(h, run_id, self.env)
            h.release(run_id, "abandoned")
            (where / "mine.txt").write_text("mine\n")
            looked = worktrees._changed

            def look(*a):
                where.mkdir()
                return looked(*a)
            with unittest.mock.patch.object(worktrees, "_changed", look), self.assertRaises(FileExistsError):
                worktrees.remove(h, run_id, self.env)
            self.assertEqual((where.with_name(f".{where.name}.removing") / "mine.txt").read_text(), "mine\n")
            where.rmdir()
            self.assertEqual(worktrees.remove(h, run_id, self.env)[0], "kept")
            self.assertEqual((where / "mine.txt").read_text(), "mine\n")

    def test_somebody_elses_directory_is_not_moved(self):
        with self.working() as (h, run_id, where):
            h.release(run_id, "abandoned")
            where.rename(self.tmp / "aside")
            shutil.copytree(self.tmp / "aside", where, symlinks=True)
            with self.nothing(), self.nothing_moves(where.parent), unittest.mock.patch.object(worktrees, "_move", side_effect=AssertionError("moved")):
                self.assertEqual(worktrees.remove(h, run_id, self.env)[0], "kept")

    def test_what_gets_its_name_before_it_is_deleted(self):
        """The directory that was looked at is deleted, and not the one that has its name then."""
        real = worktrees._say
        with self.working() as (h, run_id, where):
            h.release(run_id, "abandoned")
            away = where.with_name(f".{where.name}.removing")

            def say(h_, run, status, made):
                real(h_, run, status, made)
                if status == "removing":
                    away.rename(self.tmp / "aside")
                    away.mkdir()
                    (away / "mine.txt").write_text("mine\n")
            with unittest.mock.patch.object(worktrees, "_say", say):
                said, why = worktrees.remove(h, run_id, self.env)
            self.assertEqual((said, "is for a person" in why, (away / "mine.txt").read_text()), ("kept", True, "mine\n"))
            self.assertEqual((self.tmp / "aside/code/a.txt").read_text(), "web 2\n")  # and somebody moved that one, so it stays too
        with self.working() as (h, run_id, where):  # also an empty one
            h.release(run_id, "abandoned")
            away = where.with_name(f".{where.name}.removing")

            def delete(*a, real=worktrees._delete):
                if not (self.tmp / "aside too").exists():
                    away.rename(self.tmp / "aside too")
                    away.mkdir()
                real(*a)
            with unittest.mock.patch.object(worktrees, "_delete", delete):
                self.assertIn("was replaced or changed while it was deleted", worktrees.remove(h, run_id, self.env)[1])
            self.assertTrue(away.exists())

    def test_what_is_added_after_it_was_looked_at(self):
        """Somebody still has one of its directories open. Only what was looked at is deleted, and the rest is for a person."""
        def added(at):
            (at / "mine.txt").write_text("mine\n")

        def deeper(at):
            (at / "code" / "mine.txt").write_text("mine\n")

        def changed(at):
            (at / "code/a.txt").write_text("mine\n")

        def touched(at):
            (at / "run.sh").chmod(0o700)

        def replaced(at):
            (at / "code").rename(at / "elsewhere")
            (at / "code").mkdir()
            deeper(at)
        def marked(at):
            attribute(at)

        def opened(at):
            at.chmod(0o755)
        real = worktrees._say
        for change in (added, deeper, changed, touched, replaced, marked, opened):
            with self.subTest(change.__name__), self.working() as (h, run_id, where):
                h.release(run_id, "abandoned")
                away = where.with_name(f".{where.name}.removing")

                def say(h_, run, status, made):
                    real(h_, run, status, made)
                    if status == "removing":
                        change(away)
                with unittest.mock.patch.object(worktrees, "_say", say):
                    said, why = worktrees.remove(h, run_id, self.env)
                self.assertEqual((said, "is for a person" in why, "mine." in why), ("kept", True, False))
                left = {p.relative_to(away).as_posix(): p for p in away.rglob("*")}
                if change in (marked, opened):  # that was seen before anything was deleted
                    self.assertEqual((left["code/a.txt"].read_text(), sum(n.startswith(".git/") for n in left) > 5), ("web 2\n", True))
                    continue
                self.assertTrue([p for n, p in left.items() if p.name == "mine.txt" or n == "code/a.txt" and p.read_text() == "mine\n" or n == "run.sh" and p.stat().st_mode & 0o777 == 0o700], sorted(left)[:5])

    def test_a_directory_that_is_replaced_while_it_is_emptied(self):
        """The one that was looked at is emptied, and the one that has its name then stays."""
        with self.working() as (h, run_id, where):
            h.release(run_id, "abandoned")
            away, real = where.with_name(f".{where.name}.removing"), os.unlink

            def unlink(name, **kw):
                real(name, **kw)
                if name == b"a.txt":
                    (away / "code").rename(self.tmp / "aside")
                    (away / "code").mkdir()
            with unittest.mock.patch.object(worktrees.os, "unlink", unlink):
                self.assertEqual(worktrees.remove(h, run_id, self.env)[0], "kept")
            self.assertTrue((away / "code").is_dir())

    def test_a_directory_that_changes_when_it_is_opened(self):
        """It was as it should be a moment before. What it is then is not what it was made as."""
        for which, inside in ((b"code", "code/a.txt"), (b".git", ".git/HEAD")):
            with self.subTest(which), self.working() as (h, run_id, where):
                h.release(run_id, "abandoned")
                away, real = where.with_name(f".{where.name}.removing"), os.open

                def open_(name, *a, **kw):
                    if name == which and "dir_fd" in kw:
                        attribute(away / os.fsdecode(which))
                    return real(name, *a, **kw)
                with unittest.mock.patch.object(worktrees.os, "open", open_):
                    self.assertEqual(worktrees.remove(h, run_id, self.env)[0], "kept")
                self.assertTrue((away / inside).exists())

    def test_the_name_of_a_link_in_its_repository(self):
        with self.working() as (h, run_id, where):
            (where / ".git" / "mine.secret").symlink_to(self.tmp / "elsewhere")
            h.release(run_id, "abandoned")
            said, why = worktrees.remove(h, run_id, self.env)
            self.assertEqual((said, "mine." in why, "its .git" in why), ("kept", False, True))

    def test_a_directory_that_changes_while_it_is_emptied(self):
        """An attribute, or who may read it. It was as it should be when its turn came, and what was in it is gone. It stays."""
        for which, change in (("code", attribute), ("code", lambda p: p.chmod(0o700)), ("", attribute), ("", lambda p: p.chmod(0o755))):
            with self.subTest(which), self.working() as (h, run_id, where):
                h.release(run_id, "abandoned")
                away, real, done = where.with_name(f".{where.name}.removing"), os.unlink, []

                def unlink(name, **kw):
                    real(name, **kw)
                    if name == (b"a.txt" if which else b"run.sh"):
                        change(away / which)
                        done.append(1)
                with unittest.mock.patch.object(worktrees.os, "unlink", unlink):
                    said, why = worktrees.remove(h, run_id, self.env)
                self.assertEqual((said, "is for a person" in why, done, (away / which).is_dir()), ("kept", True, [1], True))

    def test_what_gets_its_name_while_it_is_looked_at(self):
        with self.working() as (h, run_id, where):
            h.release(run_id, "abandoned")
            away, real = where.with_name(f".{where.name}.removing"), worktrees._changed

            def look(*a):
                out = real(*a)
                away.rename(self.tmp / "aside")
                away.mkdir()
                return out
            with unittest.mock.patch.object(worktrees, "_changed", look), self.nothing():
                self.assertIn("was replaced", worktrees.remove(h, run_id, self.env)[1])
            self.assertEqual((away.exists(), where.exists(), (self.tmp / "aside/code/a.txt").exists()), (True, False, True))

    def test_one_that_was_never_given_to_its_run(self):
        """It had its name, the process died before that was written down, and the run was given up."""
        with self.working(made=False) as (h, run_id, where):
            with unittest.mock.patch.object(worktrees, "_say", lambda *a, real=worktrees._say: self.stop(a) if a[2] == "ready" else real(*a)), self.assertRaises(OSError):
                worktrees.create(h, run_id, self.env)
            h.release(run_id, "abandoned")
            (where / "mine.txt").write_text("mine\n")
            self.assertEqual(worktrees.remove(h, run_id, self.env)[0], "kept")
            (where / "mine.txt").unlink()
            where.rename(where.with_name(f".{where.name}.removing"))  # and it died once more
            self.assertEqual((worktrees.remove(h, run_id, self.env)[0], os.listdir(where.parent)), ("removed", []))

    def test_one_that_is_gone_or_there_twice(self):
        with self.working() as (h, run_id, where):
            h.release(run_id, "abandoned")
            where.rename(self.tmp / "aside")
            with self.refused("Greenlight did not remove it", worktrees.WorktreeError):
                worktrees.remove(h, run_id, self.env)
            (self.tmp / "aside").rename(where)
            shutil.copytree(where, where.with_name(f".{where.name}.removing"), symlinks=True)
            with self.nothing_moves(where.parent), self.refused("is there twice", worktrees.WorktreeError):
                worktrees.remove(h, run_id, self.env)

    def test_an_interruption_anywhere(self):
        """AC6, AC8: killed before and after each step. Then it is removed, and one that has something in it is found again with all of it."""
        def steps(n, mine):
            count = [0]

            def step(real):
                def call(*a, **kw):
                    count[0] += 1
                    if count[0] == n:
                        os.kill(os.getpid(), signal.SIGKILL)
                    out = real(*a, **kw)
                    count[0] += 1
                    if count[0] == n:
                        os.kill(os.getpid(), signal.SIGKILL)
                    return out
                return call

            def work():
                with unittest.mock.patch.object(worktrees, "_move", step(worktrees._move)), unittest.mock.patch.object(worktrees, "_say", step(worktrees._say)), \
                        unittest.mock.patch.object(worktrees, "_delete", lambda fd, name, known, at=b"", real=worktrees._delete: (step(real) if at == b"" and name in (b"code", b".git") else real)(fd, name, known, at)), self.at("web") as h:
                    worktrees.remove(h, self.run_id, self.env)
                return count[0]
            pid, said = self.process(work)
            self.end(pid)
            return said
        for mine, points in ((False, range(1, 11)), (True, range(1, 5))):
            for n in points:
                with self.subTest(n, mine=mine):
                    with self.working() as (h, self.run_id, where):
                        if mine:
                            (where / "mine.txt").write_text("mine\n")
                        before = self.files(where)
                        h.release(self.run_id, "abandoned")
                    self.assertIsNone(steps(n, mine))
                    with self.at("web") as h:
                        said = worktrees.remove(h, self.run_id, self.env)[0]
                    if not mine and said == "kept":  # some of it was deleted: what is left is for a person
                        self.assertEqual((self.events(self.run_id), n in range(5, 9)), (["building", "ready", "removing"], True))
                        shutil.rmtree(where.with_name(f".{where.name}.removing"))
                    elif mine:
                        self.assertEqual((said, self.files(where), self.events(self.run_id)), ("kept", before, ["building", "ready"]))
                        shutil.rmtree(where)
                    else:
                        self.assertEqual(said, "removed")
                        self.assertEqual((os.listdir(where.parent), self.events(self.run_id)), ([], ["building", "ready", "removing", "removed"]))


class Record(Repositories):
    def test_what_happened_to_a_worktree_is_only_added(self):
        with self.working() as (h, run_id, _):
            pass
        for change in ("UPDATE worktree_events SET status = 'removed'", "DELETE FROM worktree_events", "INSERT OR REPLACE INTO worktree_events SELECT * FROM worktree_events"):
            with self.subTest(change), self.nothing(), self.assertRaisesRegex(registry.sqlite3.IntegrityError, "append-only"):
                self.sql(change)
        with self.nothing(), self.assertRaises(registry.sqlite3.IntegrityError):  # of a run of another project
            self.sql("PRAGMA foreign_keys = ON")
            with contextlib.closing(registry.sqlite3.connect(self.db)) as c:
                c.execute("PRAGMA foreign_keys = ON")
                c.execute("INSERT INTO worktree_events VALUES (NULL, ?, ?, 'removed', 'x', 'x')", (run_id, self.ids["api"]))


if __name__ == "__main__":
    unittest.main()
