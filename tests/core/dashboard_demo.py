"""The dashboard with data that was made up: `python3 tests/core/dashboard_demo.py`. ctrl-C ends it, and nothing of it is left.

Three synthetic projects, with work that was verified and reviewed, that failed, that was interrupted and that nobody could answer for, in a GREENLIGHT_HOME of their own that says so before anything else is written in it. Nobody's registry is touched. What happened to them was not written by hand: the core did it, with the
synthetic repositories, approvals, provider and reviewers of its tests and a clock that begins nine days ago. What was seen on GitHub was made up too, and written down by the function of the core that is there for it. No provider is started, nothing is asked of GitHub, and no file gets larger than a test may make it (docs/testing.md).
"""
import argparse
import contextlib
import json
import os
import pathlib
import signal
import subprocess
import sys
import tempfile
import time
import unittest.mock

sys.path[:0] = [str(pathlib.Path(__file__).resolve().parents[2] / "core"), str(pathlib.Path(__file__).resolve().parent)]
tempfile.tempdir = os.path.realpath(tempfile.gettempdir())

import test_leases  # noqa: E402
import test_worktrees  # noqa: E402
from support import CLI, PYTHON  # noqa: E402

DAY, SITE, API, APP = 86400, "docs-site", "billing-api", "field-app"
test_leases.ALIASES = test_worktrees.ALIASES = (SITE, APP, API)
test_leases.START = int(time.time()) - 9 * DAY

from greenlight_core import attempts, ids, policy, providers, review, sightings, verification, worktrees  # noqa: E402
from test_checkpoints import Runs  # noqa: E402
from test_providers import TOKENS, claude, codex  # noqa: E402

WORK = "echo changed > code/a.txt; echo new > code/new.txt"
COMMIT = "git add -A; git commit -q -m work"


def says_claude(tokens, out, cost, model="claude-opus-5-6"):
    return claude(modelUsage={model: {**TOKENS, "inputTokens": tokens, "outputTokens": out, "cacheReadInputTokens": 0, "cacheCreationInputTokens": 0}}, total_cost_usd=cost)


def says_codex(tokens, out):
    return codex([{"type": "thread.started", "thread_id": "x"}, {"type": "turn.started"}, {"type": "turn.completed", "usage": {"input_tokens": tokens, "output_tokens": out}}])


TICKET = {"title": "Something synthetic", "body": "## Acceptance criteria\n- AC1 One.\n- AC2 Two.\n"}
REVIEWER = """\
#!/bin/bash
receipt=$(sed -n 's/^The receipt is //p')
[ ! -f "$HOME/slow" ] || sleep "$(cat "$HOME/slow")"
while [ -f "$HOLD" ]; do sleep 0.1; done
sed "s/RECEIPT/$receipt/" "$HOME/answer"
"""


def found(severity, title, file, line, scenario, recommendation):
    return {"severity": severity, "title": title, "file": file, "line": line, "scenario": scenario, "recommendation": recommendation}


SMALL = found("low", "The new file has no comment", "code/new.txt", 1, "Somebody who reads it later does not know what it is for.", "Say it in one line.")
LOST = found("high", "The old text is lost", "code/a.txt", 1, "Whoever opens the page finds one word where a paragraph was.\nNothing in the ticket asks for that.", "Add to the text, and leave the rest of it.")
MARKUP = found("medium", "<b>A title</b> that looks like markup", "code/a.txt", None, "<script>document.title = 'owned'</script> is a text here, and stays one.", "Nothing. It is in the demo to show that a finding is never more than a text. " + "Averylongwordwithoutaspace" * 8)


class Demo(Runs):
    """The host of the tests, as a host that has a past."""
    live, profile, hold = False, "web-react", "/nonexistent"  # hold: a review waits while this file is there
    shows = {"AC1": ["site-builds"], "AC2": ["links-work"]}

    def runTest(self):
        """It is no test: only what a test has around it is used."""

    @property
    def clock(self):
        return int(time.time()) if self.live else self._clock

    @clock.setter
    def clock(self, value):
        self._clock = value

    def record(self, alias):
        if alias == SITE:  # the first: the registry is there, and nothing is in it yet
            self.sql("INSERT INTO meta VALUES ('origin', 'synthetic')")
        if alias == APP:  # the one before it has checks, and a host that can run them. No real host has that
            with self.store() as s:
                self.checked(s, SITE)
        if alias == API:  # the last, and with a newer policy: after that, no project of this host can be configured with the older one
            self.limit(APP, budget={"claude": {"attempt": {"tokens": 60000, "cents": 150}, "run": {"tokens": 120000, "cents": 300}, "ticket": {"tokens": 150000}}})
            self.implementer = "codex"
        return super().record(alias)

    def checked(self, store, alias):
        """Its configuration names two checks."""
        store.apply_config(alias, self.shipped(), {"schema_version": 1, "project_id": store.get(alias)["project_id"], "restrict": {"add_verification": [
            {"id": n, "adapter": "command", "argv": ["sh", "-c", f"test -s code/{f}.txt"], "cwd": ".", "timeout_s": 600} for n, f in (("site-builds", "a"), ("links-work", "new"))]}})

    def shipped(self):
        doc = super().shipped()
        doc["global"]["version"] = 2 if self.implementer == "codex" else 1  # another policy is another version
        return doc

    def setUp(self):
        super().setUp()
        with self.store() as s:
            self.checked(s, API)
        self.minutes, self.holder = 1, None
        self.workers = {p: self.worker for p in ("claude", "codex")}
        reviewer, self.desk = self.tmp / "bin" / "reviewer", self.tmp / "reviewer"  # it says what lies there. No real host has one
        self.desk.mkdir()
        reviewer.write_text(REVIEWER)
        reviewer.chmod(0o755)
        real_told, real_supervise = attempts._told, attempts._supervise

        def told(files):  # a session of the past took as long as its clock says
            end = real_told(files)
            return end if end is None or self.live else {**end, "duration_ms": self.minutes * 60000 - 7000}

        def supervise(h, run_id, job):
            real_supervise(h, run_id, job)
            if not self.live:
                self.goes_on(h, run_id, self.minutes * 60)
        for where, name, value in ((attempts, "_told", told), (attempts, "_supervise", supervise), (verification, "runner", lambda: verification.Runner({"sh": "/bin/sh"}, {"PATH": "/usr/bin:/bin"})), (providers, "reviewers", lambda: {p: providers.Worker(str(reviewer), {"HOME": str(self.desk), "HOLD": str(self.hold), "PATH": "/usr/bin:/bin"}) for p in ("claude", "codex")})):
            p = unittest.mock.patch.object(where, name, value)
            p.start()
            self.addCleanup(p.stop)

    def asking(self, store):
        ask = super().asking(store)

        def of_this_text(*args):
            rec, out, reread = ask(*args)
            out["ticket"]["specification"]["hash"] = policy.digest(TICKET)
            return rec, out, reread
        return of_this_text

    def goes_on(self, h, run_id, seconds):
        """Time goes by, and whoever is at work gives signs."""
        until = self.clock + seconds
        while self.clock < until:
            self.clock = min(until, self.clock + 100)
            h.beat(run_id)

    def session(self, h, run_id, number, minutes, text, *does, after="exit 0"):
        self.minutes = minutes
        return self.do(h, run_id, number, self.says(text, *does, after=after))[1]

    def verified(self, h, run_id, number=1):
        self.minutes = 2
        self.clock += 20
        return verification.verify(h, run_id, number, self.env)[1]["end"]["status"]

    def reviewed(self, h, run_id, number, minutes, verdict, *findings, tokens=(5200, 700), cost=None):
        """A review by the provider that reviews in this project: the one that did not write it."""
        self.minutes = minutes
        text = verdict if verdict not in ("PASS", "FAIL", "UNKNOWN") else {"schema_version": 1, "receipt": "RECEIPT", "verdict": verdict, "findings": list(findings)}
        if h.store.get(h.project_id)["agents"]["reviewer"] == "claude":
            said = claude(structured_output=text, modelUsage={"claude-opus-5-6": {**TOKENS, "inputTokens": tokens[0], "outputTokens": tokens[1], "cacheReadInputTokens": 0, "cacheCreationInputTokens": 0}}, total_cost_usd=cost)
        else:
            said = codex([{"type": "turn.started"}, {"type": "item.completed", "item": {"id": "1", "type": "agent_message", "text": text if isinstance(text, str) else json.dumps(text)}}, {"type": "turn.completed", "usage": {"input_tokens": tokens[0], "output_tokens": tokens[1]}}])
        (self.desk / "answer").write_text(said)
        self.clock += 20
        return review.review(h, run_id, number, TICKET, self.env)[1]["end"]["status"]

    def head(self, alias, issue, run_id):
        return self.git("rev-parse", "HEAD", cwd=self.place(run_id, alias, issue))

    def saw(self, alias, issue, state="open", pull=None, commit=None, checks=None, of="open"):
        """What somebody saw on GitHub: the Issue, and its pull request if there is one."""
        self.clock += 30
        with self.store() as s:
            sightings.seen(s, alias, {"kind": "issue", "number": issue, "issue": issue, "state": state, "checks": None, "commit": None})
            if pull:
                sightings.seen(s, alias, {"kind": "pull", "number": pull, "issue": issue, "state": of, "checks": checks, "commit": commit})

    def at_day(self, days, hour):
        """That many days ago, at this hour."""
        t = time.localtime(time.time() - days * DAY)
        self.clock = max(self.clock + 60, int(time.mktime((t.tm_year, t.tm_mon, t.tm_mday, hour, 12, 0, 0, 0, -1))))

    # ---------------------------------------------------------------- what happened to them
    def past(self):
        with self.store() as s:
            for alias in (API, SITE, APP):
                s.record_doctor(s.get(alias), [])
        self.merged(self.well(8, 10, SITE, 31, 14, says_claude(18400, 2900, 0.17)), SITE, 31, 32)
        self.at_day(8, 15)  # what is there does not do what the ticket asks for: a check says so, and nobody is asked for an opinion
        with self.working(SITE, 28) as (h, run_id, _):
            self.session(h, run_id, 1, 11, says_claude(14600, 1900, 0.12), "echo changed > code/a.txt; : > code/new.txt", COMMIT)
            self.verified(h, run_id)
            h.release(run_id, "abandoned")
        self.saw(SITE, 28)
        self.merged(self.well(7, 15, API, 204, 22, says_codex(41200, 5100)), API, 204, 205)
        self.merged(self.well(6, 9, APP, 77, 31, says_claude(38700, 6400, 0.35)), APP, 77, 78)
        self.at_day(5, 14)  # the first attempt fails, and says nothing of what it used
        with self.working(SITE, 33) as (h, run_id, _):
            self.session(h, run_id, 1, 6, "it stopped in the middle", "echo half > code/a.txt", after="exit 3")
            self.next(h, run_id)
            self.session(h, run_id, 2, 17, says_claude(27300, 4100, 0.24), WORK)
            h.release(run_id, "finished")
        self.at_day(4, 10)  # its approval ends while it is at work, and a person closes it
        with self.working(APP, 79) as (h, run_id, _):
            self.session(h, run_id, 1, 12, says_claude(21900, 3000, 0.19), "true")
            self.blocked(h, run_id, APP, 79)
            self.clock += 3 * 3600
            h.release(run_id, "abandoned")
        self.saw(APP, 79, "not planned", 80, "b" * 40, None, "closed")
        self.at_day(3, 16)  # its process goes away, and the work is there when it goes on
        with self.working(API, 207) as (h, run_id, _):
            self.session(h, run_id, 1, 19, says_codex(36800, 4700), WORK)
        self.clock += 15 * 3600
        self.reconcile_()
        with self.at(API) as h:
            self.next(h, run_id)
            self.clock += 50
            h.release(run_id, "finished")
        self.at_day(2, 14)  # what is there is verified, by the checks of its project, and then reviewed by the other provider
        with self.working(SITE, 36) as (h, run_id, _):
            self.session(h, run_id, 1, 9, says_claude(12100, 1700, 0.1, "claude-sonnet-5-6"), WORK, COMMIT)
            self.verified(h, run_id)
            self.reviewed(h, run_id, 1, 2, "PASS", SMALL)
            head = self.head(SITE, 36, run_id)
            h.release(run_id, "finished")
        self.saw(SITE, 36, "completed", 37, head, "pass", "merged")
        self.at_day(2, 16)  # Codex writes and Claude reviews: whoever asked goes away, then there is no answer that can be read, and then there is one
        with self.working(API, 209) as (h, run_id, _):
            self.session(h, run_id, 1, 16, says_codex(22400, 3100), WORK, COMMIT)
            self.verified(h, run_id)
            with unittest.mock.patch.object(attempts, "_supervise", side_effect=InterruptedError), unittest.mock.patch.object(review, "settle"), contextlib.suppress(InterruptedError):
                self.reviewed(h, run_id, 1, 3, "PASS")
            head = self.head(API, 209, run_id)
        self.saw(API, 209, "open", 210, head, "pending", "draft")
        self.clock += 2 * 3600
        self.reconcile_()
        with self.at(API) as h:
            self.next(h, run_id)
            self.reviewed(h, run_id, 2, 4, "It looks fine to me.", tokens=(6100, 240), cost=0.05)
            self.reviewed(h, run_id, 3, 5, "PASS", MARKUP, SMALL, tokens=(6100, 900), cost=0.07)
            h.release(run_id, "finished")
            for f in (self.db.parent / "artifacts" / self.ids[API] / run_id / "evidence").iterdir():  # and somebody deleted what was kept of the last one
                if b'"review": 3' in f.read_bytes():
                    f.unlink()
        self.at_day(2, 21)  # more than a reviewer can be given whole: nobody is asked, and a person looks
        with self.working(SITE, 35) as (h, run_id, _), unittest.mock.patch.object(worktrees, "LOOKED", 10):
            self.session(h, run_id, 1, 13, says_claude(19800, 5200, 0.21), WORK, COMMIT)
            self.verified(h, run_id)
            self.reviewed(h, run_id, 1, 1, "PASS")
            h.release(run_id, "finished")
        self.at_day(1, 7)  # the review finds something that has to be settled, and the next attempt settles it: what was said before is of other work
        with self.working(SITE, 38) as (h, run_id, where):
            self.session(h, run_id, 1, 12, says_claude(16900, 2400, 0.15), WORK, COMMIT)
            self.verified(h, run_id)
            self.reviewed(h, run_id, 1, 3, "FAIL", LOST, SMALL, tokens=(7300, 1100))
            self.saw(SITE, 38, "open", 39, self.head(SITE, 38, run_id), "fail")
            h.beat(run_id)
            self.goes_on(h, run_id, 600)
            (where / "code/a.txt").write_text("the old text, and something new\n")
            self.next(h, run_id)
            self.session(h, run_id, 2, 8, says_claude(11200, 1500, 0.09), "echo again >> code/a.txt", COMMIT)
            self.verified(h, run_id, 2)
            self.reviewed(h, run_id, 2, 3, "PASS", MARKUP, SMALL, tokens=(7600, 500))
            h.release(run_id, "finished")
        self.at_day(1, 9)  # and these two still wait for somebody
        with self.working(APP, 81) as (h, run_id, _):
            self.session(h, run_id, 1, 15, says_claude(33100, 5200, 0.31), after="exit 1")
            self.next(h, run_id)
            self.session(h, run_id, 2, 21, says_claude(40500, 6900, 0.38), WORK)
            self.blocked(h, run_id, APP, 81)
        self.saw(APP, 81)
        self.saw(APP, 83)  # and nobody has begun with these two
        self.saw(SITE, 27, "not planned")
        self.clock += 600
        self.reconcile_()  # its process has ended, and with that its place on the host is free
        self.at_day(1, 17)
        with self.working(API, 211) as (h, run_id, _):
            self.session(h, run_id, 1, 11, "no usage in this one", WORK, after="exit 2")
        self.clock += 1800
        self.reconcile_()
        self.wrong, self.over = {}, {}

    def well(self, days, hour, alias, issue, minutes, text):
        self.at_day(days, hour)
        with self.working(alias, issue) as (h, run_id, _):
            self.clock += 40
            self.session(h, run_id, 1, minutes, text, WORK, COMMIT)
            self.clock += 30
            head = self.head(alias, issue, run_id)
            h.release(run_id, "finished")
        return head

    def merged(self, head, alias, issue, pull):
        self.clock += 3600
        self.saw(alias, issue, "completed", pull, head, "pass", "merged")

    def reconcile_(self):
        with self.store() as s:
            test_leases.leases.reconcile(s)

    def blocked(self, h, run_id, alias, issue):
        self.clock += 60
        self.wrong, self.over = {alias: {"ticket": ("failed", None)}}, {self.approval("ticket", alias, issue): "synthetic"}
        self.next(h, run_id)
        self.wrong, self.over = {}, {}

    # ---------------------------------------------------------------- and what happens now
    def now(self, issue, seconds):
        """One run while somebody looks: a first attempt that fails, a second one, its verification and its review."""
        self.live = True
        with self.working(SITE, issue) as (h, run_id, _):
            time.sleep(min(2, seconds))
            self.session(h, run_id, 1, 0, says_claude(9100, 1200, 0.08), f"sleep {seconds}", after="exit 3")
            self.next(h, run_id)
            self.session(h, run_id, 2, 0, says_claude(15200, 2300, 0.13), f"sleep {seconds}", WORK, COMMIT)
            self.verified(h, run_id)
            (self.desk / "slow").write_text(str(min(4, seconds)))
            self.reviewed(h, run_id, 1, 0, "PASS", SMALL)
            (self.desk / "slow").unlink()
            time.sleep(min(2, seconds))
            h.release(run_id, "finished")


def main():
    p = argparse.ArgumentParser(description="The dashboard, with three projects that were made up.")
    p.add_argument("--port", type=int, default=4781, help="4781 if not given: not the one of a real dashboard")
    p.add_argument("--runs", type=int, default=4, choices=range(0, 21), metavar="0..20", help="how many runs happen while you look; then nothing more does")
    p.add_argument("--seconds", type=int, default=12, choices=range(0, 61), metavar="0..60", help="how long each of their sessions takes")
    p.add_argument("--control", type=pathlib.Path, help="for the browser tests: a directory where `ready.json` is written, where a file `run` asks for one run, and a file `hold` lets a review wait")
    a = p.parse_args()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    print("making three synthetic projects and nine days of their past (half a minute or so) ...", flush=True)
    demo, server, env = Demo(), None, None
    demo.hold = a.control / "hold" if a.control else demo.hold
    try:
        demo.setUp()
        demo.past()
        env = {"PATH": "/usr/bin:/bin", "HOME": str(demo.tmp / "home"), "TMPDIR": str(demo.tmp / "tmp"), "GREENLIGHT_HOME": str(demo.db.parent), "GREENLIGHT_PYTHON": PYTHON}
        server = subprocess.Popen([str(CLI), "dashboard", "start", "--port", str(a.port)], env=env, stdout=subprocess.PIPE, text=True, start_new_session=True)  # ctrl-C is for this program, which then ends it
        said = server.stdout.readline()
        if not said:
            return 1
        url = said.split()[1]
        print(f"\nsynthetic dashboard: {url}\nnothing in it is real. ctrl-C ends it, and deletes all of it", flush=True)
        if a.control:
            (a.control / "ready.json").write_text(json.dumps({"url": url, "env": env, "projects": demo.ids}))
        issue, left = 40, a.runs
        while server.poll() is None or a.control:
            asked = a.control and (a.control / "run").exists()
            if left or asked:
                with contextlib.suppress(FileNotFoundError):
                    (a.control / "run").unlink() if asked else time.sleep(4)
                demo.now(issue, a.seconds)
                issue, left = issue + 1, max(0, left - 1)
                if a.runs and not left:
                    print("no more runs: the page stays as it is until you end it", flush=True)
            time.sleep(0.3)
        return 0
    except KeyboardInterrupt:
        return 0
    finally:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        if env:
            subprocess.run([str(CLI), "dashboard", "stop"], env=env, capture_output=True)  # also one that a test started in its place
        if server:
            server.wait(15)
            server.stdout.close()
        demo.doCleanups()
        try:
            print("the synthetic projects are gone", flush=True)
        except OSError:  # whoever started it does not listen any more
            sys.stdout = None


assert providers.workers() == {} and ids  # a host has none: only what is patched in this program gives one to the core
if __name__ == "__main__":
    sys.exit(main())
