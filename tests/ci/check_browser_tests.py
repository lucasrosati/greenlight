"""Every browser test that is written in dashboard/ ran once and passed, says the report of Playwright.

`check_browser_tests.py <report>`, which is what `playwright test --reporter=json` wrote

Playwright says nothing about a test that it does not find, and ends with 0 when one is skipped, is expected to fail, or passes when it is tried again. A test is written as `test("text", …)` at the start of a line, and in no other form: so each is one test, and a loop cannot make some of which one is missing. The cases are in tests/core/test_groups.py.
"""
import collections
import json
import pathlib
import re
import sys

DASHBOARD = pathlib.Path(__file__).resolve().parents[2] / "dashboard"
CALL = r"(?<![.\w$])test(?:\s*\.\s*\w+)*\s*\("  # of `test`, or of anything that it has
TEST = r'(?m)^test\("(?:[^"\\\n]|\\.)*",'  # with the same text twice Playwright refuses the file


def lines(what, dashboard):
    """`file:line` of each, in every program that is there."""
    for p in sorted(dashboard.rglob("*")):
        if re.fullmatch(r"\.[cm]?[jt]sx?", p.suffix.lower()) and "node_modules" not in p.parts:
            text = p.read_text(encoding="utf-8")
            yield from (f"{p.relative_to(dashboard)}:{text.count(chr(10), 0, m.start()) + 1}" for m in re.finditer(what, text))


def specs(suites):
    for s in suites:
        yield from s.get("specs", [])
        yield from specs(s.get("suites", []))


def problems(report, dashboard=DASHBOARD) -> list[str]:
    dashboard, times, out = dashboard.resolve(), collections.Counter(), ["something went wrong outside of a test"] if report["errors"] else []
    for s in specs(report["suites"]):
        at = f"{(pathlib.Path(report['config']['rootDir']) / s['file']).resolve().relative_to(dashboard)}:{s['line']}:{s['column']}"
        times[at] += len(s["tests"])
        for t in s["tests"]:
            how = [r["status"] for r in t["results"]]
            if how != ["passed"]:
                out.append(f"{at} did not run once and pass: {', '.join(how) or 'nothing'}")
    there, ran = {f"{at}:1" for at in lines(TEST, dashboard)}, set(times)
    out += [f"{at} ran {n} times" for at, n in times.items() if n != 1]
    out += [f"{at} is written there and did not run" for at in sorted(there - ran)]
    out += [f"{at} ran, and there is no `test(` there" for at in sorted(ran - there)]
    other = collections.Counter(lines(CALL, dashboard)) - collections.Counter(lines(TEST, dashboard))
    out += [f'{at} is not `test("text", …)` at the start of a line, and nobody looks for another form' for at in other]
    return out + ([] if there else ["there is no browser test"])


if __name__ == "__main__":
    wrong = problems(json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8")))
    print(*wrong or ["every browser test that is written ran once and passed"], sep="\n", file=sys.stderr if wrong else sys.stdout)
    sys.exit(bool(wrong))
