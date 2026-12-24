"""The suite itself: CI runs it in groups on each system (`core` in ci.yml), which together are the whole of it, and it cannot harm the computer it runs on (docs/testing.md)."""
import importlib.util
import os
import pathlib
import re
import resource
import signal
import subprocess
import sys
import tempfile
import unittest
import unittest.mock

import support
from support import ROOT

CI = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")


JOBS = dict(re.findall(r"^  ([\w-]+):\n(.*?)(?=^  \S|\Z)", CI.partition("\njobs:\n")[2], re.M | re.S))


def program(name):
    """A program of CI, which is no module of the core."""
    spec = importlib.util.spec_from_file_location(name, ROOT / f"tests/ci/{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


check_core_groups, run_core_group = program("check_core_groups"), program("run_core_group")


class Groups(unittest.TestCase):
    maxDiff = None  # name every test that is left out

    def test_every_test_is_in_exactly_one_group(self):
        self.assertEqual(check_core_groups.problems(CI), [])

    @staticmethod
    def change(old, new):
        assert CI.count(old) == 1, (CI.count(old), old)
        return CI.replace(old, new)

    def test_what_is_said_of_wrong_groups(self):
        """The guard has to notice each way in which a test could be left out, or run twice."""
        first = re.search(r"modules: (\S+)", CI)[1]
        for what, text, said in (
                ("a file in no group", self.change(f"modules: {first} ", "modules: "), f"{first} is in no group"),
                ("a file in two groups", self.change("- group: 2\n            modules: ", f"- group: 2\n            modules: {first} "), "2 times"),
                ("an option", self.change(f"modules: {first} ", f"modules: {first} -k "), "-k is in a group"),
                ("a file that is not there", self.change(f"modules: {first} ", f"modules: {first} test_nothing "), "test_nothing"),
                ("a group without files", re.sub(r"(- group: 3\n +modules:) .*", r"\1", CI), "group 3")):
            with self.subTest(what):
                found = check_core_groups.problems(text)
                self.assertIn(said, "\n".join(found))
                self.assertNotIn("workflow", "\n".join(found))  # the lists are for everybody to change

    def test_anything_else_in_the_workflow(self):
        """A condition, an entry of the matrix, a job that waits, another command: there is no end to the ways in which GitHub skips something and calls it passed. So nothing changes without the guard."""
        probe = "      - name: launcher shell is bash 3.2\n        if: matrix.system == 'macos'\n"
        last = re.search(r"- group: 3\n.*\n(?=    steps:\n)", CI)[0]
        guard = "      - name: every core test is in exactly one group, and each group has its jobs\n"
        for what, text in (
                ("a group without a job", self.change("group: [1, 2, 3]", "group: [1, 2]")),
                ("no job on macOS", self.change("system: [ubuntu, macos]", "system: [ubuntu]")),
                ("other files on one system", self.change(last, last + "          - group: 2\n            system: macos\n            modules: test_canon\n")),
                ("the same, on one line", self.change(last, last + "          - {group: 2, system: macos, modules: test_canon}\n")),
                ("a condition", self.change("\n  core:\n", "\n  core:\n    if: github.event_name == 'push'\n")),
                ("the same, in quotes", self.change("\n  core:\n", "\n  core:\n    \"if\": github.event_name == 'push'\n")),
                ("a condition that moved to the guard", self.change(probe, "      - name: launcher shell is bash 3.2\n").replace(guard, guard + "        if: matrix.system == 'macos'\n")),
                ("a job with another name", self.change("name: core-${{ matrix.system }}", "name: suite-${{ matrix.system }}")),
                ("the suite once more", self.change("  lint:\n", "  again:\n    steps:\n      - run: |\n          python3 -m \\\n            unittest test_schema\n  lint:\n")),
                ("only a space", CI + " ")):
            with self.subTest(what):
                self.assertIn("the workflow is not the one", "\n".join(check_core_groups.problems(text)))

    def files(self, files):
        """What the guard says of a suite of these files, in the groups of CI."""
        with tempfile.TemporaryDirectory(prefix="greenlight-core-") as d, unittest.mock.patch.object(sys, "path", [f"{d}/core", *sys.path]):
            for at, text in files.items():
                (pathlib.Path(d) / at).parent.mkdir(parents=True, exist_ok=True)
                (pathlib.Path(d) / at).write_text(text)
            return check_core_groups.problems(CI, pathlib.Path(d))

    def test_a_file_where_nobody_looks(self):
        """unittest does not go into a directory that is no package, nor into a file whose name is no name of a module, and says nothing about it."""
        lost = {"ci/test_elsewhere.py": "", "core/Test_upper.py": "", "core/feature_test.py": "class T:\n    def test_it(self): ...\n", "core/new/test_here.py": "", "core/new/test_there.py": "", "core/testNew.py": "", "core/test_new-feature.py": ""}
        found = self.files({**lost, "core/test_here.py": "", "core/new/helper.py": "", "core/-k.py": ""})
        self.assertEqual([p.split()[0] for p in found if "nobody looks" in p], sorted(lost))
        self.assertEqual([p for p in found if p.startswith("test_here ")], ["test_here is in no group", "test_here has no test"])

    def test_a_test_that_is_written_and_does_not_run_once(self):
        """A copy whose name was not changed takes the place of the first one, and a directory with the name of a file takes the place of the file. A class that inherits a test runs it again. unittest says nothing about either."""
        case, it = "import unittest\nclass T(unittest.TestCase):\n", "    def test_it(self): ...\n"
        found = self.files({"core/test_a_.py": case + it, "core/test_borrowed_.py": "from test_a_ import T\n", "core/test_copy_.py": case + it + it, "core/test_directory_.py": case + it, "core/test_directory_/__init__.py": "",
                            "core/test_deep_.py": case + "    def test_that(self):\n        class Lost(unittest.TestCase):\n            def test_it(self): ...\n        if True:\n            def test_it(): ...\n", "core/test_empty_.py": "", "core/test_function_.py": "def test_it(): ...\n", "core/test_good_.py": case + it + "    async def helper(self): ...\nclass tests: ...\n", "core/test_helper_.py": case + it + "def helper():\n    class V(unittest.TestCase):\n        def test_it(self): ...\n", "core/test_hook_.py": case + it + "def load_tests(loader, tests, pattern): return tests\n", "core/test_heir_.py": case + it + "class U(T): ...\n", "core/test_no_case_.py": "class T:\n" + it,
                            "core/test_system_.py": case + "    if False:\n        async def test_it(self): ...\n"})
        self.assertEqual([p for p in found if " runs " in p], [
            "test_a_.T.test_it is there 1 times and runs 2 times", "test_copy_.T.test_it is there 2 times and runs 1 times", "test_deep_.T.test_that.Lost.test_it is there 1 times and runs 0 times", "test_deep_.T.test_that.test_it is there 1 times and runs 0 times", "test_directory_.T.test_it is there 1 times and runs 0 times",
            "test_function_.test_it is there 1 times and runs 0 times", "test_heir_.U.test_it is there 0 times and runs 1 times", "test_helper_.helper.V.test_it is there 1 times and runs 0 times", "test_hook_.load_tests is there 1 times and runs 0 times", "test_no_case_.T.test_it is there 1 times and runs 0 times", "test_system_.T.test_it is there 1 times and runs 0 times"])

    def test_the_step_that_runs_a_group(self):
        """As CI runs it. unittest says OK for a skipped test, and nothing at all for one that does not begin; and a program that a test ends has no failures to tell of."""
        step, it = re.search(r"run: (.*run_core_group\.py .*)$", CI, re.M)[1], "    def test_it(self): "
        for what, body, said in (
                ("it runs", it + "...", None), ("it fails", it + "self.fail()", "FAILED"), ("it is skipped", it + "self.skipTest('')", "test_it_.T.test_it was skipped"), ("a part of it is skipped", it + "\n        with self.subTest(1): self.skipTest('')", "test_it_.T.test_it [1] was skipped"),
                ("it is known to fail", "    @unittest.expectedFailure\n" + it + "self.fail()", "expected failures=1"), ("nobody waits for it", it.replace("def", "async def") + "...", "FAILED"), ("it has a yield", it + "yield", "FAILED"),
                ("the class has a method of its own called run", it + "...\n    def run(self, check=True): ...\nclass U(unittest.TestCase):\n" + it + "...", "1 of 2 tests ran"),
                ("the file ends the program", it + "...\nraise SystemExit(0)", "ended the program"), ("the file ends it at once", it + "...\nimport os; os._exit(0)", "ended the program"), ("the test ends it at once", it + "__import__('os')._exit(0)", "ended the program"),
                ("there is no test", "    pass", ""), ("an option", it + "...", "FAILED")):
            with self.subTest(what), tempfile.TemporaryDirectory(prefix="greenlight-core-") as d:
                (pathlib.Path(d) / "test_it_.py").write_text(f"import unittest\nclass T(unittest.TestCase):\n{body}\n")
                run = step.replace("${{ matrix.modules }}", "test_it_ -k test_it" if what == "an option" else "test_it_").replace("tests/core ", f"tests/core:{d} ")
                p = subprocess.run(["/bin/bash", "-e", "-c", run], cwd=ROOT, env={"PY": support.PYTHON, "RUNNER_TEMP": d, "PATH": "/usr/bin:/bin"}, capture_output=True, text=True)
                self.assertEqual(p.returncode, int(said is not None), p.stderr)
                self.assertIn(said or "", p.stdout + p.stderr)

    def test_what_is_skipped_on_one_system_runs_on_the_other(self):
        darwin, linux = run_core_group.SKIPPED["darwin"], run_core_group.SKIPPED["linux"]
        self.assertEqual(darwin & linux, set())
        self.assertEqual(check_core_groups.ids(unittest.TestLoader().loadTestsFromNames(sorted(darwin | linux))), sorted(darwin | linux))  # and each is a test

    def test_a_file_that_ends_the_program(self):
        """`sys.exit(0)` in a file, for example because a program is not there, would end the guard too, and well."""
        self.assertIn("test_exit_ ends the program: no test runs", "\n".join(self.files({"core/test_exit_.py": "raise SystemExit(0)\n"})))

    def test_the_guard_does_not_depend_on_the_groups(self):
        """Whoever takes this file out of its group does not take the guard away: another job runs it, and it ends with an error."""
        for text, said in ((CI, ""), (re.sub(r" test_groups(?= |$)", "", CI, flags=re.M), "test_groups is in no group\n")):
            with tempfile.TemporaryDirectory(prefix="greenlight-core-") as d:
                (pathlib.Path(d) / "ci.yml").write_text(text)
                p = subprocess.run([support.PYTHON, "tests/ci/check_core_groups.py", f"{d}/ci.yml"], cwd=ROOT, env={"PYTHONPATH": "core:tests/core", "PATH": "/usr/bin:/bin"}, capture_output=True, text=True)
            self.assertEqual((p.returncode, p.stderr), (int(bool(said)), said))

    def test_each_job_is_about_one_thing(self):
        self.assertEqual(set(JOBS), {"contracts", "lint", "harness-ubuntu", "harness-macos", "core"})
        where = {what: {name for name, text in JOBS.items() if re.search(rf"^ +(?:- )?run: (?!shellcheck).*{re.escape(what)}", text, re.M)} for what in ("run_core_group.py", "legacy-e2e.sh", "findings-xfail.sh", "checks-unit.sh")}
        self.assertEqual(where, {"run_core_group.py": {"core"}, "legacy-e2e.sh": {"harness-ubuntu", "harness-macos"}, "findings-xfail.sh": {"harness-ubuntu", "harness-macos"}, "checks-unit.sh": {"harness-ubuntu"}})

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
        ran = []

        def lost(_):
            raise support.DiskLost("the disk lost everything")
        case = type("Case", (unittest.TestCase,), {"test_1": lost, "test_2": lambda _: ran.append(2)})  # not written as tests: the guard would look for them
        with self.assertRaises(KeyboardInterrupt):
            unittest.TestLoader().loadTestsFromTestCase(case).run(unittest.TestResult())
        self.assertEqual(ran, [])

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
