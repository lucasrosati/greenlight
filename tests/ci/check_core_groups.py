"""The groups in which CI runs the core suite are together the whole of it, each test once, and nothing else in the workflow changed without this file.

`check_core_groups.py [workflow]` says what is wrong and ends with 1. CI runs it in `lint`, which does not depend on the groups: a change of the lists cannot take it away.

The lists of files are for everybody to change. The rest of the workflow decides whether a list runs at all, and GitHub counts what is skipped as passed: so a person looks at each change of it,
and writes its new digest here. The cases are in tests/core/test_groups.py.
"""
import ast
import collections
import hashlib
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
REVIEWED = "8385d1ae3e7372d138e4cb9331e9547f0c2207944a5d2b27f7c02ec10ec6a2fb"  # of the workflow without its lists
LISTS = re.compile(r"^( +- group: (\d+)\n +modules:)(.*)$", re.M)


def written(node, at):
    """The name of each `def test…` in a program, as unittest would call it, wherever it is."""
    for child in ast.iter_child_nodes(node):
        name = f"{at}.{child.name}" if isinstance(child, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) else at
        if name != at and not isinstance(child, ast.ClassDef) and child.name.startswith("test"):
            yield name
        yield from written(child, name)


def found_in(path):
    return list(written(ast.parse(path.read_bytes()), path.stem))


def problems(workflow, root=ROOT) -> list[str]:
    out, now = [], hashlib.sha256(LISTS.sub(r"\1", workflow).encode()).hexdigest()
    if now != REVIEWED:
        out.append(f"the workflow is not the one that was looked at with this guard. Look at whether every job, step and test still runs, and whose failure counts. Then REVIEWED is {now}")
    files = {n: names.split() for _, n, names in LISTS.findall(workflow)}
    out += [f"group {n} has no files" for n, names in files.items() if not names]  # unittest without a name can pass without a test
    suite = {p.stem for p in (root / "tests/core").glob("test_*.py") if p.stem.isidentifier()}
    named = collections.Counter(n for names in files.values() for n in names)
    out += [f"{n} is in no group" for n in sorted(suite - set(named))]
    out += [f"{n} is in the groups {times} times" for n, times in named.items() if times > 1]
    out += [f"{n} is in a group, and is no file of tests in tests/core" for n in named if n not in suite]
    places = [*root.glob("*"), *(root / "core").rglob("*"), *(root / "tests").rglob("*")]  # there is no other Python in the repository, and the rest can be private
    code = {p: found_in(p) if p.suffix == ".py" else [] for p in sorted(places) if p.is_file() and "__pycache__" not in p.parts}
    known = {root / f"tests/core/{n}.py" for n in suite}
    out += [f"{p.stem} has no test" for p in code if p in known and not code[p]]
    return out + [f"{p.relative_to(root)} is where nobody looks for tests: they are in tests/core/test_<name>.py" for p in code if p not in known and (code[p] or p.name.lower().startswith("test"))]


if __name__ == "__main__":
    wrong = problems(pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    print(*wrong or ["every test of the core is in one group, and the workflow is the one that was looked at"], sep="\n", file=sys.stderr if wrong else sys.stdout)
    sys.exit(bool(wrong))
