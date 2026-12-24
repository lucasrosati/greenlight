"""The suite itself: CI runs it on macOS in groups (`core-macos` in ci.yml), which together are the whole of it, and it cannot harm the computer it runs on (docs/testing.md)."""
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


def ids(suite):
    return [i for t in suite for i in (ids(t) if isinstance(t, unittest.TestSuite) else [t.id()])]


class Groups(unittest.TestCase):
    maxDiff = None  # name every test that is left out

    def test_every_test_is_in_exactly_one_group(self):
        groups = re.findall(r"^ +modules: (\S.*)$", CI, re.M)
        self.assertEqual(len(groups), CI.count("- group: "))  # with no names, unittest can pass without a test
        named = " ".join(groups).split()
        here = str(ROOT / "tests/core")
        whole = unittest.TestLoader().discover(here, top_level_dir=here)
        self.assertCountEqual(ids(unittest.TestLoader().loadTestsFromNames(named)), ids(whole))
        self.assertIn('-m unittest -v ${{ matrix.modules }}\n', CI)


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
