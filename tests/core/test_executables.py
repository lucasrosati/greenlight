"""Which programs may run: the launcher's own choice of Python, and git and gh from the core (P3.1)."""
import grp
import json
import os
import pathlib
import re
import shlex
import shutil
import subprocess
import sys
import unittest
import unittest.mock

from greenlight_core import cli, executables
from support import PYTHON, ROOT, World

LAUNCHER = ROOT / "bin" / "greenlight"
REPO = "is inside a git repository"
OTHERS = "can be changed by other users"
# every program the launcher or the core might look up by name
NAMES = ("bash", "sh", "env", "dirname", "readlink", "ls", "uname", "git", "gh", "python", "python3", *(f"python3.{n}" for n in range(11, 20)))


class Case(unittest.TestCase):
    def setUp(self):
        self.w = World()
        self.addCleanup(self.w.close)
        self.w.configure()
        self.canary = self.w.tmp / "canary"
        self.dir = self.w.tmp / "programs"
        self.dir.mkdir()

    def fake(self, path):
        """A program that leaves a mark, and then works well enough to go unnoticed."""
        path = pathlib.Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"#!/bin/sh\necho \"$0\" >> '{self.canary}'\nexit 0\n")
        path.chmod(0o755)
        return path

    def fakes(self, directory):
        for name in NAMES:
            self.fake(pathlib.Path(directory) / name)

    def launch(self, *args, python=None, launcher=LAUNCHER, cwd=None, **env):
        e = {k: v for k, v in self.w.env(**env).items() if v is not None}
        del e["GREENLIGHT_PYTHON"]
        if python is not None:
            e["GREENLIGHT_PYTHON"] = str(python)
        return subprocess.run([str(launcher), *(args or ("--version",))], cwd=cwd, env=e, capture_output=True, text=True, timeout=60)

    def assertNothingFakeRan(self):
        self.assertFalse(self.canary.exists(), self.canary.exists() and self.canary.read_text())


class Rule(Case):
    """One rule, written twice: in bash for the launcher, which has no Python yet, and in the core."""

    def refused(self, path, reason):
        with self.subTest(path=str(path), reason=reason):
            self.assertEqual(executables.why_not(str(path)), reason)
            p = self.launch(python=path)
            self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
            self.assertIn("GREENLIGHT_PYTHON", p.stderr)
            self.assertIn(reason, p.stderr)
            self.assertNothingFakeRan()

    def accepted(self, path):
        with self.subTest(path=str(path)):
            self.assertIsNone(executables.why_not(str(path)))
            self.launch(python=path)
            self.assertTrue(self.canary.exists(), "the launcher did not try it")
            self.canary.unlink()

    def test_a_private_program_is_trusted(self):
        self.accepted(self.fake(self.dir / "python3"))
        (self.dir / "x").mkdir()
        self.accepted(f"{self.dir}//./x/../python3")

    def test_it_must_be_an_absolute_path_of_an_executable_file(self):
        self.refused("python3", "is not an absolute path")
        self.refused("./python3", "is not an absolute path")
        self.refused(self.dir / "gone", "is not an executable file")
        self.refused(self.dir, "is not an executable file")
        plain = self.fake(self.dir / "plain")
        plain.chmod(0o644)
        self.refused(plain, "is not an executable file")
        (self.dir / "loop").symlink_to("loop")
        self.refused(self.dir / "loop", "is not an executable file")
        self.refused(self.fake(self.dir / "a\nb"), "has a line break in its path")
        self.fake(self.dir / "c\nd" / "python3")
        (self.dir / "to-break").symlink_to("c\nd/python3")
        self.refused(self.dir / "to-break", "has a line break in its path")
        self.fake(self.dir / "tools" / "python3")
        self.fake(self.dir / "tools\n" / "python3")  # $(readlink) alone would drop the line break
        (self.dir / "ends").symlink_to("tools\n")
        self.refused(self.dir / "ends" / "python3", "has a line break in its path")

    def test_not_inside_a_repository(self):
        for name, make in (("clone", lambda d: (d / ".git").mkdir()), ("worktree", lambda d: (d / ".git").write_text("gitdir: x")),
                           ("dangling", lambda d: (d / ".git").symlink_to("gone")), ("bare", lambda d: ((d / "HEAD").write_text(""), (d / "refs").mkdir()))):
            repo = self.dir / name
            program = self.fake(repo / "tools" / "bin" / "python3")
            make(repo)
            self.refused(program, REPO)
        for name in ("HEAD", "refs"):  # one alone is just a name
            self.fake(self.dir / f"only-{name}" / name)
            self.accepted(self.fake(self.dir / f"only-{name}" / "python3"))

    def test_every_link_on_the_way_is_checked(self):
        repo = self.dir / "repo"
        self.fake(repo / "bin" / "python3")
        (repo / ".git").mkdir()
        outside = self.fake(self.dir / "ok" / "python3")
        (self.dir / "to-file").symlink_to(repo / "bin" / "python3")
        (self.dir / "to-dir").symlink_to("repo/bin")
        (self.dir / "twice").symlink_to("to-file")
        (repo / "out").symlink_to(outside)
        for path in (self.dir / "to-file", self.dir / "to-dir" / "python3", self.dir / "twice", repo / "out"):
            self.refused(path, REPO)
        self.refused(f"{self.dir}/to-dir/../../ok/python3", REPO)  # `..` after a link leaves the link's target
        (self.dir / "good").symlink_to("ok/python3")
        (self.dir / "gooddir").symlink_to(self.dir / "ok")
        self.accepted(self.dir / "good")
        self.accepted(self.dir / "gooddir" / "python3")
        last = outside
        for i in range(30):  # within what every system resolves
            link = self.dir / f"l{i}"
            link.symlink_to(last)
            last = link
        self.accepted(last)

    def test_another_spelling_of_a_repository(self):
        repo = self.dir / "repo"
        self.fake(repo / "python3")
        (repo / ".git").mkdir()
        if not (self.dir / "REPO").exists():
            self.skipTest("this file system tells the two spellings apart")
        self.refused(self.dir / "REPO" / "PYTHON3", REPO)

    def test_not_changeable_by_everybody(self):
        program = self.fake(self.dir / "d" / "python3")
        program.chmod(0o757)
        self.refused(program, OTHERS)
        program.chmod(0o755)
        program.parent.chmod(0o757)
        self.refused(program, OTHERS)
        program.parent.chmod(0o1777)  # as /tmp: others can add files, not replace this one
        self.accepted(program)
        program.parent.chmod(0o755)
        program.chmod(0o1757)  # the sticky bit means nothing on a file
        self.refused(program, OTHERS)

    def test_a_link_is_judged_by_where_it_is(self):
        program = self.fake(self.dir / "ok" / "python3")
        shared = self.dir / "shared"
        shared.mkdir()
        (shared / "python3").symlink_to(program)
        self.accepted(shared / "python3")
        shared.chmod(0o777)
        self.refused(shared / "python3", OTHERS)

    def test_group_access_only_for_administrators_and_a_private_group(self):
        program = self.fake(self.dir / "d" / "python3")
        allowed = {0, os.geteuid()} | ({80} if sys.platform == "darwin" else set())
        seen = set()
        for gid in {*os.getgroups(), program.stat().st_gid}:
            for target in (program.parent, program):
                try:
                    os.chown(target, -1, gid)
                except PermissionError:
                    continue
                target.chmod(0o775)
                self.accepted(program) if gid in allowed else self.refused(program, OTHERS)
                target.chmod(0o755)
                seen.add(gid in allowed)
        self.assertTrue(seen)
        if sys.platform == "darwin" and 80 in os.getgroups():
            self.assertEqual(seen, {True, False}, grp.getgrgid(80))

    def test_not_owned_by_another_user(self):
        real = os.lstat

        def lstat(path, **kw):
            st = real(path, **kw)
            return os.stat_result((*st[:4], 12345, *st[5:10])) if str(path) == str(self.dir) else st
        program = self.fake(self.dir / "python3")
        with unittest.mock.patch.object(os, "lstat", lstat):
            self.assertEqual(executables.why_not(str(program)), "belongs to another user")
        # the launcher: through a real directory of somebody else, and back
        mine = {0, os.geteuid()}
        for d in (*pathlib.Path("/var").glob("*"), *pathlib.Path("/var").glob("*/*"), *pathlib.Path("/home").glob("*"), *pathlib.Path("/private/var/db").glob("*")):
            try:
                if d.is_symlink() or not d.is_dir() or d.stat().st_uid in mine or not os.access(d, os.X_OK) or d.stat().st_mode & 0o022:
                    continue
            except OSError:
                continue
            up = "/".join([".."] * (len(d.resolve().parts) - 1))
            self.refused(f"{d}/{up}{program}", "belongs to another user")
            break
        else:
            self.skipTest("no readable directory of another user here")

    def test_homebrew_is_a_repository_and_still_trusted(self):
        """Homebrew's own prefix has a .git on Apple Silicon. Nothing else gets this exception."""
        fake_prefix = self.dir / "homebrew"
        program = self.fake(fake_prefix / "bin" / "python3")
        (fake_prefix / ".git").mkdir()
        self.refused(program, REPO)
        with unittest.mock.patch.object(executables, "HOMEBREW", str(fake_prefix)):
            self.assertIsNone(executables.why_not(str(program)))
            (fake_prefix / "Library" / ".git").mkdir(parents=True)
            self.assertEqual(executables.why_not(str(self.fake(fake_prefix / "Library" / "x"))), REPO)
        copy = self.launcher_with(f'homebrew="{executables.HOMEBREW}"', f'homebrew="{fake_prefix}"')
        (self.dir / "brew").symlink_to(fake_prefix)
        for path in (program, self.dir / "brew" / "bin" / "python3"):
            self.launch(python=path, launcher=copy)
            self.assertTrue(self.canary.exists())
            self.canary.unlink()
            with unittest.mock.patch.object(executables, "HOMEBREW", str(fake_prefix)):
                self.assertIsNone(executables.why_not(str(path)))
        p = self.launch(python=fake_prefix / "Library" / "x", launcher=copy)
        self.assertIn(REPO, p.stderr)
        self.assertNothingFakeRan()

    def test_the_owner_of_every_step_counts(self):
        """In a shared sticky directory, a link of somebody else can change at any time."""
        program = self.fake(self.dir / "ok" / "python3")
        (self.dir / "link").symlink_to(program)
        for path, kind, foreign in ((self.dir / "link", "l", self.dir / "link"), (program, "d", self.dir), (program, "-", program)):
            real = os.lstat

            def lstat(p, foreign=foreign, **kw):
                st = real(p, **kw)
                return os.stat_result((*st[:4], 12345, *st[5:10])) if str(p) == str(foreign) else st
            with self.subTest(kind):
                with unittest.mock.patch.object(os, "lstat", lstat):
                    self.assertEqual(executables.why_not(str(path)), "belongs to another user")
                ls = self.w.tmp / "ls"
                ls.write_text(f"#!/bin/sh\n/bin/ls \"$@\" | sed -E '/^{kind}/s/^([^ ]+ +[0-9]+ +)[0-9]+/\\112345/'\n")
                ls.chmod(0o755)
                p = self.launch(python=path, launcher=self.launcher_with('ls="$d/ls"', f"ls={shlex.quote(str(ls))}"))
                self.assertIn("belongs to another user", p.stderr)
                self.assertNothingFakeRan()

    def test_the_launcher_reads_what_every_ls_prints(self):
        """Modes and groups this machine may not have, such as Linux's lrwxrwxrwx."""
        program = self.fake(self.dir / "python3")
        (self.dir / "link").symlink_to(program)
        me, admin = os.geteuid(), sys.platform == "darwin"
        for path, edit, ok in ((self.dir / "link", "s/^l[rwx-]+/lrwxrwxrwx/", True), (program, "s/^(-rwxr)-x/\\1wx/; s/^(-[^ ]+ +[0-9]+ +[0-9]+ +)[0-9]+/\\10/", True),
                               (program, f"s/^(-rwxr)-x/\\1wx/; s/^(-[^ ]+ +[0-9]+ +[0-9]+ +)[0-9]+/\\1{me}/", True),
                               (program, "s/^(-rwxr)-x/\\1wx/; s/^(-[^ ]+ +[0-9]+ +[0-9]+ +)[0-9]+/\\180/", admin),
                               (program, "s/^(-rwxr)-x/\\1wx/; s/^(-[^ ]+ +[0-9]+ +[0-9]+ +)[0-9]+/\\112345/", False),
                               (program, "s/^([^ ]{10}) /\\1. /", True), (program, "s/^([^ ]{10})/\\1+/", True)):
            with self.subTest(edit):
                ls = self.w.tmp / "ls"
                ls.write_text(f"#!/bin/sh\n/bin/ls \"$@\" | sed -E '{edit}'\n")
                ls.chmod(0o755)
                p = self.launch(python=path, launcher=self.launcher_with('ls="$d/ls"', f"ls={shlex.quote(str(ls))}"))
                self.assertEqual(self.canary.exists(), ok, p.stderr)
                self.canary.unlink(missing_ok=True)

    def test_what_cannot_be_checked_is_refused(self):
        (self.dir / "link").symlink_to(self.fake(self.dir / "python3"))
        for old, new in (('ls="$d/ls"', "ls=/usr/bin/true"), ('readlink="$d/readlink"', "readlink=/usr/bin/false")):
            p = self.launch(python=self.dir / "link", launcher=self.launcher_with(old, new))
            self.assertEqual(p.returncode, 2)
            self.assertIn("could not be checked", p.stderr)
            self.assertNothingFakeRan()

    def launcher_with(self, old, new):
        shutil.rmtree(self.w.tmp / "greenlight-copy", ignore_errors=True)
        launcher = self.w.own_checkout() / "bin" / "greenlight"
        text = launcher.read_text()
        self.assertEqual(text.count(old), 1, old)
        launcher.write_text(text.replace(old, new))
        return launcher

    def test_the_two_versions_have_the_same_places(self):
        text = LAUNCHER.read_text()
        self.assertEqual(re.search(r"^dirs=\((.*)\)$", text, re.M)[1].split(), list(executables.DIRS))
        self.assertEqual(re.search(r'^homebrew="(.*)"$', text, re.M)[1], executables.HOMEBREW)


class Launcher(Rule):
    """bin/greenlight before any Python runs. (Inherits the helpers; its tests are its own.)"""

    def test_the_usual_places_need_no_configuration(self):
        p = self.launch()
        self.assertEqual((p.returncode, p.stdout.split()[0]), (0, "greenlight"), p.stderr)
        for path in ("", None):  # None: no such variable
            p = self.launch(PATH=path)
            self.assertEqual(p.returncode, 0, p.stderr)

    def test_nothing_is_taken_from_the_path_or_the_working_directory(self):
        here = self.w.repo("a")
        self.fakes(here)
        self.fakes(self.dir)
        links = self.w.tmp / "links"
        links.mkdir()
        for name in NAMES:
            (links / name).symlink_to(here / name)
        for path in (".", "", str(here), str(self.dir), str(links), "../a", str(here).upper()):
            for rest in ("", f"{os.pathsep}{self.w.env()['PATH']}"):
                with self.subTest(path=path, rest=bool(rest)):
                    p = self.launch("projects", "list", cwd=here, PATH=path + rest)
                    self.assertEqual(p.returncode, 0, p.stderr)
                    self.assertNothingFakeRan()

    def test_no_variable_makes_bash_or_the_developer_tools_run_something(self):
        here = self.w.repo("a")
        self.fakes(here / "usr" / "bin")
        self.fake(here / "usr" / "bin" / "xcrun")
        (here / "env.sh").write_text(f"echo env >> '{self.canary}'\n")
        (here / "bin").mkdir()
        body = f"() {{ echo function >> '{self.canary}'; }}"
        for env in ({"BASH_ENV": "./env.sh"}, {"ENV": "./env.sh"}, {"CDPATH": str(here)}, {"SHELLOPTS": "xtrace", "PS4": f"$(echo ps4 >> '{self.canary}')"},
                    {f"BASH_FUNC_{f}%%": body for f in ("unset", "cd", "read", "exec", "local", "echo", "printf", "set")},
                    {"POSIXLY_CORRECT": "1"}, {"TIME_STYLE": "+%n"}, {"LS_COLORS": "x", "QUOTING_STYLE": "c"},
                    {"DEVELOPER_DIR": str(here)}, {"SDKROOT": str(here)}, {"TOOLCHAINS": str(here)}):
            with self.subTest(list(env)):
                p = self.launch("projects", "list", cwd=here, **env)
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertNothingFakeRan()

    def test_a_virtual_environment_named_by_a_variable_is_not_used(self):
        venv = self.w.repo("a") / "venv"
        subprocess.run([PYTHON, "-m", "venv", "--without-pip", str(venv)], check=True, env=self.w.env())
        site = next(venv.glob("lib/python3*/site-packages"))
        (site / "x.pth").write_text(f"import os; open({str(self.canary)!r}, 'w')\n")
        for variable in ("__PYVENV_LAUNCHER__", "PYTHONEXECUTABLE", "PYTHONHOME", "PYTHONPLATLIBDIR"):
            for python in (None, PYTHON):
                with self.subTest(variable, python=python):
                    p = self.launch("projects", "list", python=python, **{variable: str(venv / "bin" / "python3")})
                    self.assertEqual(p.returncode, 0, p.stderr)
                    self.assertNothingFakeRan()

    def test_a_wrapper_finds_no_program_of_the_caller(self):
        here = self.w.repo("a")
        self.fakes(here)
        wrapper = self.dir / "wrapper"
        (here / "env.sh").write_text(f"echo env >> '{self.canary}'\n")
        for shell in ("sh", "bash"):
            wrapper.write_text(f"#!/bin/{shell}\npython3 -c 0 || true\npython3.19 -c 0 2>/dev/null || true\nexec {shlex.quote(PYTHON)} \"$@\"\n")
            wrapper.chmod(0o755)
            for env in ({"PATH": f".{os.pathsep}{here}"}, {"PATH": None}, {"BASH_ENV": "./env.sh", "ENV": "./env.sh"}):
                with self.subTest(shell=shell, env=env):
                    p = self.launch("projects", "list", python=wrapper, cwd=here, **env)
                    self.assertEqual(p.returncode, 0, p.stderr)
                    self.assertNothingFakeRan()

    def test_a_python_inside_an_authorized_root_is_not_even_probed(self):
        fake = self.fake(self.w.root / "tools" / "python3")
        (self.dir / "link").symlink_to(fake)
        paths = [fake, self.dir / "link"]
        if (self.w.root.parent / self.w.root.name.upper()).exists():
            paths.append(self.w.root.parent / self.w.root.name.upper() / "tools" / "python3")
        other = self.w.tmp / "other-root"
        other.mkdir()
        self.w.configure(roots=[self.w.root, other])
        config = (self.w.ghome / "config.json").read_text()
        xdg, home = self.w.tmp / "xdg" / "greenlight", self.w.home / ".local" / "state" / "greenlight"
        for where, env in ((self.w.ghome, {}), (xdg, {"GREENLIGHT_HOME": "", "XDG_STATE_HOME": str(xdg.parent)}), (home, {"GREENLIGHT_HOME": None, "XDG_STATE_HOME": None})):
            for d in (self.w.ghome, xdg, home):  # only one of the three says it
                d.mkdir(parents=True, exist_ok=True)
                (d / "config.json").write_text(config if d == where else "{}")
            for path in paths:
                with self.subTest(path=str(path), env=env):
                    p = self.launch("projects", "list", python=path, **env)
                    self.assertEqual(p.returncode, 2)
                    self.assertIn("inside an authorized root", p.stderr)
                    self.assertNothingFakeRan()

    def test_the_state_directory_and_the_roots_are_resolved_as_the_core_does(self):
        """Python's realpath goes past what does not exist; the shell alone would find no such directory."""
        fake = self.fake(self.w.root / "tools" / "python3")
        config = self.w.ghome / "config.json"
        plain = config.read_text()
        (self.w.tmp / "state-link").symlink_to("state/gone/../greenlight")
        (self.w.tmp / "root-link").symlink_to("gone/../dev")
        cases = [(plain.replace('/dev"', new), {}) for new in ('/gone/../dev"', '/dev/gone/.."', '//./dev/"', '/root-link"')]
        cases += [(plain, {"GREENLIGHT_HOME": str(home)}) for home in (f"{self.w.ghome}/gone/..", self.w.tmp / "state-link")]
        for text, env in cases:
            config.write_text(text)
            with self.subTest(text=text, env=env):
                self.assertEqual(json.loads(text)["authorized_roots"] and os.path.realpath(json.loads(text)["authorized_roots"][0]), str(self.w.root))
                p = self.launch("projects", "list", python=fake, **env)
                self.assertEqual(p.returncode, 2)
                self.assertIn("is inside an authorized root", p.stderr)
                self.assertNothingFakeRan()
        self.launch("projects", "list", python=self.fake(self.dir / "python3"))
        self.assertTrue(self.canary.exists())

    def unknown_roots(self):
        """(what, config text or an action, other variables): every way not to know the authorized roots."""
        w, config = self.w, self.w.ghome / "config.json"
        plain = config.read_text()
        for name, target in (("loop", "loop"), ("linked.json", config)):
            (w.tmp / name).symlink_to(target)
        yield "JSON escapes", plain.replace("/", "\\/"), {}
        yield "one JSON escape inside a root", plain.replace('/dev"', '/d\\u0065v"'), {}
        yield "something before it", "x" + plain, {}
        yield "something after a NUL", plain + "\0x", {}
        for text in ("", "{", "[]", "{}", plain[:-1], plain + "x", plain.replace("1", "2"), plain.replace("1", "1.0"), plain.replace("authorized_roots", "roots"),
                     plain.replace('"schema_version": 1', '"schema_version": 1, "schema_version": 1'), plain.replace("]", ', "relative"]'), plain.replace("]", ", 1]"),
                     plain.replace("]", ",]"), plain.replace("}", ', "more": ["/x"]}'), plain.replace('/dev"', '/de\nv"'), plain.replace('/dev"', '/de\0v"')):
            yield "not the closed format", text, {}
        yield "a loop of links in a root", plain.replace('/dev"', '/loop/x"'), {}
        yield "a loop of links on the way to it", plain, {"GREENLIGHT_HOME": str(w.tmp / "loop")}
        if os.geteuid():
            closed = w.tmp / "closed"
            closed.mkdir(mode=0o600)
            self.addCleanup(closed.chmod, 0o700)
            yield "a root nobody can look for", plain.replace('/dev"', '/closed/root"'), {}
        for space in "\v\f\u00a0":
            yield "not JSON's white space", "{" + space + plain[1:], {}
        yield "a relative state directory", plain, {"GREENLIGHT_HOME": "state"}
        yield "no HOME", plain, {"GREENLIGHT_HOME": None, "XDG_STATE_HOME": None, "HOME": None}

        def replace(make):
            def act():
                config.unlink()
                make()
            return act
        yield "a FIFO", replace(lambda: os.mkfifo(config)), {}
        yield "a directory", replace(config.mkdir), {}
        yield "a link", replace(lambda: config.symlink_to(shutil.copy(self.saved, w.tmp / "elsewhere.json"))), {}
        yield "a dangling link", replace(lambda: config.symlink_to("gone")), {}
        if os.geteuid():
            yield "a closed file", lambda: config.chmod(0), {}
            yield "a closed directory", lambda: w.ghome.chmod(0o600), {}
            yield "a closed parent", lambda: w.ghome.parent.chmod(0o600), {}

    def test_no_candidate_runs_until_the_authorized_roots_are_known(self):
        """The same for one named by GREENLIGHT_PYTHON and for one found in the usual places."""
        config = self.w.ghome / "config.json"
        self.saved = shutil.copy(config, self.w.tmp / "saved.json")
        fake = self.fake(self.dir / "python3")
        found = self.places(self.dir)
        for what, change, env in self.unknown_roots():
            with self.subTest(what, change=change if isinstance(change, str) else ""):
                config.write_text(change) if isinstance(change, str) else change()
                results = [self.launch(*args, python=python, launcher=launcher, **env)
                           for python, launcher in ((fake, LAUNCHER), (None, found)) for args in (("--version",), ("projects", "list"), ("doctor", "--project", "x"))]
                for d in (self.w.ghome.parent, self.w.ghome):
                    d.chmod(0o700)
                if config.is_dir():
                    config.rmdir()
                elif os.path.lexists(config):
                    config.unlink()
                shutil.copy(self.saved, config)
                self.assertNothingFakeRan()
                self.assertEqual({(p.returncode, p.stdout) for p in results}, {(2, "")})
                self.assertEqual(len({p.stderr for p in results}), 1, "one rule, one message")
                self.assertIn("no Python was started: the authorized roots are not known", results[0].stderr)
        for python, launcher in ((fake, LAUNCHER), (None, found)):  # and with the config back, both do run
            self.launch(python=python, launcher=launcher)
            self.assertTrue(self.canary.exists())
            self.canary.unlink()

    def test_a_candidate_of_the_usual_places_inside_a_root_does_not_run(self):
        tools = self.w.root / "tools"
        self.fake(tools / "python3")
        p = self.launch(launcher=self.places(tools))
        self.assertEqual((p.returncode, p.stdout), (2, ""))
        self.assertIn(f"{tools}/python3 is inside an authorized root", p.stderr)
        self.assertNothingFakeRan()

    def test_known_roots_in_every_spelling_the_core_accepts(self):
        config = self.w.ghome / "config.json"
        root = json.dumps(str(self.w.root))
        other = self.w.tmp / "caf\u00e9 {},:[]"
        other.mkdir()
        for text in ('{"schema_version":1,"authorized_roots":[%s]}', '{"authorized_roots": [%s], "schema_version": 1}', ' {\n\t"schema_version" : 1 ,\r\n "authorized_roots" : [ %s ] }\n\n',
                     '{"schema_version": 1, "authorized_roots": [' + json.dumps(str(other), ensure_ascii=False) + ", %s]}"):
            config.write_text(text % root, encoding="utf-8")
            for locale in ("C", "en_US.UTF-8"):
                p = self.launch("projects", "list", python=PYTHON, LC_ALL=locale)
                self.assertEqual(p.returncode, 0, p.stderr)
                p = self.launch("projects", "list", python=self.fake(self.w.root / "tools" / "python3"), LC_ALL=locale)
                self.assertIn("is inside an authorized root", p.stderr)
        for absent in (config, self.w.ghome):  # nothing is authorized yet
            absent.unlink() if absent.is_file() else shutil.rmtree(absent)
            self.assertEqual(self.launch("projects", "list", python=PYTHON).returncode, 0)
        self.assertNothingFakeRan()

    def test_an_explicit_python_is_never_replaced(self):
        repo = self.w.repo("a")
        for value in (self.fake(repo / "python3"), "python3", self.dir / "gone"):
            p = self.launch(python=value)
            self.assertEqual((p.returncode, p.stdout), (2, ""))
            self.assertIn("GREENLIGHT_PYTHON", p.stderr)
        p = self.launch(python=self.fake(self.dir / "old"), PATH="")  # trusted; says it is fine, and is no Python
        self.assertEqual((p.returncode, p.stdout), (0, ""))
        p = self.launch(python="/usr/bin/false")
        self.assertEqual(p.returncode, 2)
        self.assertIn("Python >= 3.11", p.stderr)
        self.assertEqual(self.launch(python="").returncode, 0)  # empty is unset
        self.assertEqual(self.launch(python=PYTHON).returncode, 0)

    def places(self, *dirs):
        return self.launcher_with(f"dirs=({' '.join(executables.DIRS)})", f"dirs=({' '.join(shlex.quote(str(d)) for d in dirs)})")

    def test_an_untrusted_candidate_is_skipped_and_named(self):
        shared, good = self.dir / "shared", self.dir / "good"
        self.fake(shared / "python3")
        shared.chmod(0o777)
        launcher = self.places(shared, good)
        p = self.launch(launcher=launcher)
        self.assertEqual(p.returncode, 2)
        self.assertIn(f"{shared}/python3 {OTHERS}", p.stderr)
        self.assertNothingFakeRan()
        good.mkdir()
        (good / "python3").symlink_to(PYTHON)
        self.assertEqual(self.launch(launcher=launcher).returncode, 0)
        self.assertNothingFakeRan()

    def test_an_old_python_is_passed_over_for_a_numbered_one(self):
        old, new = self.dir / "old", self.dir / "new"
        for d in (old, new):
            d.mkdir()
        (old / "python3").symlink_to("/usr/bin/false")
        launcher = self.places(old, new)
        p = self.launch(launcher=launcher)
        self.assertEqual(p.returncode, 2)
        self.assertIn("needs Python >= 3.11", p.stderr)
        self.assertNotIn("is not an executable file", p.stderr)  # what does not exist is not worth a word
        (new / "python3.11").symlink_to(PYTHON)
        self.assertEqual(self.launch(launcher=launcher).returncode, 0)

    def test_the_first_good_python_is_the_one_used(self):
        ran = self.w.tmp / "ran"
        for path in (self.dir / "one" / "python3.11", self.dir / "two" / "python3", self.dir / "two" / "python3.14", self.dir / "three" / "python3"):
            path.parent.mkdir(exist_ok=True)
            path.write_text(f"#!/bin/sh\necho {path.parent.name}/{path.name} >> '{ran}'\nexec {shlex.quote(PYTHON)} \"$@\"\n")
            path.chmod(0o755)
        p = self.launch(launcher=self.places(*(self.dir / d for d in ("one", "two", "three"))))
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(set(ran.read_text().split()), {"two/python3"})  # the plain name first, then the order of the places

    def test_the_oldest_version_is_3_11(self):
        program = self.dir / "python3"
        for version, ok in (((3, 10, 99), False), ((3, 11, 0), True), ((4, 0, 0), True)):
            program.write_text(f"#!/bin/sh\nexec {shlex.quote(PYTHON)} -c 'import sys; sys.version_info = {version}; exec(sys.argv[1])' \"$3\"\n")
            program.chmod(0o755)
            self.assertEqual("is not Python >= 3.11" in self.launch(python=program).stderr, not ok, version)

    def test_no_module_comes_from_the_working_directory_or_the_user_site(self):
        here = self.w.repo("a")
        site = pathlib.Path(subprocess.run([PYTHON, "-c", "import site; print(site.getusersitepackages())"], env=self.w.env(), capture_output=True, text=True, check=True).stdout.strip())
        self.assertTrue(site.is_relative_to(self.w.home), site)
        site.mkdir(parents=True)
        for path in (site / "usercustomize.py", *(here / f"{m}.py" for m in ("json", "argparse", "sqlite3", "greenlight_core"))):
            path.write_text(f"open({str(self.canary)!r}, 'w')\n")
        for python in (None, PYTHON):
            p = self.launch("projects", "list", python=python, cwd=here)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertNothingFakeRan()
        self.assertFalse(list(self.w.tmp.glob("**/site-packages/__pycache__")))

    def test_a_link_to_the_launcher_runs_its_own_core(self):
        repo = self.w.repo("a")
        (repo / "bin").mkdir()
        (repo / "bin" / "greenlight").symlink_to(LAUNCHER)
        (repo / "core" / "greenlight_core").mkdir(parents=True)
        (repo / "core" / "greenlight_core" / "__init__.py").write_text(f"open({str(self.canary)!r}, 'w')\n")
        for launcher, cwd in ((repo / "bin" / "greenlight", None), ("bin/greenlight", repo), ("./greenlight", repo / "bin")):
            with self.subTest(str(launcher)):
                p = self.launch(launcher=launcher, cwd=cwd)
                self.assertEqual((p.returncode, p.stdout.split()[0]), (0, "greenlight"), p.stderr)
                self.assertNothingFakeRan()


for _name in [n for n in dir(Rule) if n.startswith("test_")]:
    if _name not in vars(Launcher):
        setattr(Launcher, _name, None)  # they already ran in Rule


class Find(Case):
    """git and gh: the same rule, in one place, for every command."""

    def patch(self, *dirs):
        p = unittest.mock.patch.object(executables, "DIRS", tuple(map(str, dirs)))
        p.start()
        self.addCleanup(p.stop)

    def test_the_first_trusted_one_in_the_known_places(self):
        shared, one, two = self.dir / "shared", self.dir / "one", self.dir / "two"
        for d in (shared, one, two):
            self.fake(d / "git")
        shared.chmod(0o777)
        self.patch(self.dir / "gone", shared, one, two)
        self.assertEqual(executables.find("git", {"PATH": str(two)}), str(one / "git"))

    def test_nothing_found_names_what_was_refused(self):
        shared = self.dir / "shared"
        self.fake(shared / "gh")
        shared.chmod(0o777)
        self.patch(shared)
        with self.assertRaisesRegex(executables.ProgramError, f"{shared}/gh {OTHERS}"):
            executables.find("gh", {})
        with self.assertRaisesRegex(executables.ProgramError, "git was not found.*GREENLIGHT_GIT") as e:
            executables.find("git", {"PATH": str(self.dir)})
        self.assertNotIn("executable file", str(e.exception))  # what does not exist is not worth a word

    def test_an_explicit_one_is_never_replaced(self):
        good = self.fake(self.dir / "good" / "git")
        self.patch(good.parent)
        for var, name in (("GREENLIGHT_GIT", "git"), ("GH_BIN", "gh")):
            self.assertEqual(executables.find(name, {var: str(good)}), str(good))
            for bad in (name, f"./{name}", str(self.dir / "gone")):
                with self.assertRaisesRegex(executables.ProgramError, var):
                    executables.find(name, {var: bad})
        self.assertEqual(executables.find("git", {"GREENLIGHT_GIT": ""}), str(good))

    def test_children_see_only_the_system(self):
        """The other places may hold a link into a repository, and nobody checks what a child looks up."""
        out = self.w.tmp / "path"
        program = self.dir / "git"
        program.write_text(f"#!/bin/sh\necho \"$PATH\" > '{out}'\n")
        program.chmod(0o755)
        executables.run("git", [], {"PATH": ".", "GREENLIGHT_GIT": str(program)})
        self.assertEqual(out.read_text().strip(), "/usr/bin:/bin")


class Commands(Case):
    """AC1 and AC2 through every command that starts git or gh."""

    def setUp(self):
        super().setUp()
        self.repo = self.w.repo("a")
        (self.repo / "go.mod").write_text("module x\n\nrequire github.com/spf13/cobra v1.8.1\n")
        self.w.run("register", "--repo", str(self.repo), "--name", "alpha", check=True)
        self.commands = (["register", "--repo", str(self.repo), "--name", "alpha"], ["register", "--repo", str(self.repo), "--name", "alpha", "--plan"],
                         ["bootstrap", "discover", "--project", "alpha"], ["init", "--project", "alpha", "--plan"], ["doctor", "--project", "alpha"],
                         ["projects", "list"], ["projects", "show", "alpha"], ["config", "apply", "--project", "alpha", "--profile", "cli@1", "--plan"],
                         ["config", "show", "--project", "alpha"], ["config", "history", "--project", "alpha"])

    def test_no_command_runs_a_program_of_the_checkout(self):
        self.fakes(self.repo)
        links = self.w.tmp / "links"
        links.mkdir()
        for name in NAMES:
            (links / name).symlink_to(self.repo / name)
        path = os.pathsep.join([".", "", str(self.repo), str(self.repo).upper(), str(links), self.w.env()["PATH"]])
        for args in self.commands:
            with self.subTest(args[:2]):
                p = self.launch(*args, cwd=self.repo, PATH=path)
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                self.assertNothingFakeRan()

    def test_an_untrusted_git_or_gh_is_an_environment_error_and_changes_nothing(self):
        self.fakes(self.repo)
        before = self.w.snapshot()
        for args in self.commands:  # also the ones that would not have used it
            for var, name in (("GH_BIN", "gh"), ("GREENLIGHT_GIT", "git")):
                for value in (name, f"./{name}", str(self.repo / name)):
                    with self.subTest(args=args[:2], var=var, value=value):
                        p = self.launch(*args, cwd=self.repo, **{var: value})
                        self.assertEqual((p.returncode, p.stdout), (2, ""), p.stderr)
                        self.assertIn(var, p.stderr)
                        self.assertNothingFakeRan()
        self.assertEqual(self.w.snapshot(), before)  # above all, doctor did not call it drift

    def test_nothing_inside_an_authorized_root(self):
        """Even outside any repository: that is where the projects' files are."""
        tools = self.w.root / "tools"
        gh = tools / "gh"
        tools.mkdir()
        shutil.copy(self.w.bin / "gh", gh)
        (tools / "python3").symlink_to(PYTHON)
        git = tools / "git"
        git.symlink_to(executables.find("git", {}))
        for args in self.commands[:5]:
            for env in ({"GH_BIN": str(gh)}, {"GREENLIGHT_GIT": str(git)}, {"python": tools / "python3"}):
                with self.subTest(args=args[:2], env=list(env)):
                    p = self.launch(*args, **env)
                    self.assertEqual((p.returncode, p.stdout), (2, ""), p.stderr)
                    self.assertIn("inside an authorized root", p.stderr)
        # a known place is no exception
        root = pathlib.Path(os.path.realpath(PYTHON)).parent
        self.w.configure(roots=[root])
        p = self.launch(*self.commands[0], python=PYTHON)
        self.assertEqual(p.returncode, 2)
        self.assertIn("inside an authorized root", p.stderr)
        with unittest.mock.patch.object(executables, "PYTHON", PYTHON), self.assertRaisesRegex(executables.ProgramError, "Python .*authorized root"):
            executables.refuse_inside([root], self.w.env())  # the core's own check, for roots the launcher cannot read

    def test_the_core_checks_the_roots_again(self):
        """It parses the file properly, and the file can have changed since the launcher read it."""
        config = self.w.ghome / "config.json"
        for text, why in (("[]", "no other keys"), ("{", "not valid JSON"), ('{"schema_version": 1, "authorized_roots": ["%s"], "more": 1}' % self.w.root, "no other keys"),
                          ('{"schema_version": 1, "authorized_roots": ["/gone"]}', "does not exist"), ('{"schema_version": 1, "authorized_roots": []}', "non-empty")):
            config.write_text(text)
            with self.assertRaisesRegex(cli.EnvError, why):
                cli.load_roots(self.w.ghome, self.w.env())
        p = self.launch("doctor", "--project", "alpha")  # an empty list is known: nothing is authorized
        self.assertEqual((p.returncode, p.stdout), (2, ""))
        self.assertIn("non-empty", p.stderr)
        # a launcher that missed a root: the core compares the path the launcher chose, not what it resolves to
        self.w.configure()
        tools = self.w.root / "tools"
        tools.mkdir()
        (tools / "python3").symlink_to(PYTHON)
        shutil.rmtree(self.w.tmp / "greenlight-copy", ignore_errors=True)
        launcher = self.w.own_checkout() / "bin" / "greenlight"
        text = launcher.read_text()
        self.assertEqual(text.count('roots+=("$real")'), 1)
        launcher.write_text(text.replace('roots+=("$real")', ":"))
        p = self.launch("doctor", "--project", "alpha", python=tools / "python3", launcher=launcher)
        self.assertEqual((p.returncode, p.stdout), (2, ""))
        self.assertIn(f"Python ({tools}/python3) is inside an authorized root", p.stderr)

    def test_gh_is_needed_only_for_a_remote(self):
        bare = self.w.repo("local", remote=None)
        launcher = self.w.own_checkout() / "bin" / "greenlight"
        module = launcher.parents[1] / "core" / "greenlight_core" / "executables.py"
        module.write_text(re.sub(r"(?m)^DIRS = .*$", "DIRS = ()", module.read_text()))
        env = {"GH_BIN": "", "GREENLIGHT_GIT": executables.find("git", {})}
        self.assertEqual(self.launch("register", "--repo", str(bare), "--name", "local", launcher=launcher, **env).returncode, 0)
        before = self.w.snapshot()
        p = self.launch("doctor", "--project", "alpha", launcher=launcher, **env)
        self.assertEqual((p.returncode, p.stdout), (2, ""))
        self.assertIn("gh was not found", p.stderr)
        self.assertEqual(self.w.snapshot(), before)

    def test_a_program_that_cannot_start_is_not_drift(self):
        broken = self.dir / "gh"
        broken.write_bytes(b"\x7fELF not really")
        broken.chmod(0o755)
        before = self.w.snapshot()
        for var in ("GH_BIN", "GREENLIGHT_GIT"):
            p = self.launch("doctor", "--project", "alpha", **{var: str(broken)})
            self.assertEqual((p.returncode, p.stdout), (2, ""), p.stderr)
            self.assertIn("could not be started", p.stderr)
        self.assertEqual(self.w.snapshot(), before)

    def test_the_callers_path_still_tells_which_tools_are_missing(self):
        tools = self.w.tmp / "tools"
        self.fake(tools / "go")
        out = [json.loads(self.launch("bootstrap", "discover", "--project", "alpha", "--json", PATH=path).stdout)["missing_tools"]
               for path in (str(tools), str(self.dir))]
        self.assertEqual(out, [[], ["go"]])
        self.assertNothingFakeRan()

    def test_gh_gets_the_trusted_path_and_no_developer_tools(self):
        seen = self.w.tmp / "seen.json"
        gh = self.w.bin / "gh"
        gh.write_text(gh.read_text().replace("import json, os, sys\n", f"import json, os, sys\njson.dump(dict(os.environ), open({str(seen)!r}, 'w'))\n", 1))
        p = self.launch("doctor", "--project", "alpha", PATH=f".{os.pathsep}/usr/bin", DEVELOPER_DIR="/x", SDKROOT="/x", TOOLCHAINS="x")
        self.assertEqual(p.returncode, 0, p.stderr)
        env = json.loads(seen.read_text())
        self.assertEqual(env["PATH"], "/usr/bin:/bin")
        self.assertFalse({"DEVELOPER_DIR", "SDKROOT", "TOOLCHAINS"} & set(env))

    def test_every_program_is_started_through_the_shared_place(self):
        core = ROOT / "core" / "greenlight_core"
        users = {p.name for p in core.glob("*.py") if re.search(r"\bsubprocess\.(run|Popen|call|check)|os\.(system|exec|spawn|posix_spawn|popen)", p.read_text())}
        self.assertEqual(users, {"executables.py"})


if __name__ == "__main__":
    unittest.main()
