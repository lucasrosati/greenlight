"""Run files of the core suite, as `python -m unittest -v` does, and fail if any `def test…` in them did not run exactly once.

`run_core_group.py test_canon test_schema`

unittest says nothing about a test that it does not find or that does not begin, and OK for a skipped one. Some tests have nothing to test on one of the two systems, and run on the other: those are named here. Any other one that is skipped in CI may run nowhere,
for example because both machines lack the same program. So a person looks at it. The cases are in tests/core/test_groups.py.

The classes run in a few processes at once, because most of a test is waiting for one program after another. Each process takes the next class when it is done with one. What they say is shown when all have ended; before that, there is only which test began.
"""
import collections
import contextlib
import functools
import itertools
import json
import os
import pathlib
import signal
import subprocess
import sys
import tempfile
import unittest
import warnings

from check_core_groups import found_in

SKIPPED = {
    "darwin": {
        "test_discover.Untrusted.test_a_name_that_is_not_utf8",
        "test_onboarding.Settling.test_a_filesystem_without_flags_has_none_and_a_failure_is_a_failure",
        "test_providers.Attempt.test_a_host_that_would_take_a_copy_all_the_same",
        "test_providers.Children.test_who_hides_in_every_way",
        "test_providers.Supervisor.test_a_system_with_few_numbers",
        "test_providers.Supervisor.test_whoever_no_look_at_the_table_shows",
    },
    "linux": {
        "test_executables.Rule.test_another_spelling_of_a_repository",
        "test_onboarding.Brownfield.test_a_file_that_may_not_be_replaced_is_refused_before_anything_is_written",
        "test_onboarding.Brownfield.test_a_new_file_that_could_not_be_read_again_is_not_put_in_place",
        "test_onboarding.Brownfield.test_another_spelling_of_the_name_is_the_same_file",
        "test_onboarding.Raced.test_an_acl_set_in_the_last_instant_is_found",
        "test_onboarding.Rollback.test_a_flag_of_the_whole_acl_is_a_permission_too",
        "test_onboarding.Settling.test_a_flag_set_meanwhile_is_an_edit",
        "test_onboarding.Settling.test_an_acl_that_cannot_be_read_is_an_error",
        "test_providers.Children.test_one_look_that_shows_nobody_is_not_enough",
        "test_providers.Children.test_somebody_who_kept_only_an_output",
        "test_providers.Supervisor.test_a_process_of_which_nothing_is_said",
        "test_providers.Supervisor.test_somebody_new_of_whom_nothing_is_said",
    },
}
WORK = "--work"  # what `run` says to the processes that it starts
GO = "go"  # the file that is there as long as tests may begin
MOST = 4  # processes at once, also on a computer that has more cores and other work to do


class Result(unittest.TextTestResult):
    """It also knows which tests began, and says so at once."""
    over = staticmethod(lambda: False)  # whether no other test may begin

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.ran = collections.Counter()

    def startTest(self, test):
        super().startTest(test)
        self.ran[test.id()] += 1
        os.write(2, f"began {test.id()}\n".encode())  # one write, so that two processes do not mix their lines


class Drawn(unittest.TestSuite):
    """The classes that this process gets: the next one is in the pipe that all of them read. One suite, so that a module keeps what it made for its next class."""
    _cleanup = False  # it has no list of tests, and forgets each itself

    def __init__(self, classes, queue):
        super().__init__()
        self.classes, self.queue = classes, queue

    def __iter__(self):
        while one := os.read(self.queue, 4):
            tests = self.classes[int.from_bytes(one)]
            while tests:
                if Result.over():
                    return
                test = tests.pop(0)
                test.run = functools.partial(self.unless_over, test.run)  # asked again when its class is prepared, which can take long
                yield test
                del test.run, test  # with all that it holds, as a suite does it

    @staticmethod
    def unless_over(run, result):
        return result if Result.over() else run(result)


def flat(suite):
    if type(suite) is not unittest.TestSuite:  # what it does besides running its tests would be lost
        sys.exit(f"{type(suite).__name__} is a suite of its own, and only its tests would run")
    for t in suite:
        yield from flat(t) if isinstance(t, unittest.BaseTestSuite) else (t,)


def work(classes, queue, parent, report):
    """One of the processes: its tests, and then what it has to say. No other test begins when one of them lost the disk (support.DiskLost), or the program that waits for them is gone."""
    go = report.with_name(GO)
    Result.over = staticmethod(lambda: not go.exists() or os.getppid() != parent)
    os.set_inheritable(queue, False)  # it is for no program that a test starts
    with report.with_suffix(".txt").open("w", encoding="utf-8", errors="backslashreplace") as said:
        result = unittest.TextTestRunner(said, verbosity=2, resultclass=Result).run(Drawn(classes, queue))
    report.write_text(json.dumps({"ran": result.ran, "skipped": [t.id() for t, _ in result.skipped], "good": result.wasSuccessful() and not result.expectedFailures}))


def run(names, classes, out):
    """[what each process has to say, or why it does not count]: how it ended counts too, because a test can leave something for the end of the program.

    Each is this program once more, and no fork: on macOS a fork cannot do everything that a program can (#58)."""
    signal.setitimer(signal.ITIMER_REAL, 0)  # each of them looks at the disk (support.contain), and ends what it started. This one would only end them
    (out / GO).touch()
    queue, last = os.pipe()
    reports = [out / f"{n}.json" for n in range(min(max(os.cpu_count() or 1, 2), MOST, len(classes)))]
    workers = [subprocess.Popen([sys.executable, *(f"-W{w}" for w in sys.warnoptions), __file__, WORK, str(queue), str(os.getpid()), str(report), *names], pass_fds=[queue]) for report in reports]
    os.close(queue)
    with contextlib.suppress(BrokenPipeError):  # nobody reads any more: how they ended says why
        os.write(last, b"".join(n.to_bytes(4) for n in range(len(classes))))  # they read already, so it does not matter how much a pipe holds
    os.close(last)
    ended = [p.wait() for p in workers]
    for report in reports:
        said = report.with_suffix(".txt")
        sys.stderr.write(said.read_text(encoding="utf-8") if said.exists() else "")
    return [f"a process of the tests ended with {code}" if code else json.loads(report.read_text()) if report.exists() else "a test ended the program" for report, code in zip(reports, ended)]


if __name__ == "__main__":
    names, temp = sys.argv[1:], os.environ.get("RUNNER_TEMP")
    mine = names[1:4] if names[:1] == [WORK] else None
    names = names[4:] if mine else names
    files = {name: [f for d in sys.path if (f := pathlib.Path(d, f"{name}.py")).is_file()] for name in names}
    if gone := [name for name, found in files.items() if not found]:
        sys.exit(f"no such file of tests: {' '.join(gone)}")
    there = collections.Counter(i for found in files.values() for i in found_in(found[0]))
    warnings.filterwarnings("error", "It is deprecated to return a value", DeprecationWarning)  # an `async def` or a `yield` in a TestCase: the test did not begin
    try:
        classes = [list(tests) for _, tests in itertools.groupby(flat(unittest.TestLoader().loadTestsFromNames(names)), type)]
        if mine:
            sys.exit(work(classes, int(mine[0]), int(mine[1]), pathlib.Path(mine[2])))
    except KeyboardInterrupt:  # from the first file that is loaded to the last word of the report
        if mine:
            pathlib.Path(mine[2]).with_name(GO).unlink(missing_ok=True)  # and not a new file: there may be no room for one
        raise
    with tempfile.TemporaryDirectory(prefix="greenlight-core-") as out:
        results = run(names, classes, pathlib.Path(out))
    if lost := [r for r in results if isinstance(r, str)]:
        sys.exit("\n".join(lost))
    ran = sum((collections.Counter(r["ran"]) for r in results), collections.Counter())
    wrong = [f"{i} is there {there[i]} times and ran {ran[i]} times" for i in sorted({*there, *ran}) if (there[i], ran[i]) != (1, 1)]
    wrong += [f"{i} was skipped. Does it run on the other system? Then it belongs in SKIPPED" for i in sorted({i for r in results for i in r["skipped"]} - SKIPPED[sys.platform])]
    wrong += [] if there else ["there is no test in these files"]
    print(f"{ran.total()} tests in {len(results)} processes", *wrong, sep="\n")
    if temp:
        pathlib.Path(temp, "finished").touch()  # the step in ci.yml wants it: whoever ends the program with 0 does not come here
    sys.exit(bool(wrong) or not all(r["good"] for r in results))
