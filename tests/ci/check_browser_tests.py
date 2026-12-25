"""Every browser test that is written in dashboard/ ran once and passed, says the report of Playwright.

`check_browser_tests.py <report>`, which is what `playwright test --reporter=json` wrote

Playwright says nothing about a test that it does not find, and ends with 0 when one is skipped, is expected to fail, or passes when it is tried again. What is written is each `test(` in a program of dashboard/, also in a comment. The cases are in tests/core/test_groups.py.
"""
import collections
import json
import pathlib
import re
import sys

DASHBOARD = pathlib.Path(__file__).resolve().parents[2] / "dashboard"


def written(dashboard):
    """`file:line:column` of each `test(`, as Playwright would say it, wherever it is."""
    for p in sorted(dashboard.rglob("*")):
        if re.fullmatch(r"\.[cm]?[jt]sx?", p.suffix) and "node_modules" not in p.parts:
            text = p.read_text(encoding="utf-8")
            for m in re.finditer(r"(?<![.\w$])test\(", text):
                yield f"{p.relative_to(dashboard)}:{text.count(chr(10), 0, m.start()) + 1}:{m.start() - text.rfind(chr(10), 0, m.start())}"


def specs(suites):
    for s in suites:
        yield from s.get("specs", [])
        yield from specs(s.get("suites", []))


def problems(report, dashboard=DASHBOARD) -> list[str]:
    dashboard, times, out = dashboard.resolve(), collections.Counter(), ["something went wrong outside of a test"] if report["errors"] else []
    for s in specs(report["suites"]):
        at = f"{(pathlib.Path(report['config']['rootDir']) / s['file']).resolve().relative_to(dashboard)}:{s['line']}:{s['column']}"
        times[at, s["title"]] += len(s["tests"])
        for t in s["tests"]:
            how = [r["status"] for r in t["results"]]
            if how != ["passed"]:
                out.append(f"{at} ({s['title']}) did not run once and pass: {', '.join(how) or 'nothing'}")
    there, ran = set(written(dashboard)), {at for at, _ in times}
    out += [f"{at} ({title}) ran {n} times" for (at, title), n in times.items() if n != 1]
    out += [f"{at} is written there and did not run" for at in sorted(there - ran)]
    out += [f"{at} ran, and there is no `test(` there" for at in sorted(ran - there)]
    return out + ([] if there else ["there is no browser test"])


if __name__ == "__main__":
    wrong = problems(json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8")))
    print(*wrong or ["every browser test that is written ran once and passed"], sep="\n", file=sys.stderr if wrong else sys.stdout)
    sys.exit(bool(wrong))
