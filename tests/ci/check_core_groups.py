"""The groups in which CI runs the core suite are together the whole of it, each test once, and nothing else in the workflow changed without this file.

`check_core_groups.py [workflow]` says what is wrong and ends with 1. CI runs it in `lint`, which does not depend on the groups: a change of the lists cannot take it away.

The lists of files are for everybody to change. The rest of the workflow decides whether a list runs at all, and GitHub counts what is skipped as passed: so a person looks at each change of it,
and writes its new digest here. The cases are in tests/core/test_groups.py.
"""
import collections
import hashlib
import pathlib
import re
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
REVIEWED = "6cbd528542cf914e4beefe77216d4a261c7e88d924ded917f22657e5b2252758"  # of the workflow without its lists
LISTS = re.compile(r"^( +- group: (\d+)\n +modules:)(.*)$", re.M)


def ids(suite):
    return [i for t in suite for i in (ids(t) if isinstance(t, unittest.TestSuite) else [t.id()])]


def problems(workflow, tests=ROOT / "tests") -> list[str]:
    out, now = [], hashlib.sha256(LISTS.sub(r"\1", workflow).encode()).hexdigest()
    if now != REVIEWED:
        out.append(f"the workflow is not the one that was looked at with this guard. Look at whether every job, step and test still runs, and whose failure counts. Then REVIEWED is {now}")
    files = {n: names.split() for _, n, names in LISTS.findall(workflow)}
    out += [f"group {n} has no files" for n, names in files.items() if not names]  # unittest without a name can pass without a test
    here = str(ROOT / "tests/core")
    whole = ids(unittest.TestLoader().discover(here, top_level_dir=here))
    ran = collections.Counter(i for names in files.values() if names for i in ids(unittest.TestLoader().loadTestsFromNames(names)))
    out += [f"{i} is in no group" for i in whole if not ran[i]]
    out += [f"{i} is in the groups {n} times" for i, n in ran.items() if n > 1]
    out += [f"{i.removeprefix('unittest.loader._FailedTest.')} is in a group, and is no test" for i in ran if i not in set(whole)]
    return out + [f"{p.relative_to(tests)} is where nobody looks for tests: they are in tests/core" for p in sorted(tests.rglob("test_*.py")) if p.parent != tests / "core"]


if __name__ == "__main__":
    wrong = problems(pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    print(*wrong or ["every test of the core is in one group, and the workflow is the one that was looked at"], sep="\n", file=sys.stderr if wrong else sys.stdout)
    sys.exit(bool(wrong))
