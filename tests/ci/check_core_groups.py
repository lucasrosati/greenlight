"""The groups in which CI runs the core suite are together the whole of it, each test once, and each group has a job on Ubuntu and on macOS that really runs it.

`check_core_groups.py [workflow]` says what is wrong and ends with 1. CI runs it in `lint`, which does not depend on the groups: a change of the lists cannot take it away.
What decides that a test runs has exactly the form below. Whoever needs another one changes it here too, on purpose. The cases are in tests/core/test_groups.py.
"""
import collections
import pathlib
import re
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
HEAD = ("    name: core-${{ matrix.system }} (${{ matrix.group }})\n", "    runs-on: ${{ matrix.system }}-latest\n")
# GitHub adds the `modules` of an entry to every job of its group. An entry with any other key could replace them on one system only
MATRIX = re.compile(r"    strategy:\n      fail-fast: false\n      matrix:\n        system: \[ubuntu, macos\]\n        group: \[(\d+(?:, \d+)*)\]\n        include:\n"
                    r"((?:          - group: \d+\n            modules:.*\n)+)    steps:\n")
RUNS = '        run: PYTHONPATH=core:tests/core "$PY" -W error::ResourceWarning -m unittest -v ${{ matrix.modules }}\n'
GUARD = '        run: PYTHONPATH=core:tests/core "$PY" tests/ci/check_core_groups.py\n      - name: '
IF = ["if: matrix.system == 'macos'"]  # of the step that looks at the bash of macOS


def ids(suite):
    return [i for t in suite for i in (ids(t) if isinstance(t, unittest.TestSuite) else [t.id()])]


def problems(workflow) -> list[str]:
    jobs = dict(re.findall(r"^  ([\w-]+):\n(.*?)(?=^  \S|\Z)", workflow.partition("\njobs:\n")[2], re.M | re.S))
    if not (job := jobs.get("core")):
        return ["there is no job `core`"]
    out = [f"the job `core` does not have the line `{line.strip()}`: its runs-on or its name is another one" for line in HEAD if line not in job]
    if not re.search(r"^      - name: [^\n]*\n" + re.escape(RUNS) + r"\Z", job, re.M):
        out.append("the last step of `core` is not the one that runs the files of its group, and nothing else")
    if workflow.count("-m unittest") != 1:
        out.append("the core suite is started more than once, or never")
    if GUARD not in jobs.get("lint", ""):
        out.append("`lint` does not run this guard")
    if re.findall(r"^ +(?:- )?(if:.*)$", workflow, re.M) != IF:
        out.append("there is an `if:` that is not known here: what it skips counts as passed")
    out += [f"`{word}` can hide that something failed, or did not run" for word in ("continue-on-error", "needs:", "defaults:", "|| true") if word in workflow]
    if not (matrix := MATRIX.search(job)):
        return [*out, "the matrix of `core` has another form than the one that is checked here"]
    numbers, entries = matrix[1].split(", "), re.findall(r"- group: (\d+)\n +modules:(.*)\n", matrix[2])
    files = [names.split() for _, names in entries]
    for n in sorted({*numbers, *(n for n, _ in entries)}):
        if numbers.count(n) != 1 or [bool(names.split()) for m, names in entries if m == n] != [True]:  # unittest without a name can pass without a test
            out.append(f"group {n} does not have its files once and its jobs once")
    here = str(ROOT / "tests/core")
    whole = ids(unittest.TestLoader().discover(here, top_level_dir=here))
    ran = collections.Counter(i for names in files if names for i in ids(unittest.TestLoader().loadTestsFromNames(names)))
    out += [f"{i} is in no group" for i in whole if not ran[i]]
    out += [f"{i} is in the groups {n} times" for i, n in ran.items() if n > 1]
    out += [f"{i.removeprefix('unittest.loader._FailedTest.')} is in a group, and is no test" for i in ran if i not in set(whole)]
    return out


if __name__ == "__main__":
    wrong = problems(pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    print(*wrong or ["every test of the core is in one group, and each group has its jobs"], sep="\n", file=sys.stderr if wrong else sys.stdout)
    sys.exit(bool(wrong))
