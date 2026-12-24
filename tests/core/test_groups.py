"""The suite itself: CI runs it in groups on each system (`core` in ci.yml), which together are the whole of it, and it cannot harm the computer it runs on (docs/testing.md)."""
import importlib.util
import os
import pathlib
import re
import resource
import signal
import subprocess
import tempfile
import unittest
import unittest.mock

import support
from support import ROOT

CI = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")


JOBS = dict(re.findall(r"^  ([\w-]+):\n(.*?)(?=^  \S|\Z)", CI.partition("\njobs:\n")[2], re.M | re.S))
spec = importlib.util.spec_from_file_location("check_core_groups", ROOT / "tests/ci/check_core_groups.py")  # it is a program of CI, and no module of the core
check_core_groups = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check_core_groups)


class Groups(unittest.TestCase):
    maxDiff = None  # name every test that is left out

    def test_every_test_is_in_exactly_one_group(self):
        self.assertEqual(check_core_groups.problems(CI), [])

    def test_what_is_said_of_wrong_groups(self):
        """The guard has to notice each way in which a test could be left out, or run twice, or in which there is no job for it."""
        def change(old, new):
            self.assertEqual(CI.count(old), 1, old)
            return CI.replace(old, new)
        first = re.search(r"modules: (\S+)", CI)[1]
        for what, text, said in (
                ("a file in no group", change(f"modules: {first} ", "modules: "), f"{first}."),
                ("a file in two groups", change("- group: 2\n            modules: ", f"- group: 2\n            modules: {first} "), "2 times"),
                ("a file that is not there", change(f"modules: {first} ", f"modules: {first} test_nothing "), "test_nothing"),
                ("a group without files", re.sub(r"(- group: 3\n +modules:) .*", r"\1", CI), "group 3"),
                ("a group without a job", change("group: [1, 2, 3]", "group: [1, 2]"), "group 3"),
                ("a job without a group", change("group: [1, 2, 3]", "group: [1, 2, 3, 4]"), "group 4"),
                ("two jobs for a group", change("group: [1, 2, 3]", "group: [1, 2, 3, 3]"), "group 3"),
                ("no job on macOS", change("system: [ubuntu, macos]", "system: [ubuntu]"), "matrix"),
                ("other files on one system", change("test_worktrees\n    steps:\n", "test_worktrees\n          - group: 2\n            system: macos\n            modules: test_canon\n    steps:\n"), "matrix"),
                ("other files for a group", change("test_worktrees\n    steps:\n", "test_worktrees\n          - group: 2\n            modules: test_canon\n    steps:\n"), "group 2"),
                ("a group left out", change("        include:\n", "        exclude:\n          - group: 2\n        include:\n"), "matrix"),
                ("both systems on one machine", change("runs-on: ${{ matrix.system }}-latest", "runs-on: ubuntu-latest"), "runs-on"),
                ("another command", change("-m unittest -v ${{ matrix.modules }}\n", "-m unittest -v test_canon\n"), "last step"),
                ("a step that is skipped", change("      - name: core tests, one group", "      - if: matrix.group != 2\n        name: core tests, one group"), "`if:`"),
                ("and with its condition at the end", CI + "        if: matrix.group != 2\n", "last step"),
                ("a guard that is skipped", change('"$PY" tests/ci/check_core_groups.py\n', '"$PY" tests/ci/check_core_groups.py\n        if: false\n'), "`if:`"),
                ("no guard", change('"$PY" tests/ci/check_core_groups.py\n', '"$PY" --version\n'), "`lint` does not run"),
                ("a job that waits for another", change("\n  core:\n", "\n  core:\n    needs: lint\n"), "`needs:`"),
                ("the suite once more", change("  lint:\n", "  again:\n    steps:\n      - run: python3 -m unittest discover -s tests/core\n  lint:\n"), "once"),
                ("only sometimes", change("\n  core:\n", "\n  core:\n    if: github.event_name == 'push'\n"), "`if:`"),
                ("under another name", change("\n  core:\n", "\n  tests:\n"), "no job `core`"),
                ("failures that are ignored", change("      fail-fast: false\n", "      fail-fast: false\n    continue-on-error: true\n"), "continue-on-error")):
            with self.subTest(what):
                self.assertIn(said, "\n".join(check_core_groups.problems(text)))

    def test_the_guard_does_not_depend_on_the_groups(self):
        """Whoever takes this file out of its group does not take the guard away: another job runs it, and it ends with an error."""
        for text, code in ((CI, 0), (CI.replace("group: [1, 2, 3]", "group: [1, 2]"), 1)):
            with tempfile.TemporaryDirectory(prefix="greenlight-core-") as d:
                (pathlib.Path(d) / "ci.yml").write_text(text)
                p = subprocess.run([support.PYTHON, "tests/ci/check_core_groups.py", f"{d}/ci.yml"], cwd=ROOT, env={"PYTHONPATH": "core:tests/core", "PATH": "/usr/bin:/bin"}, capture_output=True, text=True)
            self.assertEqual((p.returncode, "group 3" in p.stderr), (code, bool(code)), p.stderr)

    def test_each_job_is_about_one_thing(self):
        self.assertEqual(set(JOBS), {"contracts", "lint", "harness-ubuntu", "harness-macos", "core"})
        where = {what: {name for name, text in JOBS.items() if re.search(rf"^ +(?:- )?run: (?!shellcheck).*{re.escape(what)}", text, re.M)} for what in ("-m unittest", "legacy-e2e.sh", "findings-xfail.sh", "checks-unit.sh")}
        self.assertEqual(where, {"-m unittest": {"core"}, "legacy-e2e.sh": {"harness-ubuntu", "harness-macos"}, "findings-xfail.sh": {"harness-ubuntu", "harness-macos"}, "checks-unit.sh": {"harness-ubuntu"}})

    def test_ci_only_reads(self):
        """A read-only token that no job widens, none left in the checkout, and nobody else's code but the one action, by its commit."""
        self.assertEqual(re.findall(r"^( *)permissions:\n((?:\1 +\S.*\n)+)", CI, re.M), [("", "  contents: read\n")])
        self.assertEqual(CI.count("permissions:"), 1)
        for word in ("secrets.", "pull_request_target", "github.token", "GITHUB_TOKEN", "id-token", ": write", "write-all", "self-hosted"):
            self.assertNotIn(word, CI)
        self.assertEqual(set(re.findall(r"uses: (\S+)", CI)), {"actions/checkout@11d5960a326750d5838078e36cf38b85af677262"})
        for name, text in JOBS.items():
            with self.subTest(name):
                self.assertRegex(text, r"    steps:\n      - uses: actions/checkout@\S+ # v\S+\n        with:\n          persist-credentials: false\n"
                                       r"      - name: no credentials persisted in the checkout \(fail-closed\)\n        run: bash scripts/check-no-persisted-credentials.sh\n")
                self.assertEqual((text.count("uses:"), len(re.findall(r"^    timeout-minutes: \d+$", text, re.M))), (1, 1))

    def test_the_checks_to_require_are_written_down(self):
        """Whoever protects the main branch copies this list. A job that is not in it could fail and be merged."""
        names, (systems, groups) = set(), (re.search(rf"^ +{what}: \[(.*)\]$", JOBS["core"], re.M)[1].split(", ") for what in ("system", "group"))
        for job, text_ in JOBS.items():
            shown = (re.search(r"^    name: (.*)$", text_, re.M) or [None, job])[1]  # as GitHub shows it
            names |= {shown.replace("${{ matrix.system }}", system).replace("${{ matrix.group }}", group) for system in systems for group in groups}
        self.assertEqual(len(names), 10)
        text = (ROOT / "docs/testing.md").read_text(encoding="utf-8")
        self.assertEqual(set(re.search(r"### Checks to require\n.*?```text\n(.*?)```", text, re.S)[1].splitlines()), names)


class Harmless(unittest.TestCase):
    """A test can be wrong, and so can the core that it tests. Neither fills the disk, and neither ends a process of somebody else."""

    @staticmethod
    def code(*names):
        """{path: text} of the programs of these directories, and not of what is written about them."""
        found = (p for n in names for p in ([ROOT / n] if (ROOT / n).is_file() else (ROOT / n).rglob("*")))
        return {str(p.relative_to(ROOT)): p.read_text(encoding="utf-8") for p in found if p.is_file() and "__pycache__" not in p.parts and p.suffix in ("", ".py", ".sh", ".yml") and p.name != "test_groups.py"}

    def test_no_file_of_a_test_gets_large(self):
        """The kernel keeps to it, also for everything that a test starts, and whatever is taken out of the core."""
        said = subprocess.run([support.PYTHON, "-I", "-S", "-c", "import resource as r; print(*r.getrlimit(r.RLIMIT_FSIZE), r.getrlimit(r.RLIMIT_CORE)[0])"], capture_output=True, text=True, check=True).stdout
        self.assertEqual([int(n) for n in said.split()], [support.FILE, support.FILE, 0])
        self.assertLessEqual(support.FILE, 64 << 20)
        with tempfile.TemporaryDirectory(prefix="greenlight-core-") as d:
            out = pathlib.Path(d) / "out"
            p = subprocess.run(["/bin/sh", "-c", f"head -c 3000000 /dev/zero > {out}"], preexec_fn=lambda: resource.setrlimit(resource.RLIMIT_FSIZE, (100_000, 100_000)), stderr=subprocess.DEVNULL)
            self.assertNotEqual(p.returncode, 0)
            self.assertLessEqual(out.stat().st_size, 100_000)

    def test_what_a_test_leaves_behind(self):
        d = pathlib.Path(tempfile.mkdtemp(prefix="greenlight-core-"))
        (d / "in").mkdir()
        for n in range(3):
            (d / "in" / str(n)).write_bytes(b"x" * 100_000)
        with unittest.mock.patch.object(support, "ALL", 200_000), self.assertRaisesRegex(AssertionError, "a test wrote 3"):
            support.discard(d)
        self.assertFalse(d.exists())  # and it goes all the same
        support.discard(d)

    def test_without_room_nothing_starts(self):
        with unittest.mock.patch.object(support, "ROOM", 1 << 62), self.assertRaisesRegex(RuntimeError, "not enough room"):
            support.contain()

    def test_all_of_it_together_has_a_limit(self):
        """A loop can write one small file after another. While the tests run, somebody looks at the disk every second."""
        handler = signal.getsignal(signal.SIGALRM)
        self.assertGreater(signal.getitimer(signal.ITIMER_REAL)[1], 0)
        self.addCleanup(signal.setitimer, signal.ITIMER_REAL, 1, 1)
        handler(signal.SIGALRM, None)
        with unittest.mock.patch.object(support.shutil, "disk_usage", lambda _: unittest.mock.Mock(free=support.START - support.LOST - 1)), self.assertRaisesRegex(KeyboardInterrupt, "the disk lost"):
            handler(signal.SIGALRM, None)
        self.assertLessEqual(support.LOST, 16 << 30)
        with tempfile.TemporaryDirectory(prefix="greenlight-core-") as d:  # and whoever writes is stopped, not only whoever waits
            def ask(pid, number, real=os.kill):
                if pid == gone.pid:
                    raise ProcessLookupError
                real(pid, number)
            gone = subprocess.Popen(["/bin/sleep", "60"])  # it ends before its turn, and that keeps nobody else from being asked
            self.addCleanup(gone.wait)
            self.addCleanup(gone.kill)
            writes = subprocess.Popen(["/bin/sh", "-c", f"i=0; while [ $i -lt 3000 ]; do head -c 1000 /dev/zero > {d}/$i; i=$((i + 1)); done"])
            try:
                while not os.path.exists(f"{d}/20"):
                    self.assertIsNone(writes.poll())
                with unittest.mock.patch.object(support.shutil, "disk_usage", lambda _: unittest.mock.Mock(free=support.START - support.LOST - 1)), self.assertRaisesRegex(KeyboardInterrupt, "the disk lost"), \
                        unittest.mock.patch.object(support.os, "kill", side_effect=ask) as asked:
                    handler(signal.SIGALRM, None)
                self.assertCountEqual(asked.call_args_list, [unittest.mock.call(p.pid, signal.SIGTERM) for p in (gone, writes)])  # and not the program that told who there is, whose number can be of somebody else
                self.assertEqual(writes.wait(10), -signal.SIGTERM)
            finally:
                writes.kill()
                writes.wait()
            self.assertLess(len(os.listdir(d)), 3000)
        self.assertRegex((ROOT / "tests/harness/lib.sh").read_text(), r"(?m)^room\(\) .*\n.*df -Pk .* -gt 6291456")
        self.assertEqual((ROOT / "tests/harness/lib.sh").read_text().count("\n  room\n") + (ROOT / "tests/harness/lib.sh").read_text().count("\nroom\n") + (ROOT / "tests/harness/lib.sh").read_text().count("; room; "), 4)  # at the start, for each world, and while something is waited for

    def test_it_stops_also_when_nobody_can_be_asked(self):
        handler, every = signal.getsignal(signal.SIGALRM), signal.getitimer(signal.ITIMER_REAL)
        self.addCleanup(signal.setitimer, signal.ITIMER_REAL, 1, 1)
        with unittest.mock.patch.object(support.shutil, "disk_usage", lambda _: unittest.mock.Mock(free=support.START - support.LOST - 1)), unittest.mock.patch.object(support.subprocess, "Popen", side_effect=OSError("too many open files")), \
                self.assertRaises(support.DiskLost):
            handler(signal.SIGALRM, None)
        self.assertEqual((every[1], signal.getitimer(signal.ITIMER_REAL)), (1, (0, 0)))  # and once

    def test_no_other_test_begins_after_that(self):
        class Case(unittest.TestCase):
            ran = []

            def test_1(self):
                raise support.DiskLost("the disk lost everything")

            def test_2(self):
                self.ran.append(2)
        with self.assertRaises(KeyboardInterrupt):
            unittest.TestLoader().loadTestsFromTestCase(Case).run(unittest.TestResult())
        self.assertEqual(Case.ran, [])

    def test_every_module_that_writes_is_contained(self):
        for name, text in self.code("tests/core").items():
            if re.search(r"tempfile|write_text|write_bytes", text) and not name.endswith(("support.py", "approval_model.py")):
                self.assertRegex(text, r"(?m)^(from|import) (support|test_\w+)", name)

    def test_nothing_writes_without_end(self):
        """What a test takes from an endless source has an end of its own: the limit that it tests can be missing."""
        for name, text in self.code("tests", "examples").items():
            for line in text.splitlines():
                with self.subTest(name, line=line.strip()[:120]):
                    self.assertNotRegex(line, r"\byes\b(?!( '')? \| head -c \d)(?=( '')?\s*[|>;&])|/dev/u?random")
                    self.assertEqual(line.count("/dev/zero"), len(re.findall(r"head -c \d+ /dev/zero", line)))
                    for body in re.findall(r"\b(?:while true|while :|until false); do (.*?)done", line):  # a loop without end only waits
                        self.assertRegex(body, r"^sleep [\d.]+; $")

    def test_nobody_is_ended_by_name(self):
        """A name, a pattern or everybody are of others too. The core ends one process at a time, in one place, which looks at who it is."""
        code = self.code("core", "bin", "lib", "scripts", "tests", "examples", "greenlight.sh", ".github")
        self.assertIn("core/greenlight_core/supervisor.py", code)
        for name, text in code.items():
            for n, line in enumerate(text.splitlines(), 1):
                with self.subTest(f"{name}:{n}"):
                    self.assertNotRegex(line, r"\b(pkill|killall|killall5|killpg|taskkill)\b|\bkill (-\S+ )*(-- )?-1\b|os\.kill\(\s*(-|\d)")  # nor by a number that somebody made up
            if name.startswith("core/") and not name.endswith("/supervisor.py"):
                self.assertNotRegex(text, r"os\.kill|send_signal|\.terminate\(|\.kill\(")
