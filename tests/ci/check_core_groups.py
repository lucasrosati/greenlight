"""The groups in which CI runs the core suite are together the whole of it, each test once, and nothing else in the workflow changed without this file.

`check_core_groups.py [workflow]` says what is wrong and ends with 1. CI runs it in `lint`, which does not depend on the groups: a change of the lists cannot take it away.

The lists of files are for everybody to change. The rest of the workflow decides whether a list runs at all, and GitHub counts what is skipped as passed: so a person looks at each change of it,
and writes its new digest here. The cases are in tests/core/test_groups.py.
"""
import ast
import collections
import functools
import hashlib
import pathlib
import re
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
REVIEWED = "9b07c56270f5d2170c3ba9f46630b23b674f1bb130b432344d0e303edb7f08f1"  # of the workflow without its lists
LISTS = re.compile(r"^( +- group: (\d+)\n +modules:)(.*)$", re.M)


def ids(suite):
    return [i for t in suite for i in (ids(t) if isinstance(t, unittest.TestSuite) else [t.id()])]


def written(node, at, inside=False):
    """The name of each `def test…` in a program, as unittest would call it. A class that a test makes for itself is not looked at, and a hook that chooses tests is not wanted."""
    for child in ast.iter_child_nodes(node):
        if isinstance(child, ast.ClassDef) and not inside:
            yield from written(child, f"{at}.{child.name}")
        elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if child.name.startswith(("test", "load_tests")):
                yield f"{at}.{child.name}"
            yield from written(child, f"{at}.{child.name}", inside or child.name.startswith("test"))
        elif not isinstance(child, ast.ClassDef):
            yield from written(child, at, inside)


@functools.cache
def found_in(path):
    return list(written(ast.parse(path.read_bytes()), path.stem))


def problems(workflow, tests=ROOT / "tests") -> list[str]:
    out, now = [], hashlib.sha256(LISTS.sub(r"\1", workflow).encode()).hexdigest()
    if now != REVIEWED:
        out.append(f"the workflow is not the one that was looked at with this guard. Look at whether every job, step and test still runs, and whose failure counts. Then REVIEWED is {now}")
    files = {n: names.split() for _, n, names in LISTS.findall(workflow)}
    out += [f"group {n} has no files" for n, names in files.items() if not names]  # unittest without a name can pass without a test
    suite = {p.stem for p in (tests / "core").glob("test_*.py") if p.stem.isidentifier()}
    named = collections.Counter(n for names in files.values() for n in names)
    out += [f"{n} is in no group" for n in sorted(suite - set(named))]
    out += [f"{n} is in the groups {times} times" for n, times in named.items() if times > 1]
    out += [f"{n} is in a group, and is no file of tests in tests/core" for n in named if n not in suite]
    code = {p: found_in(p) for p in sorted(tests.rglob("*.py"))}
    found = {p for p in code if p.parent == tests / "core" and p.stem in suite}
    out += [f"{p.stem} has no test" for p in code if p in found and not code[p]]
    there = collections.Counter(i for p in found for i in code[p])
    runs = collections.Counter()
    for name in sorted(suite):
        try:
            runs.update(ids(unittest.TestLoader().loadTestsFromNames([name])))
        except SystemExit:
            out.append(f"{name} ends the program: no test runs")
    out += [f"{i} is there {there[i]} times and runs {runs[i]} times" for i in sorted({*there, *runs}) if (there[i], runs[i]) != (1, 1)]  # an inherited one is not there
    return out + [f"{p.relative_to(tests)} is where nobody looks for tests: they are in tests/core/test_<name>.py" for p in code if p not in found and (code[p] or p.name.lower().startswith("test"))]


if __name__ == "__main__":
    wrong = problems(pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    print(*wrong or ["every test of the core is in one group, and the workflow is the one that was looked at"], sep="\n", file=sys.stderr if wrong else sys.stdout)
    sys.exit(bool(wrong))
