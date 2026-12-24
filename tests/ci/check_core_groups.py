"""The groups in which CI runs the core suite are together the whole of it, each test once, and each group has a job on Ubuntu and on macOS.

`check_core_groups.py [workflow]` says what is wrong and ends with 1. CI runs it in `lint`, which does not depend on the groups: a change of the lists cannot take it away.
Its cases are in tests/core/test_groups.py.
"""
import collections
import pathlib
import re
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
SYSTEMS = ["ubuntu", "macos"]
COMMAND = "-m unittest -v ${{ matrix.modules }}\n"


def ids(suite):
    return [i for t in suite for i in (ids(t) if isinstance(t, unittest.TestSuite) else [t.id()])]


def problems(workflow) -> list[str]:
    job = re.search(r"^  core:\n(.*?)(?=^  \S|\Z)", workflow, re.M | re.S)
    if not job:
        return ["there is no job `core`"]
    job, out = job[1], []
    systems, numbers = (re.findall(r"[\w-]+", found[1]) if (found := re.search(rf"^ +{what}: \[(.*)\]$", job, re.M)) else [] for what in ("system", "group"))
    files = {n: names.split() for n, names in re.findall(r"^ +- group: (\d+)\n +modules:(.*)$", job, re.M)}
    if systems != SYSTEMS:
        out.append(f"the core suite has to run on {' and '.join(SYSTEMS)}, and runs on {' and '.join(systems) or 'nothing'}")
    out += [f"group {n} has no files" for n in numbers if not files.get(n)]  # unittest without a name can pass without a test
    out += [f"group {n} has no job" for n in files if n not in numbers]
    if workflow.count("-m unittest") != 1:
        out.append("the core suite is started more than once, or never")
    if COMMAND not in job:
        out.append("a job does not run the files of its group")
    out += [f"`{word}` can leave a group out, or hide that it failed" for word in ("continue-on-error", "exclude:") if word in job]
    if re.search(r"^    if:", job, re.M):
        out.append("the job `core` has a condition")
    here = str(ROOT / "tests/core")
    whole = ids(unittest.TestLoader().discover(here, top_level_dir=here))
    ran = collections.Counter(i for names in files.values() for i in ids(unittest.TestLoader().loadTestsFromNames(names)))
    out += [f"{i} is in no group" for i in whole if not ran[i]]
    out += [f"{i} is in the groups {n} times" for i, n in ran.items() if n > 1]
    out += [f"{i.removeprefix('unittest.loader._FailedTest.')} is in a group, and is no test" for i in ran if i not in set(whole)]
    return out


if __name__ == "__main__":
    wrong = problems(pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    print(*wrong or ["every test of the core is in one group, and each group has its jobs"], sep="\n", file=sys.stderr if wrong else sys.stdout)
    sys.exit(bool(wrong))
