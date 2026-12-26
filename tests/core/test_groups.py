"""The suite itself: CI runs it in groups on each system (`core` in ci.yml), which together are the whole of it, and it cannot harm the computer it runs on (docs/testing.md)."""
import importlib.util
import itertools
import json
import os
import pathlib
import re
import resource
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
import unittest.mock

import support
from support import ROOT

CI = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")


JOBS = dict(re.findall(r"^  ([\w-]+):\n(.*?)(?=^  \S|\Z)", CI.partition("\njobs:\n")[2], re.M | re.S))


def program(name):
    """A program of CI, which is no module of the core."""
    spec = importlib.util.spec_from_file_location(name, ROOT / f"tests/ci/{name}.py")
    module = sys.modules[name] = importlib.util.module_from_spec(spec)  # the second one imports the first
    spec.loader.exec_module(module)
    return module


check_core_groups, run_core_group, check_browser_tests = map(program, ("check_core_groups", "run_core_group", "check_browser_tests"))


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
        last = re.search(r"- group: 5\n.*\n(?=    steps:\n)", CI)[0]
        guard = "      - name: every core test is in exactly one group, and each group has its jobs\n"
        for what, text in (
                ("a group that is not in the matrix", self.change("group: [1, 2, 3, 4, 5]", "group: [1, 2, 3, 4]")),
                ("no job on macOS", self.change("system: [ubuntu, macos]", "system: [ubuntu]")),
                ("other files on one system", self.change(last, last + "          - group: 2\n            system: macos\n            modules: test_canon\n")),
                ("the same, on one line", self.change(last, last + "          - {group: 2, system: macos, modules: test_canon}\n")),
                ("a condition", self.change("\n  core:\n", "\n  core:\n    if: github.event_name == 'push'\n")),
                ("the same, in quotes", self.change("\n  core:\n", "\n  core:\n    \"if\": github.event_name == 'push'\n")),
                ("a condition that moved to the guard", self.change(probe, "      - name: launcher shell is bash 3.2\n").replace(guard, guard + "        if: matrix.system == 'macos'\n")),
                ("a job with another name", self.change("name: core-${{ matrix.system }}", "name: suite-${{ matrix.system }}")),
                ("the suite once more", self.change("  lint:\n", "  again:\n    steps:\n      - run: |\n          python3 -m \\\n            unittest test_schema\n  lint:\n")),
                ("a browser test that may be tried again", self.change("--retries=0", "--retries=2")),
                ("a failure that does not count", self.change("  dashboard:\n", "  dashboard:\n    continue-on-error: true\n")),
                ("other bytes", self.change("grep -x '", "grep '")),
                ("only a space", CI + " ")):
            with self.subTest(what):
                self.assertIn("the workflow is not the one", "\n".join(check_core_groups.problems(text)))

    def test_a_file_where_nobody_looks(self):
        """unittest does not go into a directory that is no package, nor into a file whose name is no name of a module, and says nothing about it."""
        test = "class T:\n    def test_it(self): ...\n"
        lost = {"core/greenlight_core/leases.py": test, "core/test_here.py": test, "root_checks.py": test, "tests/ci/test_elsewhere.py": "", "tests/core/Test_upper.py": "", "tests/core/feature_test.py": test, "tests/core/new/test_here.py": "", "tests/core/new/test_there.py": "",
                "tests/core/testNew.py": "", "tests/core/test_loud.PY": test, "tests/core/test_new-feature.py": "", "tests/core/test_short": test}
        fine = {"core/greenlight_core/intest.py": "", "tests/core/test_here.py": test, "tests/core/test_empty.py": "", "tests/core/new/helper.py": "", "tests/core/-k.py": "", "tests/core/notes.txt": "def test_it(): ...", "tests/core/__pycache__/test_here.cpython-314.pyc": ""}
        with tempfile.TemporaryDirectory(prefix="greenlight-core-") as d:
            for at, text in {**lost, **fine}.items():
                (pathlib.Path(d) / at).parent.mkdir(parents=True, exist_ok=True)
                (pathlib.Path(d) / at).write_text(text)
            found = check_core_groups.problems(CI, pathlib.Path(d))
        self.assertEqual([p.split()[0] for p in found if "nobody looks" in p], sorted(lost))
        self.assertEqual([p for p in found if p.startswith(("test_here ", "test_empty "))], ["test_empty is in no group", "test_here is in no group", "test_empty has no test"])

    def test_the_step_that_runs_a_group(self):
        """As CI runs it. unittest says OK for a skipped test, and nothing at all for one that it does not find or that does not begin; and a program that a test ends has no failures to tell of."""
        step, case, it = re.search(r"run: (.*run_core_group\.py .*)$", CI, re.M)[1], "import unittest\nclass T(unittest.TestCase):\n", "    def test_it(self): ...\n"
        fails, inner = it.replace("...", "self.fail()"), "        class U(unittest.TestCase):\n            def test_it(self): ...\n"
        for what, text, said in (
                ("it runs", case + it + "    async def helper(self): ...\nclass tests: ...\n", None),
                ("it fails", case + fails, "FAILED"),
                ("it is skipped", case + it.replace("...", "self.skipTest('')"), "test_it_.T.test_it was skipped"),
                ("a part of it is skipped", case + "    def test_it(self):\n        with self.subTest(1): self.skipTest('')\n", "test_it_.T.test_it [1] was skipped"),
                ("it is known to fail", case + "    @unittest.expectedFailure\n" + fails, "expected failures=1"),
                ("nobody waits for it", case + it.replace("def", "async def"), "FAILED"),
                ("it has a yield", case + it.replace("...", "yield"), "FAILED"),
                ("the class has a method of its own called run", case + it + "    def run(self, check=True): ...\n", "test_it_.T.test_it is there 1 times and ran 0 times"),
                ("a copy with the same name", case + it + it, "test_it_.T.test_it is there 2 times and ran 1 times"),
                ("a class that is no test case", case + it + "class U:\n" + it, "test_it_.U.test_it is there 1 times and ran 0 times"),
                ("no class", case + it + "def test_it(): ...\n", "test_it_.test_it is there 1 times and ran 0 times"),
                ("a class in a test", case + "    def test_it(self):\n" + inner, "test_it_.T.test_it.U.test_it is there 1 times and ran 0 times"),
                ("a test of another system", case + it + "    if False:\n        async def test_that(self): ...\n", "test_it_.T.test_that is there 1 times and ran 0 times"),
                ("the tests of another class", case + it + "class U(T): ...\n", "test_it_.U.test_it is there 0 times and ran 1 times"),
                ("the tests of another file", case + it + "from test_lent_ import L\n", "test_lent_.L.test_it is there 0 times and ran 1 times"),
                ("a hook", case + it + "def load_tests(loader, tests, pattern): return unittest.TestSuite()\n", "test_it_.T.test_it is there 1 times and ran 0 times"),
                ("a test that is over is forgotten", "import weakref\nOVER = []\n" + case + "    def test_a(self): OVER.append(weakref.ref(self))\n    def test_b(self): self.assertIsNone(OVER[0]())\n", None),
                ("a suite with a way of its own to run", case + it + "class S(unittest.TestSuite):\n    def run(self, result, debug=False): raise SystemExit(super().run(result, debug) and 'it is not good')\n"
                 "def load_tests(loader, tests, pattern): return S(tests)\n", "S is a suite of its own"),
                ("a filter", case + it + "    def test_that(self): ...\nunittest.defaultTestLoader.testNamePatterns = ['*that']\n", None),
                ("a directory with the name of the file", None, "test_it_.T.test_it is there 1 times and ran 0 times"),
                ("the file ends the program", case + it + "raise SystemExit(0)\n", "ended the program"),
                ("the file ends it at once", case + it + "import os; os._exit(0)\n", "ended the program"),
                ("the test ends it at once", case + it.replace("...", "__import__('os')._exit(0)"), "ended the program"),
                ("one class of two ends it at once", case + it + "class U(unittest.TestCase):\n" + it.replace("...", "__import__('os')._exit(0)"), "ended the program"),
                ("the program ends in another way than it says", case + it.replace("...", "__import__('atexit').register(__import__('os')._exit, 3)"), "ended with 3"),
                ("something ends it while it cleans up", case + it.replace("...", "__import__('atexit').register(lambda: __import__('os').kill(__import__('os').getpid(), 9))"), "ended with -9"),
                ("the same in one class of two", case + it + "class U(unittest.TestCase):\n" + it.replace("...", "__import__('atexit').register(__import__('os')._exit, 3)"), "ended with 3"),
                ("one class of two fails", case + fails + "class U(unittest.TestCase):\n" + it, "FAILED"),
                ("a test of one class of two is skipped", case + it + "class U(unittest.TestCase):\n" + it.replace("...", "self.skipTest('')"), "test_it_.U.test_it was skipped"),
                ("there is no test", case + "    pass\n", "there is no test in these files"),
                ("an option", case + it, "-k")):
            with self.subTest(what), tempfile.TemporaryDirectory(prefix="greenlight-core-") as d:
                (pathlib.Path(d) / "test_it_.py").write_text(text or case + it)
                (pathlib.Path(d) / "test_lent_.py").write_text(case.replace("T(", "L(") + it)
                if text is None:
                    (pathlib.Path(d) / "test_it_").mkdir()
                    (pathlib.Path(d) / "test_it_/__init__.py").write_text("")
                run = step.replace("${{ matrix.modules }}", "test_it_ -k that" if what == "an option" else "test_it_").replace("tests/core ", f"tests/core:{d} ")
                p = subprocess.run(["/bin/bash", "-e", "-c", run], cwd=ROOT, env={"PY": support.PYTHON, "RUNNER_TEMP": d, "PATH": "/usr/bin:/bin"}, capture_output=True, text=True)
                self.assertEqual(p.returncode, int(said is not None), p.stderr)
                self.assertIn(said or "", p.stdout + p.stderr)

    def test_the_classes_of_a_group_run_at_the_same_time(self):
        """Each of the two waits for the other. Each is in a program of its own, and no fork of one that had begun (#58), and has the look at the disk, which the program that waits for them has not: it would end them before they can end what they started. What each says counts, and what was made in a process is deleted at its end."""
        text = textwrap.dedent("""\
            import atexit, fcntl, os, pathlib, signal, sys, time, unittest
            import support
            HERE, BEGAN, LAST = pathlib.Path(__file__).parent, os.getpid(), None
            if "--work" not in sys.argv:
                signal.signal(signal.SIGALRM, lambda *_: (HERE / "T").exists() and (HERE / "looked").touch())
                signal.setitimer(signal.ITIMER_REAL, 0.01, 0.01)
            def setUpModule():
                for when in unittest.addModuleCleanup, atexit.register:
                    made = HERE / f"{when.__name__}-{os.getpid()}"
                    made.touch()
                    when(made.unlink)
            class Both:
                def check(self):
                    self.assertEqual(os.getpid(), BEGAN, "a fork")
                    self.assertIn("error::ResourceWarning", sys.warnoptions)
                    self.assertGreater(signal.getitimer(signal.ITIMER_REAL)[1], 0)
                    report = pathlib.Path(sys.argv[4])  # what this process has to say comes there
                    self.mine = report.name
                    fcntl.flock(os.open(report.with_suffix(".txt"), os.O_RDONLY), fcntl.LOCK_EX | fcntl.LOCK_NB)  # until it is gone. It fails at once if this process gets both classes
                    (HERE / type(self).__name__).touch()
                    until = time.monotonic() + 20
                    while not all((HERE / name).exists() for name in "TU"):
                        self.assertLess(time.monotonic(), until, "the other one did not begin")
                        time.sleep(0.02)
                    if self.mine == LAST:  # the other one is gone before this one ends
                        fcntl.flock(os.open(report.with_name({"0.json": "1.txt", "1.json": "0.txt"}[LAST]), os.O_RDONLY), fcntl.LOCK_EX)
            class T(Both, unittest.TestCase):
                def test_it(self): self.check(); self.T
            class U(Both, unittest.TestCase):
                def test_it(self): self.check(); self.U
            """)
        for end, wrong in (("id()", []), ("skipTest('')", ["T", "U"])):
            with self.subTest(end), tempfile.TemporaryDirectory(prefix="greenlight-core-") as d:
                (pathlib.Path(d) / "test_it_.py").write_text(text.replace("self.T", f"self.{end}").replace("self.U", f"self.{end}"))
                p = subprocess.run([support.PYTHON, "-W", "error::ResourceWarning", "tests/ci/run_core_group.py", "test_it_"], cwd=ROOT, env={"PYTHONPATH": f"core:tests/core:{d}", "RUNNER_TEMP": d, "PATH": "/usr/bin:/bin"}, capture_output=True, text=True)
                self.assertEqual(p.returncode, int(bool(wrong)), p.stderr)
                self.assertEqual(re.findall(r"^test_it_\.(\w)\.test_it was skipped", p.stdout, re.M), wrong)
                self.assertEqual(sorted(f.name for f in pathlib.Path(d).iterdir() if f.is_file()), ["T", "U", "finished", "test_it_.py"])
        for what, end, stdout, stderr in (("fails", "self.assertNotEqual(self.mine, BAD)", "2 tests in 2 processes\n", "FAILED (failures=1)"), ("ends in another way than it says", "self.mine == BAD and atexit.register(os._exit, 3)", "", "ended with 3")):
            for bad, last in itertools.product(("0.json", "1.json"), repeat=2):  # each process has one of the two classes, and it does not matter which
                with self.subTest(what, process=bad, last=last), tempfile.TemporaryDirectory(prefix="greenlight-core-") as d:
                    (pathlib.Path(d) / "test_it_.py").write_text(re.sub(r"self\.[TU]$", end.replace("BAD", repr(bad)), text.replace("None", repr(last), 1), flags=re.M))
                    p = subprocess.run([support.PYTHON, "-W", "error::ResourceWarning", "tests/ci/run_core_group.py", "test_it_"], cwd=ROOT, env={"PYTHONPATH": f"core:tests/core:{d}", "PATH": "/usr/bin:/bin"}, capture_output=True, text=True)
                    self.assertEqual((p.returncode, p.stdout, p.stderr.count(stderr)), (1, stdout, 1), p.stderr)

    def test_a_test_that_began_is_named_at_once(self):
        """What the tests say comes when all have ended. When a job is stopped by its limit, this line is all that says where it stood. So this one only ends when somebody has read it."""
        with tempfile.TemporaryDirectory(prefix="greenlight-core-") as d:
            seen, over = pathlib.Path(d) / "seen", pathlib.Path(d) / "over"
            (pathlib.Path(d) / "test_it_.py").write_text(textwrap.dedent(f"""\
                import os, pathlib, time, unittest
                class T(unittest.TestCase):
                    @classmethod
                    def setUpClass(cls):
                        os.write(2, b"ready\\n")
                    def test_it(self):
                        until = time.monotonic() + 20
                        while not pathlib.Path({str(seen)!r}).exists():
                            self.assertLess(time.monotonic(), until, "nobody was told")
                            time.sleep(0.02)
                        pathlib.Path({str(over)!r}).touch()
                """))
            with subprocess.Popen([support.PYTHON, "tests/ci/run_core_group.py", "test_it_"], cwd=ROOT, env={"PYTHONPATH": f"core:tests/core:{d}", "PATH": "/usr/bin:/bin"}, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True) as p:
                said = []
                for line in p.stderr:
                    said.append(line)
                    if line == "began test_it_.T.test_it\n" and "ready\n" in said:  # and not when the files were loaded
                        seen.touch()
            self.assertEqual((p.returncode, over.exists()), (0, True), "".join(said))

    def test_no_other_test_begins(self):
        """When the disk is lost in one of the processes, which is a KeyboardInterrupt (support.DiskLost), or when somebody ends the program that waits for them, also while a class is being prepared. Each comes to the end of its test. A lost disk has no room for a new file."""
        text = textwrap.dedent("""\
            import atexit, pathlib, sys, time, unittest
            HERE = pathlib.Path(__file__).parent
            class Both:
                def until(self, *names):
                    until = time.monotonic() + 20
                    while not all((HERE / name).exists() for name in names):
                        self.assertLess(time.monotonic(), until, names)
                        time.sleep(0.02)
                def begin(self):
                    atexit.register((HERE / f"{type(self).__name__} ended").touch)
                    (HERE / type(self).__name__).touch()
                    self.until("T", "U")
            class T(Both, unittest.TestCase):
                def test_a(self):
                    self.begin()
                    END
                def test_b(self): (HERE / "later").touch()
            class U(Both, unittest.TestCase):
                @classmethod
                def setUpClass(cls):
                    if PREPARES:
                        cls.addClassCleanup((HERE / "cleaned").touch)
                        cls().begin()
                        cls().until("killed")
                def test_a(self):
                    if PREPARES:
                        (HERE / "later").touch()
                    self.begin()
                    self.until("WAITS")
                def test_b(self): (HERE / "later").touch()
            if LOADS and "--work" in sys.argv:
                try:
                    (HERE / "first").touch(exist_ok=False)
                except FileExistsError:
                    pass  # the other one has the tests
                else:
                    T().until("T")
                    atexit.register((HERE / "U ended").touch)
                    (HERE / "U").touch()
                    raise KeyboardInterrupt
            """)
        for what, end, waits, prepares, loads in (
                ("the disk is lost", "pathlib.Path.touch = None; raise KeyboardInterrupt", "T ended", False, False),
                ("the same while the files are loaded", "self.until('U ended')", "T", False, True),
                ("the program is gone", "self.until('killed')", "killed", False, False),
                ("the same before the first test of a class", "self.until('killed')", "killed", True, False)):
            with self.subTest(what), tempfile.TemporaryDirectory(prefix="greenlight-core-") as d:
                here = pathlib.Path(d)
                (here / "test_it_.py").write_text(text.replace("END", end).replace("WAITS", waits).replace("PREPARES", str(prepares)).replace("LOADS", str(loads)))
                p = subprocess.Popen([support.PYTHON, "tests/ci/run_core_group.py", "test_it_"], cwd=ROOT, env={"PYTHONPATH": f"core:tests/core:{d}", "RUNNER_TEMP": d, "TMPDIR": d, "PATH": "/usr/bin:/bin"}, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                self.addCleanup(p.kill)
                until = time.monotonic() + 30
                while not ((here / "T ended").exists() and (here / "U ended").exists()):
                    self.assertLess(time.monotonic(), until, sorted(f.name for f in here.iterdir()))
                    if waits == "killed" and (here / "T").exists() and (here / "U").exists() and p.poll() is None:
                        p.kill()
                        p.wait()
                        (here / "killed").touch()
                    time.sleep(0.02)
                self.assertNotEqual(p.wait(), 0)
                self.assertFalse((here / "later").exists())
                self.assertEqual((here / "cleaned").exists(), prepares)
                self.assertFalse((here / "finished").exists())

    def test_what_is_skipped_on_one_system_runs_on_the_other(self):
        darwin, linux = run_core_group.SKIPPED["darwin"], run_core_group.SKIPPED["linux"]
        self.assertEqual(darwin & linux, set())
        self.assertLessEqual(darwin | linux, {i for p in (ROOT / "tests/core").glob("test_*.py") for i in check_core_groups.found_in(p)})  # and each is a test

    def test_the_guard_does_not_depend_on_the_groups(self):
        """Whoever takes this file out of its group does not take the guard away: another job runs it, and it ends with an error."""
        for text, said in ((CI, ""), (re.sub(r" test_groups(?= |$)", "", CI, flags=re.M), "test_groups is in no group\n")):
            with tempfile.TemporaryDirectory(prefix="greenlight-core-") as d:
                (pathlib.Path(d) / "ci.yml").write_text(text)
                p = subprocess.run([support.PYTHON, "tests/ci/check_core_groups.py", f"{d}/ci.yml"], cwd=ROOT, env={"PYTHONPATH": "core:tests/core", "PATH": "/usr/bin:/bin"}, capture_output=True, text=True)
            self.assertEqual((p.returncode, p.stderr), (int(bool(said)), said))

    def test_each_job_is_about_one_thing(self):
        self.assertEqual(set(JOBS), {"contracts", "lint", "harness-ubuntu", "harness-macos", "core", "dashboard"})
        where = {what: {name for name, text in JOBS.items() if re.search(rf"^ +(?:- )?run: (?!shellcheck).*{re.escape(what)}", text, re.M)} for what in ("run_core_group.py", "legacy-e2e.sh", "findings-xfail.sh", "checks-unit.sh", "playwright test", "check_browser_tests.py")}
        self.assertEqual(where, {"run_core_group.py": {"core"}, "legacy-e2e.sh": {"harness-ubuntu", "harness-macos"}, "findings-xfail.sh": {"harness-ubuntu", "harness-macos"}, "checks-unit.sh": {"harness-ubuntu"}, "playwright test": {"dashboard"}, "check_browser_tests.py": {"dashboard"}})

    def test_ci_only_reads(self):
        """A read-only token that no job widens, none left in the checkout, and no action but the one, by its commit."""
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

    def test_what_ci_installs(self):
        """Only for the browser tests: one package with its two parts, each by its digest, and the browser that they name. None of it runs a script of its own, and nothing is fetched because it is missing."""
        asks = r"\b(?:npm|npx|yarn|pnpm|corepack|pip3?|pipx|apt|apt-get|snap|brew|curl|wget|sudo|docker)\b.*"
        self.assertEqual(re.findall(asks, CI), re.findall(asks, JOBS["dashboard"]))
        self.assertEqual([" ".join(line.split()[:4]) for line in re.findall(asks, CI)], ["npm ci --ignore-scripts --no-audit", "npx --no playwright install", "npx --no playwright test"])
        self.assertRegex(JOBS["dashboard"], r"sha256sum \| tee /dev/stderr \| grep -x '[0-9a-f]{64}  -'")
        named, lock = (json.loads((ROOT / "dashboard" / name).read_text(encoding="utf-8")) for name in ("package.json", "package-lock.json"))
        (name, version), = named["devDependencies"].items()
        self.assertRegex(version, r"^\d+\.\d+\.\d+$")
        self.assertEqual((name, set(named) & {"dependencies", "optionalDependencies", "peerDependencies", "overrides", "workspaces"}), ("@playwright/test", set()))
        parts = {at.removeprefix("node_modules/"): p for at, p in lock["packages"].items() if at}
        self.assertEqual({at: p["version"] for at, p in parts.items()}, dict.fromkeys(("@playwright/test", "playwright", "playwright-core"), version))
        for at, p in parts.items():
            with self.subTest(at):
                self.assertRegex(p["integrity"], r"^sha512-[\w+/]{86}==$")  # npm says nothing about one that has none
                self.assertEqual((p["resolved"], p.get("hasInstallScript")), (f"https://registry.npmjs.org/{at}/-/{at.rpartition('/')[2]}-{version}.tgz", None))

    def test_every_browser_test_ran(self):
        """What Playwright calls a success can have a test that did not run, did not pass, or passed only when it was tried again. The reports have the form that it writes."""
        def ran(line=1, *results, column=1, at="a.spec.js", times=1):
            return {"title": "it", "file": at, "line": line, "column": column, "tests": [{"results": [{"status": s} for s in results or ("passed",)]}] * times}
        written = 'test("one", () => {});\n  /a/.test("a"); my.test("b"); latest("c");  // what a test is. It is this (or not)\ntest("two", async ({ page }) => {});\n'
        one, two, form = ran(), ran(3), 'is not `test("text", …)` at the start of a line, and nobody looks for another form'
        for what, specs, more, said in (
                ("all of them", [one], {}, []),
                ("one was not found", [], {}, ["tests/a.spec.js:1:1 is written there and did not run"]),
                ("one is skipped", [ran(1, "skipped")], {}, ["tests/a.spec.js:1:1 did not run once and pass: skipped"]),
                ("one is expected to fail", [ran(1, "failed")], {}, ["tests/a.spec.js:1:1 did not run once and pass: failed"]),
                ("one passes in the second try", [ran(1, "failed", "passed")], {}, ["tests/a.spec.js:1:1 did not run once and pass: failed, passed"]),
                ("one began and nobody knows how it ended", [{**one, "tests": [{"results": []}]}], {}, ["tests/a.spec.js:1:1 did not run once and pass: nothing"]),
                ("one ran twice", [ran(times=2)], {}, ["tests/a.spec.js:1:1 ran 2 times"]),
                ("one ran twice, and is there twice", [one, one], {}, ["tests/a.spec.js:1:1 ran 2 times"]),
                ("one ran never", [ran(times=0)], {}, ["tests/a.spec.js:1:1 ran 0 times"]),
                ("one with another name for `test`", [one, ran(9)], {}, ["tests/a.spec.js:9:1 ran, and there is no `test(` there"]),
                ("a file where nobody looks", [one], {"tests/b.js": 'test("four", () => {});', "tests/d.spec.JS": 'test("five", f)', "ui/c.mjs": '\ntest("six", f)'}, [f"{at}:1 is written there and did not run" for at in ("tests/b.js:1", "tests/d.spec.JS:1", "ui/c.mjs:2")]),
                ("a title with marks in it", [one], {"tests/b.js": r'test("it says \"Live\"", f)'}, ["tests/b.js:1:1 is written there and did not run"]),
                *((f"another form: {text}", [one], {"tests/b.js": f"\n{text}"}, [f"tests/b.js:2 {form}"]) for text in (
                    ' test("a", f)', 'test ("a", f)', 'test(`a`, f)', "test(a, f)", 'test("a" + b, f)', 'for (const a of []) test("a", f)', 'test.skip("a", f)', 'test .only("a", f)', 'test.\n  fixme("a", f)', 'test.describe("a", f)', 'test.describe.serial(a, f)', "test.skip()")),
                ("what is of others", [one], {"node_modules/x/x.js": 'test("seven", f)', "test-results/note.txt": 'test("eight", f)'}, [])):
            with self.subTest(what), tempfile.TemporaryDirectory(prefix="greenlight-core-") as d:
                for at, text in {"tests/a.spec.js": written, **more}.items():
                    (pathlib.Path(d) / at).parent.mkdir(parents=True, exist_ok=True)
                    (pathlib.Path(d) / at).write_text(text)
                report = {"config": {"rootDir": f"{d}/tests"}, "errors": [], "suites": [{"title": "a.spec.js", "specs": specs, "suites": [{"title": "more", "specs": [two]}]}]}
                self.assertEqual(check_browser_tests.problems(report, pathlib.Path(d)), said)
        with tempfile.TemporaryDirectory(prefix="greenlight-core-") as d:
            empty = {"config": {"rootDir": f"{d}/tests"}, "errors": [], "suites": []}
            self.assertEqual(check_browser_tests.problems(empty, pathlib.Path(d)), ["there is no browser test"])
            self.assertEqual(check_browser_tests.problems({**empty, "errors": [{"message": "x"}]}, pathlib.Path(d)), ["something went wrong outside of a test", "there is no browser test"])

    def test_the_step_that_looks_at_the_browser_tests(self):
        """As CI runs it. Without a report nobody knows what ran."""
        run = re.search(r"run: '(.*check_browser_tests\.py .*)'$", CI, re.M)[1]
        self.assertIn(re.search(r"PLAYWRIGHT_JSON_OUTPUT_FILE=(\S+)", JOBS["dashboard"])[1], run)
        with tempfile.TemporaryDirectory(prefix="greenlight-core-") as d:
            for text in (None, "", "{}", '{"config": {"rootDir": "/"}, "errors": [], "suites": []}'):
                with self.subTest(text):
                    if text is not None:
                        (pathlib.Path(d) / "browser-tests.json").write_text(text)
                    p = subprocess.run(["/bin/bash", "-e", "-c", run], cwd=ROOT, env={"PY": support.PYTHON, "RUNNER_TEMP": d, "PATH": "/usr/bin:/bin"}, capture_output=True, text=True)
                    self.assertEqual(p.returncode, 1, p.stderr)

    def test_the_checks_to_require_are_written_down(self):
        """Whoever protects the main branch copies this list. A job that is not in it could fail and be merged."""
        names, (systems, groups) = set(), (re.search(rf"^ +{what}: \[(.*)\]$", JOBS["core"], re.M)[1].split(", ") for what in ("system", "group"))
        for job, text_ in JOBS.items():
            shown = (re.search(r"^    name: (.*)$", text_, re.M) or [None, job])[1]  # as GitHub shows it
            names |= {shown.replace("${{ matrix.system }}", system).replace("${{ matrix.group }}", group) for system in systems for group in groups}
        self.assertEqual(len(names), 15)
        text = (ROOT / "docs/testing.md").read_text(encoding="utf-8")
        self.assertEqual(set(re.search(r"### Checks to require\n.*?```text\n(.*?)```", text, re.S)[1].splitlines()), names)


class Harmless(unittest.TestCase):
    """A test can be wrong, and so can the core that it tests. Neither fills the disk, and neither ends a process of somebody else."""

    @staticmethod
    def code(*names):
        """{path: text} of the programs of these directories, and not of what is written about them."""
        found = (p for n in names for p in ([ROOT / n] if (ROOT / n).is_file() else (ROOT / n).rglob("*")))
        return {str(p.relative_to(ROOT)): p.read_text(encoding="utf-8") for p in found if p.is_file() and "__pycache__" not in p.parts and p.suffix in ("", ".py", ".sh", ".yml", ".js") and p.name != "test_groups.py"}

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
            # one program that starts no other: that one could still make its file when this one is gone and the directory is deleted (#87)
            writes = subprocess.Popen([support.PYTHON, "-I", "-c", "import pathlib, sys, time\nfor i in range(3000):\n    pathlib.Path(sys.argv[1], str(i)).write_bytes(bytes(1000))\n    time.sleep(0.01)", d])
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
        for name, text in self.code("tests", "examples", "dashboard/tests", "dashboard/ui").items():
            for line in text.splitlines():
                with self.subTest(name, line=line.strip()[:120]):
                    self.assertNotRegex(line, r"\byes\b(?!( '')? \| head -c \d)(?=( '')?\s*[|>;&])|/dev/u?random")
                    self.assertEqual(line.count("/dev/zero"), len(re.findall(r"head -c \d+ /dev/zero", line)))
                    for body in re.findall(r"\b(?:while true|while :|until false); do (.*?)done", line):  # a loop without end only waits
                        self.assertRegex(body, r"^sleep [\d.]+; $")

    def test_nobody_is_ended_by_name(self):
        """A name, a pattern or everybody are of others too. The core ends one process at a time, in one place, which looks at who it is."""
        code = self.code("core", "bin", "lib", "scripts", "tests", "examples", "greenlight.sh", ".github", "dashboard/tests", "dashboard/ui", "dashboard/playwright.config.js")
        self.assertIn("core/greenlight_core/supervisor.py", code)
        for name, text in code.items():
            for n, line in enumerate(text.splitlines(), 1):
                with self.subTest(f"{name}:{n}"):
                    self.assertNotRegex(line, r"\b(pkill|killall|killall5|killpg|taskkill)\b|\bkill (-\S+ )*(-- )?-1\b|os\.kill\(\s*(-|\d)")  # nor by a number that somebody made up
            if name.startswith("core/") and not name.endswith("/supervisor.py"):
                self.assertNotRegex(text, r"os\.kill|send_signal|\.terminate\(|\.kill\(")
