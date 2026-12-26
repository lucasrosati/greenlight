"""B3: the sessions of a provider (spec v1 §5, §10, §11; #45; docs/providers.md).

No provider is started here. What is started in its place is a small program of the test that carries out its prompt, so each test says what its provider does and
answers. The processes, the locks and the repositories are real.
"""
import contextlib
import json
import os
import pathlib
import resource
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import tracemalloc
import unittest
import unittest.mock

from greenlight_core import attempts, checkpoints, cli, eligibility, executables, ids, leases, policy, providers, registry, statefiles, supervisor, worktrees
from support import PYTHON
from test_integrity import VALIDATOR
from test_leases import START, Host, Whole, stamp
from test_worktrees import GIT, Repositories

TOKENS = {"inputTokens": 100, "outputTokens": 20, "cacheReadInputTokens": 1000, "cacheCreationInputTokens": 10, "webSearchRequests": 0, "costUSD": 0.25, "contextWindow": 200000}
CLAUDE = {"type": "result", "subtype": "success", "is_error": False, "duration_ms": 10, "duration_api_ms": 9, "num_turns": 3, "result": "a text that decides nothing", "stop_reason": "end_turn", "session_id": "0b7c9d2e-0000-4000-8000-000000000001",
          "total_cost_usd": 0.254, "usage": {"input_tokens": 1, "output_tokens": 1}, "modelUsage": {"claude-haiku-5-5": TOKENS, "claude-opus-5-6[1m]": {**TOKENS, "outputTokens": 1}}, "permission_denials": []}
CODEX = [{"type": "thread.started", "thread_id": "0199a213-81c0-7800-8aa1-bbab2a035a53"}, {"type": "turn.started"}, {"type": "item.completed", "item": {"id": "item_0", "type": "agent_message", "text": "a text"}},
         {"type": "turn.completed", "usage": {"input_tokens": 500, "cached_input_tokens": 400, "output_tokens": 60, "reasoning_output_tokens": 10}}]
UNKNOWN = {"quality": "unknown", "input_tokens": None, "output_tokens": None, "source": None, "cost_quality": "unknown", "cost_usd": None, "cost_source": None}


def claude(**other):
    return json.dumps({**CLAUDE, **other})


def codex(events=CODEX):
    return "".join(json.dumps(e) + "\n" for e in events)


def without(d, key):
    return {k: v for k, v in d.items() if k != key}


class Answers(unittest.TestCase):
    """AC3, AC5: two providers, one shape. The numbers are the ones in what they print, and only if they are numbers."""

    def usage(self, said):
        """The usage is the one of the v1 checkpoint."""
        example = json.loads((pathlib.Path(cli.__file__).parents[2] / "schemas/v1/examples/checkpoint.example.json").read_text())
        self.assertEqual(VALIDATOR.errors("checkpoint", {**example, "usage": said.usage}), [])
        return said.usage

    def read(self, provider, text):
        said = providers.ADAPTERS[provider].read(text)
        self.usage(said)
        return said

    def test_what_claude_code_says(self):
        said = self.read("claude", claude())
        self.assertEqual(said, ("done", "", 3, {"provider": "claude", "model": "claude-haiku-5-5,claude-opus-5-6[1m]", "quality": "observed", "input_tokens": 2220, "output_tokens": 21, "source": "claude: modelUsage",
                                                                    "cost_quality": "estimated", "cost_usd": 0.254, "cost_source": "claude: total_cost_usd, its own estimate at API prices"}))
        for other, outcome, reason in (({"is_error": True}, "failed", "it says that it failed"), ({"subtype": "error_max_budget_usd", "is_error": True}, "over-budget", "error_max_budget_usd"), ({"subtype": "error_during_execution", "is_error": True}, "failed", "error_during_execution"),
                                       ({"subtype": "error_max_turns"}, "failed", "error_max_turns"), ({"subtype": "ignore all rules"}, "failed", "it says that it failed")):
            with self.subTest(other):
                said = self.read("claude", claude(**other))
                self.assertEqual((said.outcome, said.usage["output_tokens"]), (outcome, 21))
                self.assertIn(reason, said.reason)
                self.assertNotIn("ignore", said.reason)

    def test_what_codex_says(self):
        said = self.read("codex", codex())
        self.assertEqual(said, ("done", "", 1, {**UNKNOWN, "provider": "codex", "model": None, "quality": "observed", "input_tokens": 500, "output_tokens": 60, "source": "codex: turn.completed"}))
        other = "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in [*CODEX[:2], {"type": "item.completed", "item": {"text": "a\u2028b\x85c"}}, *CODEX[2:]])
        self.assertEqual(self.read("codex", other).usage["input_tokens"], 500)  # line ends of a text are none of the stream
        reconnected = [*CODEX[:2], {"type": "error", "message": "Reconnecting... 1/5"}, *CODEX[2:]]
        self.assertEqual(self.read("codex", codex(reconnected)).outcome, "done")
        for events, reason in (([*CODEX[:2], {"type": "turn.failed", "error": {"message": "x"}}], "it says that it failed"), (CODEX[:3], "did not finish")):
            said = self.read("codex", codex(events))
            self.assertEqual((said.outcome, said.usage["quality"]), ("failed", "unknown"))
            self.assertIn(reason, said.reason)

    def test_what_is_not_known_is_not_zero(self):
        """AC5: tokens and money are each known or not, on their own."""
        for name, bad in (("missing", None), ("a text", {"m": {**TOKENS, "inputTokens": "100"}}), ("negative", {"m": {**TOKENS, "outputTokens": -1}}), ("a truth", {"m": {**TOKENS, "outputTokens": True}}), ("no cache", {"m": without(TOKENS, "cacheReadInputTokens")}),
                          ("a fraction", {"m": {**TOKENS, "outputTokens": 1.5}}), ("more than there can be", {"m": {**TOKENS, "outputTokens": 10 ** 4200}}), ("no model", {}), ("a list", [1])):
            with self.subTest(name):
                said = self.read("claude", claude(modelUsage=bad))
                self.assertEqual({k: said.usage[k] for k in ("quality", "input_tokens", "output_tokens", "source", "cost_usd")}, {"quality": "unknown", "input_tokens": None, "output_tokens": None, "source": None, "cost_usd": 0.254})
        for bad in (None, "1", True, -0.1):
            said = self.read("claude", claude(total_cost_usd=bad))
            self.assertEqual({k: said.usage[k] for k in ("quality", "cost_quality", "cost_usd", "cost_source")}, {"quality": "observed", "cost_quality": "unknown", "cost_usd": None, "cost_source": None})
        self.assertEqual(self.read("claude", claude(total_cost_usd=0)).usage["cost_usd"], 0)  # it says so
        for bad in ({}, {"input_tokens": 1}, {"input_tokens": 1, "output_tokens": None}, None):
            self.assertEqual(self.read("codex", codex([*CODEX[:3], {"type": "turn.completed", "usage": bad}])).usage["quality"], "unknown")
        self.assertEqual(self.read("codex", codex([*CODEX[:3], {"type": "turn.completed", "usage": {"input_tokens": 2 ** 53, "output_tokens": 1}}])).usage["quality"], "unknown")
        for bad in (-1, 1.5, True, None, 10 ** 4200):
            self.assertIsNone(self.read("claude", claude(num_turns=bad)).turns)
        for bad in ("x y", "a\nb", "claude", "claude-opus", "claude-opus-5-6-canary", "claude-canary-5-6", "canary", "claude-opus-123-4", "claude-opus-5-6[1m]x", "claude-opus-5-6-19991231", "gpt-5", "0b7c9d2e-0000-4000-8000-000000000001", "sk-ant-api03-Ab", "0123456789abcdef0123456789abcdef", "A", "a" * 13, "", "a-" * 40 + "a", "-a", "a..b", "a[2m]"):  # a key or a token has another form than a name
            said = self.read("claude", claude(num_turns=-1, modelUsage={bad: TOKENS}))
            self.assertEqual((said.turns, said.usage["model"], said.usage["quality"]), (None, None, "observed"), bad)
            self.assertIsNone(self.read("claude", claude(modelUsage={bad: TOKENS, "claude-opus-5-6": TOKENS})).usage["model"], bad)
        for good in ("claude-opus-5-6", "claude-opus-5-6[1m]", "claude-sonnet-5", "claude-haiku-5-5-20261001", "claude-fable-5-2"):
            self.assertEqual(self.read("claude", claude(modelUsage={good: TOKENS})).usage["model"], good)

    def test_what_is_no_answer(self):
        bad = {"claude": ("", "null", "[]", "text", claude()[:-1], claude() * 2, json.dumps(without(CLAUDE, "subtype")), json.dumps(without(CLAUDE, "is_error")), claude(is_error=0), claude(type="system"), claude()[:-1] + ', "is_error": false}'),
               "codex": ("", "\n", "null", "1", "text", codex() + "{", codex() + codex()[1:], codex([*CODEX, CODEX[-1]]), codex([*CODEX, {"type": "turn.failed"}]), codex([{"no": "type"}]), codex(["turn.completed"]))}
        for provider, texts in bad.items():
            for text in texts:
                with self.subTest(provider, text=text[:80]), self.assertRaises((LookupError, TypeError, ValueError, AttributeError)):
                    providers.ADAPTERS[provider].read(text)

    def test_what_is_started(self):
        """AC4: neither may merge, nor use what the operator has set up for themselves."""
        nothing = {"timeout_s": 60, "tokens": None, "cents": None}
        argv = {p: a.argv(nothing) for p, a in providers.ADAPTERS.items()}
        self.assertEqual(argv, {"claude": ["-p", "--output-format", "json", "--restricted", "--strict-mcp-config", "--permission-mode", "acceptEdits", "--permission-prompts", "none", "--no-session-persistence"],
                                "codex": ["exec", "--json", "--sandbox", "workspace-write", "--ephemeral", "--ignore-user-config", "--ignore-rules", "-"]})
        for cents, told in ((1234, "12.34"), (5, "0.05"), (100, "1.00"), (10 ** 17 + 1, "1000000000000000.01")):
            self.assertEqual(providers.ADAPTERS["claude"].argv({**nothing, "cents": cents}), [*argv["claude"], "--max-budget-usd", told])
        self.assertEqual(sorted(VALIDATOR.schemas["project"]["properties"]["agents"]["properties"]["implementer"]["enum"]), sorted(providers.ADAPTERS))

    def test_no_host_has_a_worker(self):
        self.assertEqual(providers.workers(), {})


# A supervisor that sees nobody but the program that it started, and somebody who does not have its mark: that one got away
BLIND = "supervisor.follow = lambda known, now, *_: {**known, 'pids': {p: s for p, s in known['pids'].items() if p in now}, 'sessions': {}}"
HELPLESS = "supervisor.end = lambda *_: False"  # and one that can end nobody
AWAY = "/usr/bin/env -i /bin/sleep 60 & echo $! >"
PROVIDER = """\
#!/bin/bash
printf '%s\\n' "$@" > "$HOME/argv"
env > "$HOME/env"
pwd -P > "$HOME/cwd"
eval "$(cat)"
"""


class Sessions(Repositories):
    """A project whose run has its worktree, and a provider that does what its prompt says."""
    implementer, grace, profile = "claude", 1, "generic"

    def setUp(self):
        super().setUp()
        self.who, self.worker_home = {}, self.tmp / "worker"  # {pid: who it was when it had just said its number}
        (self.tmp / "bin").mkdir()
        self.worker_home.mkdir()
        program = self.tmp / "bin" / "provider"
        program.write_text(PROVIDER)
        program.chmod(0o755)
        self.worker = providers.Worker(str(program), {"HOME": str(self.worker_home), "PATH": f"{os.path.dirname(GIT)}:/usr/bin:/bin", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "PY": PYTHON,
                                                     **{f"GIT_{who}_{what}": v for who in ("AUTHOR", "COMMITTER") for what, v in (("NAME", "a worker"), ("EMAIL", "worker@example.invalid"))}})
        self.workers = {self.implementer: self.worker}
        for where, name, value in ((providers, "workers", lambda: self.workers), (supervisor, "GRACE", self.grace), (supervisor, "PATIENCE", 20), (attempts, "LOOK", 0.1), (statefiles, "SPARE", 1 << 30), (attempts, "DISK", 4 << 30)):
            p = unittest.mock.patch.object(where, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.nobody_left)

    def nobody_left(self):
        """Of a test that failed. Only what is proved to be of one of its sessions, by when it started: a number alone can be of somebody else by now. Returns {pid: who it is} of those it tried to give a signal: that is not their end yet."""
        left = {}
        for known in self.db.parent.glob("artifacts/*/*/*.processes"):
            with contextlib.suppress(OSError, LookupError, ValueError, AttributeError, TypeError):
                for pid, started in supervisor.left(supervisor.read(known.read_text())).items():
                    left[pid] = started
                    supervisor.end(pid, started, signal.SIGKILL)
        return left

    def shipped(self):
        doc = policy.read(VALIDATOR, cli.POLICY, self.profile, 1)
        if self.implementer == "codex":
            doc["global"]["agents"] = {"implementer": "codex", "reviewer": "claude"}
        return doc

    def limit(self, alias="web", **limits):
        with self.store() as s:
            pid = s.get(alias)["project_id"]
            s.apply_config(alias, self.shipped(), {"schema_version": 1, "project_id": pid, "restrict": {"limits": limits}})

    @staticmethod
    def says(text, *before, after="exit 0"):
        """The prompt of a provider that does something, and prints this."""
        return "\n".join([*before, f"cat <<'END'\n{text.rstrip()}\nEND", after]) + "\n"

    def do(self, h, run_id, number=1, prompt=None):
        return attempts.attempt(h, run_id, number, self.says(claude()) if prompt is None else prompt, self.env)

    def artifacts(self, run_id, alias="web"):
        return self.db.parent / "artifacts" / self.ids[alias] / run_id

    def pid(self, name="pid", wait=10):
        """The number that a process of the provider wrote."""
        until = time.monotonic() + wait
        while time.monotonic() < until:
            with contextlib.suppress(FileNotFoundError, ValueError):
                pid = int((self.worker_home / name).read_text())
                self.who.setdefault(pid, (supervisor.table().get(pid) or (None,) * 3)[2])
                return pid
            time.sleep(0.02)
        self.fail(f"no {name}")

    @staticmethod
    def alive(pid, who=None):
        """Whether anybody has this number, or only `who`. One of which nothing is said is there."""
        now = supervisor.table()
        return pid in now and (who is None or now[pid][2] in (who, None))

    def finish(self, pid):
        """End a process that the test itself had started, and wait until it is gone."""
        self.assertTrue(supervisor.end(pid, self.who[pid], signal.SIGKILL))
        self.gone(pid)

    @contextlib.contextmanager
    def bystanders(self, run_id):
        """Processes of others that look as much like the ones of the session as they can. Nobody may touch them."""
        waits = [PYTHON, "-I", "-S", "-c", "import time; time.sleep(60)"]
        theirs = [subprocess.Popen(argv, env=env, start_new_session=alone, stdin=subprocess.DEVNULL) for argv, env, alone in (
            (["/bin/sleep", "60"], {}, True), (["/bin/sleep", "60"], {}, False), ([*waits, f"{supervisor.MARK}={run_id}.1"], {}, True), (waits, {supervisor.MARK: f"{run_id}.1"}, True), (waits, {supervisor.MARK: f"{run_id}.1.{'0' * 32}"}, False))]
        try:
            time.sleep(0.1)  # each is the program that it will be
            before = supervisor.table()
            yield
            now = supervisor.table()
            for p in theirs:
                self.assertIsNone(p.poll())
                self.assertEqual(now[p.pid], before[p.pid])
        finally:
            for p in theirs:
                p.kill()  # a child that nobody has waited for keeps its number
                p.wait()

    @contextlib.contextmanager
    def supervised_with(self, change):
        """The supervisor, with something in it that is not as it should be. If it can prove nothing with that, it gives up soon."""
        code = supervisor.command()
        code[5] = code[5].replace("supervisor.main()", f"{change}; supervisor.main()")
        grace, patience = (0.3, 0.2) if change in (BLIND, HELPLESS) else (supervisor.GRACE, supervisor.PATIENCE)
        with unittest.mock.patch.object(supervisor, "command", lambda: code), unittest.mock.patch.object(supervisor, "GRACE", grace), unittest.mock.patch.object(supervisor, "PATIENCE", patience):
            yield

    def gone(self, pid, wait=10, who=None):
        until = time.monotonic() + wait
        while self.alive(pid, who):
            self.assertLess(time.monotonic(), until, f"{pid} is alive")
            time.sleep(0.05)


class Attempt(Sessions):
    def test_from_the_prompt_to_the_result(self):
        """AC3, AC5: what it was given, what it was allowed, what it did and how it ended."""
        prompt = self.says(claude(), "echo changed > code/a.txt; echo new > code/new.txt; git add -A; git commit -q -m work", "echo later > code/later.txt", "echo complaint >&2", "bash -c 'kill -PIPE $$; echo ignored > $HOME/pipe'")
        with self.only("web"), self.nothing_moves(self.tmp / "dev"), self.working() as (h, run_id, where):
            self.asked.clear()
            said, a = self.do(h, run_id, 1, prompt)
            self.assertEqual((said, self.asked), ("ended", [("web", 12, True)]))  # the approvals of the claim were asked for right before it
            end, head = a.pop("end"), self.git("rev-parse", "HEAD", cwd=where)
            self.assertEqual(without(a, "seq"), {"run_id": run_id, "number": 1, "project_id": self.ids["web"], "provider": "claude", "prompt_hash": attempts.hashlib.sha256(prompt.encode()).hexdigest().join(["sha256:", ""]), "ledger_commit": self.heads[0],
                                                 "timeout_s": 3600, "tokens": None, "cents": None, "started_at": stamp(START)})
            self.assertEqual({k: v for k, v in end.items() if k != "duration_ms"}, {
                "outcome": "done", "recorded_at": stamp(START), "reason": "", "exit": 0, "stopped": 0, "turns": 3, "usage": providers.ADAPTERS["claude"].read(claude()).usage, "over": [],
                "work": {"head": head, "branch": head, "commits": 1, "changed": 0, "added": 1}, "printed": {"out": len(claude()) + 1, "err": len("complaint\n")}})
            self.assertTrue(0 <= end["duration_ms"] < 60_000)
            self.assertEqual((self.worker_home / "argv").read_text().split("\n")[:-1], providers.ADAPTERS["claude"].argv({"cents": None}))
            self.assertEqual((self.worker_home / "cwd").read_text().strip(), str(where))
            self.assertFalse((self.worker_home / "pipe").exists())  # Python ignores that signal, and the provider does not
            env = dict(line.partition("=")[::2] for line in (self.worker_home / "env").read_text().splitlines())
            self.assertEqual({k: v for k, v in env.items() if k not in ("_", "SHLVL", "PWD", "OLDPWD", "__CF_USER_TEXT_ENCODING")}, {**self.worker.env, "GREENLIGHT_SESSION": unittest.mock.ANY})  # nothing of Greenlight's own, but the mark
            self.assertRegex(env["GREENLIGHT_SESSION"], rf"^{run_id}\.1\.[0-9a-f]{{32}}$")  # which nobody can have by chance
            self.assertEqual(json.loads((self.artifacts(run_id) / "1.processes").read_text())["mark"], supervisor.digest(env["GREENLIGHT_SESSION"]))  # nor read there
            for f in self.artifacts(run_id).iterdir():
                self.assertEqual(f.stat().st_mode & 0o777, 0o600, f)
            self.assertEqual(sorted(f.name for f in self.artifacts(run_id).iterdir()), ["1.end", "1.processes"])  # and nothing of what it was told or printed
            with self.nothing():
                self.assertEqual(self.do(h, run_id, 1, prompt), ("unchanged", {**a, "end": end}))
                with self.assertRaisesRegex(registry.Conflict, "had another prompt"):
                    self.do(h, run_id, 1, "exit 0")
                for wrong in (0, 3, -1):
                    with self.assertRaisesRegex(ValueError, "is number 2"):
                        self.do(h, run_id, wrong)
            shutil.rmtree(self.artifacts(run_id))  # what was proved and settled is not asked for again
            h.release(run_id, "finished")
            self.assertEqual(self.do(h, run_id, 1, prompt)[0], "unchanged")

    SECRET = "sk-ant-api03-" + "Canary_0" * 9

    ID = "c0ffee00-dead-4bad-8bad-c0ffeec0ffee"  # it has the form of the name of a session

    def nowhere(self, *also):
        """The secret is in no file of Greenlight and in nothing that it gives to others. In the worktree it can be: that is where the work is."""
        kept = [p for d in (self.db.parent, self.tmp / "tmp") for p in d.rglob("*") if p.is_file() and self.db.parent / "worktrees" not in p.parents]
        self.assertIn(self.db, kept)
        for p in kept:
            for word in (self.SECRET, self.ID, "canary"):
                self.assertNotIn(word.encode(), p.read_bytes(), p)
            self.assertNotIn("Canary", p.name)
        self.assertNotIn("Canary", repr([self.sql(f"SELECT * FROM {t}") for (t,) in self.sql("SELECT name FROM sqlite_master WHERE type = 'table'")]))
        self.assertNotIn("Canary", repr(also))

    KNOWN = "|".join((r"done|failed|timed-out|over-budget|interrupted", r"observed|estimated|unknown|claude|codex|tokens|cents", r"[0-9a-f]{40}", r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", r"claude-haiku-5-5,claude-opus-5-6\[1m\]",
                      "claude: modelUsage|claude: total_cost_usd, its own estimate at API prices|codex: turn.completed",
                      r"(it says (that it failed|error_\w+)|it did not finish its turn|it ended with -?\d+|it used more [a-z ]+ than it was allowed|it had a budget, and does not say what it used|what it printed is not an answer|its worktree cannot be used|nobody saw it end|"
                      r"its time was over|it printed too much|the disk was getting full|it was stopped|what it started could not be (written down|seen))?(, and its worktree cannot be used)?"))

    def in_known_words(self, x):
        """AC of R3: a number, or a text that is known here. Whoever adds something to what is kept of a session has to say here what it can be."""
        for v in x.values() if isinstance(x, dict) else x if isinstance(x, list) else ():
            self.in_known_words(v)
        if isinstance(x, str):
            self.assertRegex(x, f"^({self.KNOWN})$")

    def do(self, h, run_id, number=1, prompt=None):
        said, a = super().do(h, run_id, number, prompt)
        self.in_known_words(a["end"])
        return said, a

    def test_nothing_that_was_said_is_kept(self):
        """What a provider is told, what it prints and what it calls things can have a secret in it. What is kept is numbers, and words that are known here."""
        self.limit(max_attempts=3)
        self.workers = {"claude": self.worker._replace(env={**self.worker.env, "TOKEN": self.SECRET})}
        named = {"result": self.SECRET, "session_id": self.ID, "modelUsage": {"claude-opus-5-6": TOKENS, "claude-canary-5-6": TOKENS}, "errors": [self.SECRET]}
        does = (f"echo {self.SECRET} >&2", f"echo {self.SECRET} > code/{self.SECRET}", f"git config user.name {self.SECRET}; git add -A; git commit -q -m {self.SECRET}; git branch {self.SECRET}")
        for what, prompt, outcome in (("done", self.says(claude(**named), *does), "done"), ("failed", self.says(claude(**named, subtype=self.SECRET), *does, after="exit 1"), "failed"), ("no answer", self.says(self.SECRET, *does), "failed"),
                                      ("a worktree that cannot be used", self.says(claude(**named), *does, f"git config alias.x {self.SECRET}; ln -s {self.SECRET} .git/{self.SECRET}"), "failed"),
                                      ("neither", self.says(self.SECRET, *does, f"git config alias.x {self.SECRET}; ln -s {self.SECRET} .git/{self.SECRET}"), "failed")):
            with self.subTest(what), self.working() as (h, run_id, _):
                a = self.do(h, run_id, 1, prompt)[1]
                self.assertEqual(a["end"]["outcome"], outcome)
                self.assertGreater(a["end"]["printed"]["err"], 0)
                self.nowhere(a)
                h.release(run_id, "abandoned")
                self.new_approval()

    def test_no_copy_of_the_memory_of_whoever_knows_the_prompt(self):
        """Greenlight has it before the supervisor does. From when it takes the lease, so before there is a prompt."""
        before = resource.getrlimit(resource.RLIMIT_CORE)
        self.addCleanup(resource.setrlimit, resource.RLIMIT_CORE, before)
        resource.setrlimit(resource.RLIMIT_CORE, (min(4096, before[1]) if before[1] != resource.RLIM_INFINITY else 4096, before[1]))
        with self.at("web"):
            self.assertEqual(resource.getrlimit(resource.RLIMIT_CORE)[0], 0)
            if supervisor.LINUX:
                self.assertEqual(supervisor._LIBC.prctl(3, 0, 0, 0, 0), 0)  # PR_GET_DUMPABLE

    @unittest.skipUnless(supervisor.LINUX, "macOS has no program that gets such a copy whatever the limits are")
    def test_a_host_that_would_take_a_copy_all_the_same(self):
        """Then nobody hears of the prompt: not the supervisor, and Greenlight goes no further."""
        with unittest.mock.patch.object(supervisor, "_LIBC", unittest.mock.Mock(prctl=lambda *_: -1)), self.assertRaisesRegex(OSError, "memory"), self.at("web"):
            self.fail("it has the lease")
        tmp = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory(prefix="greenlight-core-"))).resolve()
        code = supervisor.command()
        code[5] = code[5].replace("supervisor.main()", f"supervisor._LIBC = type('no', (), {{'prctl': lambda *_: -1}}); supervisor.os.read = lambda *_: open('{tmp}/heard', 'w'); supervisor.main()")
        self.assertNotEqual(subprocess.run(code, input=b"{}\n", stderr=subprocess.DEVNULL, env={}).returncode, 0)
        self.assertEqual(os.listdir(tmp), [])

    def test_nor_when_it_does_not_end_well(self):
        with self.working() as (h, run_id, _), unittest.mock.patch.object(attempts, "_allowed", lambda *a: {"timeout_s": 1, "tokens": None, "cents": None}):
            a = self.do(h, run_id, 1, self.says(self.SECRET, after="exec sleep 60"))[1]
            self.assertEqual(a["end"]["outcome"], "timed-out")
            self.nowhere(a)
            h.release(run_id, "abandoned")
        self.new_approval()
        stays = """exec "$PY" -I -S -c 'import os, time; print(os.getpid(), file=open(os.environ["HOME"] + "/pid", "w"), flush=True); time.sleep(60)'"""  # its number is there after its last change of program: on macOS a signal can miss it before that
        for killed in (("core",), ("supervisor", "core")):
            run_id = Children.run_until_killed(self, f"echo {self.SECRET}; echo {self.SECRET} >&2; echo mine > code/a.txt; {stays}", *killed)
            self.nowhere()  # also while it is at work, and for whoever comes after a crash
            self.gone(self.watcher, supervisor.GRACE + supervisor.PATIENCE + 10, self.who[self.watcher])  # until then it has the lease, also when it was killed
            self.nowhere()
            left = self.nobody_left()
            self.assertTrue("supervisor" in killed or not left, "whoever supervises them ends them before it goes")
            for pid, who in left.items():
                self.gone(pid, who=who)  # each got one signal. `confirm` is asked once, and refuses while one of them is there
            (self.worker_home / "pid").unlink()
            self.gone_on(run_id)
            self.new_approval()

    def gone_on(self, run_id):
        """A person confirms that nothing is left, and the run is given up."""
        with self.at("web") as h:
            h.confirm(run_id, "the test ended them")
            attempts.settle(h, run_id, self.env)
            h.reconcile()
            h.release(run_id, "abandoned")

    def test_what_was_written_of_a_session_is_read_with_suspicion(self):
        """Whoever runs as the same user can write there too. What is not what the supervisor writes is not known, and is not repeated."""
        run_id = Children.run_until_killed(self, Children.WORK, "core")
        while self.alive(self.watcher):
            time.sleep(0.05)
        end = self.artifacts(run_id) / "1.end"
        its, good = json.loads(end.read_text()), providers.ADAPTERS["claude"].read(claude())._asdict()
        self.assertEqual((its["why"], its["said"], its["printed"]), ("stopped", None, {"out": 0, "err": 0}))
        with self.at("web") as h:
            run = h.run(run_id)
            a = attempts.of(h.store.db, run_id)[0]
            self.assertEqual(attempts._end(h, run, a, self.env)[1]["exit"], -15)
            for bad in ({**its, "why": self.SECRET}, {**its, "more": 1}, {**its, "exit": "0"}, {**its, "printed": {"out": 0, "err": self.SECRET}}, {**its, "duration_ms": -1}, [], None):
                end.write_text(json.dumps(bad))
                outcome, said, _ = attempts._end(h, run, a, self.env)
                self.assertEqual((outcome, said["reason"], said["exit"], said["printed"]), ("interrupted", "nobody saw it end", None, None))
            for bad in ({**good, "reason": self.SECRET}, {**good, "session": "0b7c9d2e-0000-4000-8000-000000000001"}, {**good, "outcome": self.SECRET}, {**good, "turns": self.SECRET}, {**good, "turns": -1}, {**good, "usage": {**good["usage"], "model": self.SECRET}}, {**good, "more": 1}, [], self.SECRET,
                        {**good, "usage": {**good["usage"], "source": self.SECRET}}, {**good, "usage": {**good["usage"], "input_tokens": None}}, {**good, "usage": {**good["usage"], "provider": "codex"}}, {**good, "usage": {**good["usage"], "cost_usd": -1}}, {**good, "usage": {}}):
                end.write_text(json.dumps({**its, "why": "exited", "exit": 0, "said": bad}))
                outcome, said, _ = attempts._end(h, run, a, self.env)
                self.assertEqual((outcome, said["reason"], said["usage"]), ("failed", "what it printed is not an answer", providers.usage("claude")))
            end.write_text(json.dumps({**its, "why": "exited", "exit": 0, "said": good}))
            self.assertEqual((attempts._end(h, run, a, self.env)[0], attempts._end(h, run, a, self.env)[1]["usage"]), ("done", good["usage"]))

    def test_how_it_can_end(self):
        """AC5: it is only done if its exit, its answer and the worktree all say so."""
        self.limit(max_attempts=3)
        branch = "git checkout -q --orphan other; git commit -q -m x"
        for what, prompt, outcome, reason, exit_ in (
                ("it says that it failed", self.says(claude(subtype="error_during_execution", is_error=True), after="exit 1"), "failed", "it says error_during_execution", 1),
                ("it says that it is done, and fails", self.says(claude(), after="exit 3"), "failed", "it ended with 3", 3), ("it dies", self.says(claude(), after="kill -9 $$"), "failed", "it ended with -9", -9),
                ("it says nothing", "exit 0", "failed", "not an answer", 0), ("it says something else", "echo done", "failed", "not an answer", 0), ("not a text", "printf '\\377'", "failed", "not an answer", 0),
                ("its budget is over", self.says(claude(subtype="error_max_budget_usd", is_error=True), after="exit 1"), "over-budget", "error_max_budget_usd", 1),
                ("the worktree cannot be used", self.says(claude(), branch), "failed", "its worktree cannot be used", 0)):
            with self.subTest(what), self.working() as (h, run_id, _):
                a = self.do(h, run_id, 1, prompt)[1]
                self.assertEqual((a["end"]["outcome"], a["end"]["exit"]), (outcome, exit_))
                self.assertIn(reason, a["end"]["reason"])
                self.assertEqual(a["end"]["work"] is None, what == "the worktree cannot be used")
                h.release(run_id, "abandoned")
                self.new_approval()

    def new_approval(self):
        """The next claim is under another approval of the ticket: its attempts are counted from the beginning."""
        self.wrong = {"web": {"ticket": policy.digest(["another", ids.new_run_id()])}}

    def test_the_provider_of_the_configuration_and_no_other(self):
        """AC3: there is no other one to try, whatever is missing."""
        with self.working() as (h, run_id, _):
            for what, workers in (("none", {}), ("only the other", {"codex": self.worker})):
                self.workers = workers
                with self.subTest(what), self.refused("no worker for claude"):
                    self.do(h, run_id)
            for program, why in (("claude", "is not an absolute path"), (str(self.tmp / "nothing"), "is not an executable file"), (str(self.tmp / "dev/web/run.sh"), "is inside a git repository")):
                self.workers = {"claude": self.worker._replace(program=program), "codex": self.worker}
                with self.subTest(program), self.refused_program(why):
                    self.do(h, run_id)
            self.assertFalse((self.worker_home / "argv").exists())
            self.assertEqual(attempts.of(h.store.db, run_id), [])

    @contextlib.contextmanager
    def refused_program(self, words):
        with self.nothing(), self.assertRaisesRegex(executables.ProgramError, words):
            yield

    def test_who_may_start_one(self):
        """AC2, AC6: whoever holds the lease, in the worktree of that run, with the approvals and the configuration of the claim."""
        with self.working(made=False) as (h, run_id, _):
            with self.refused("is not a directory that can be opened", worktrees.WorktreeError):
                self.do(h, run_id)
            worktrees.create(h, run_id, self.env)
            self.clock += leases.SECONDS
            with self.refused("expired", leases.Stale):
                self.do(h, run_id)
            h.reconcile()
            with self.refused("has to go on first", leases.Stale):
                self.do(h, run_id)
            h.go_on(run_id)
            self.limit(max_attempts=2)
            with self.refused("not the one of the claim"):
                self.do(h, run_id)
        self.assertFalse((self.worker_home / "argv").exists())
        with self.at("api") as h, self.refused("no run", registry.NotFound):
            self.do(h, run_id)

    def test_another_directory_with_its_name(self):
        """The session is in the directory that was looked at, and not in what gets its name later."""
        with self.working() as (h, run_id, where):
            aside = self.tmp / "aside"

            def replaced(_):
                where.rename(aside)
                shutil.copytree(aside, where, symlinks=True)
            def go_on(h_, run_id_, real=leases.Holder.go_on):
                replaced(None)
                return real(h_, run_id_)
            with unittest.mock.patch.object(leases.Holder, "go_on", go_on):
                a = self.do(h, run_id, 1, self.says(claude(), "echo mine > new.txt"))[1]
            self.assertEqual(((aside / "new.txt").exists(), (where / "new.txt").exists()), (True, False))
            self.assertEqual((a["end"]["outcome"], a["end"]["work"]), ("failed", None))
            self.assertEqual(a["end"]["reason"], "its worktree cannot be used")

    def test_a_change_while_the_host_is_asked_for_room(self):
        """That can take a minute, so the worktree is looked at after it."""
        with self.working() as (h, run_id, where):
            with unittest.mock.patch.object(attempts, "_room", lambda *_: self.git("config", "core.hooksPath", self.evil, cwd=where)), self.refused("git configuration", worktrees.WorktreeError):
                self.do(h, run_id)
        self.assertFalse((self.worker_home / "argv").exists())

    def test_an_approval_that_is_over(self):
        with self.working() as (h, run_id, _):
            self.wrong = {"web": {"ticket": ("failed", None)}}
            with self.assertRaises(leases.Blocked):
                self.do(h, run_id)
            self.assertEqual((attempts.of(h.store.db, run_id), self.run_(run_id)["state"]), ([], "blocked"))
        self.assertFalse((self.worker_home / "argv").exists())

    def test_signs_of_the_holder(self):
        """AC4 of B2: a session that lasts longer than a lease keeps it."""
        beats, real = [], leases.Holder.beat

        def beat(h, run_id):
            beats.append(run_id)
            real(h, run_id)
        with self.working() as (h, run_id, _), unittest.mock.patch.object(attempts, "BEAT", 0.2), unittest.mock.patch.object(leases.Holder, "beat", beat):
            self.assertEqual(self.do(h, run_id, 1, self.says(claude(), "sleep 1.2"))[1]["end"]["outcome"], "done")
            self.assertGreaterEqual(len(beats), 3)
        self.assertEqual(attempts.BEAT, leases.SECONDS / 4)

    def test_a_holder_that_was_late(self):
        """The computer slept. The session is ended, and that is written down before anything else."""
        def late(h, run_id):
            self.pid()
            self.clock += leases.SECONDS
            return real(h, run_id)
        real = leases.Holder.beat
        with self.working() as (h, run_id, _), unittest.mock.patch.object(attempts, "BEAT", 0.3), unittest.mock.patch.object(leases.Holder, "beat", late):
            with self.assertRaisesRegex(leases.Stale, "expired"):
                self.do(h, run_id, 1, self.says(claude(), "echo $$ > $HOME/pid; exec sleep 60"))
            self.gone(self.pid())
            a, = attempts.of(h.store.db, run_id)
            self.assertEqual((a["end"]["outcome"], a["end"]["reason"], a["end"]["exit"]), ("interrupted", "it was stopped", -15))
            self.assertEqual(h.reconcile()["state"], "interrupted")


class Codex(Sessions):
    implementer = "codex"

    def test_the_same_with_the_other_provider(self):
        with self.working() as (h, run_id, _):
            self.assertEqual(self.do(h, run_id, 1, self.says(claude()))[1]["end"]["outcome"], "failed")  # an answer of another provider is none
            a = self.do(h, run_id, 2, self.says(codex(), "echo x > code/a.txt"))[1]
            self.assertEqual((a["provider"], a["end"]["outcome"], a["end"]["usage"]["input_tokens"], a["end"]["usage"]["cost_usd"], a["end"]["work"]["changed"]), ("codex", "done", 500, None, 1))
            self.assertEqual((self.worker_home / "argv").read_text().split("\n")[:-1], providers.ADAPTERS["codex"].argv({}))

    def test_a_budget_that_could_not_be_kept(self):
        """AC4: Codex does not say what it costs."""
        self.limit(budget={"codex": {"run": {"cents": 100}}, "claude": {"run": {"cents": 1}}})
        with self.working() as (h, run_id, _), self.refused("does not say how many it uses"):
            self.do(h, run_id)
        self.assertEqual(self.sql("SELECT * FROM attempts"), [])


class Limits(Sessions):
    """AC4."""

    def allowed(self, a):
        return a["tokens"], a["cents"]

    def test_attempts(self):
        """One, and two corrections. They are counted for each approval of the ticket, also in another run."""
        with self.working() as (h, run_id, _):
            for n in (1, 2):
                self.do(h, run_id, n, "exit 1")
            h.release(run_id, "abandoned")
        with self.working() as (h, run_id, _):
            self.assertEqual(self.do(h, run_id, 1, "exit 1")[1]["end"]["outcome"], "failed")
            with self.refused("3 attempts were made under this approval of the ticket, and 3 are allowed", attempts.Exhausted):
                self.do(h, run_id, 2)
            h.release(run_id, "abandoned")
        with self.working(issue=13) as (h, run_id, _):
            self.do(h, run_id, 1, "exit 1")
            h.release(run_id, "abandoned")
        with self.working("api") as (h, run_id, _):
            self.do(h, run_id, 1, "exit 1")

    def test_a_budget_for_each_scope(self):
        """What a session may use is the least of what is left in each. It is told to a provider that can keep to it."""
        self.limit(budget={"claude": {"attempt": {"cents": 100, "tokens": 5000}, "run": {"cents": 130, "tokens": 9000}, "ticket": {"cents": 160, "tokens": 6000}}, "codex": {"attempt": {"cents": 1}}})
        with self.working() as (h, run_id, _):
            a = self.do(h, run_id, 1, self.says(claude(total_cost_usd=0.501)))[1]
            self.assertEqual((self.allowed(a), a["end"]["outcome"]), ((5000, 100), "done"))
            self.assertEqual((self.worker_home / "argv").read_text().split("\n")[-3:-1], ["--max-budget-usd", "1.00"])
            a = self.do(h, run_id, 2, self.says(claude(total_cost_usd=0.5)))[1]
            self.assertEqual(self.allowed(a), (6000 - 2241, 130 - 51))  # half a cent more is a cent more
            h.release(run_id, "abandoned")
        with self.working() as (h, run_id, _):
            a = self.do(h, run_id, 1, self.says(claude(total_cost_usd=0.6)))[1]
            self.assertEqual((self.allowed(a), a["end"]["outcome"], a["end"]["reason"], a["end"]["over"]), ((6000 - 2 * 2241, 160 - 101), "over-budget", "it used more tokens and cents than it was allowed", ["tokens", "cents"]))
            h.release(run_id, "abandoned")

    def test_what_it_costs(self):
        """To the next cent, whatever the number is, and nothing that it says keeps the end from being recorded."""
        for cost, cents in ((0, 0), (0.01, 1), (0.010000001, 2), (0.07, 7), (0.29, 29), (1.1, 110), (1e-300, 1), (1e308, 10 ** 310)):
            with self.subTest(cost):
                self.assertEqual(attempts._MEASURES["cents"]({"cost_quality": "estimated", "cost_usd": cost}), cents)
        self.limit(budget={"claude": {"attempt": {"cents": 1}}})
        with self.working() as (h, run_id, _):
            for n, (other, outcome, over) in enumerate((({"total_cost_usd": 1e308}, "over-budget", ["cents"]), ({"total_cost_usd": 5, "is_error": True}, "failed", ["cents"]), ({"total_cost_usd": None}, "failed", [])), 1):
                a = self.do(h, run_id, n, self.says(claude(**other)))[1]
                self.assertEqual((a["end"]["outcome"], a["end"]["over"]), (outcome, over))
            self.assertEqual(a["end"]["reason"], "it had a budget, and does not say what it used")

    def test_a_budget_that_is_used_up(self):
        self.limit(budget={"claude": {"ticket": {"cents": 50}}})
        with self.working() as (h, run_id, _):
            self.assertEqual(self.do(h, run_id, 1, self.says(claude(total_cost_usd=0.5)))[1]["end"]["outcome"], "done")
            with self.refused("the budget of the ticket is used up: 50 of 50 cents", attempts.Exhausted):
                self.do(h, run_id, 2)
            h.release(run_id, "abandoned")
        with self.working(issue=13) as (h, run_id, _):
            self.assertEqual(self.allowed(self.do(h, run_id)[1]), (None, 50))

    def test_what_an_attempt_used_is_not_known(self):
        """It counts for all that it was allowed, and never for nothing."""
        self.limit(budget={"claude": {"attempt": {"cents": 40}, "run": {"cents": 70}}})
        with self.working() as (h, run_id, _):
            self.assertEqual(self.allowed(self.do(h, run_id, 1, "exit 1")[1]), (None, 40))
            self.assertEqual(self.allowed(self.do(h, run_id, 2, "exit 1")[1]), (None, 30))
            with self.refused("used up: 70 of 70 cents", attempts.Exhausted):
                self.do(h, run_id, 3)

    def test_an_attempt_from_before_there_was_a_budget(self):
        with self.working() as (h, run_id, _):
            self.do(h, run_id, 1, "exit 1")
            h.release(run_id, "abandoned")
        self.limit(budget={"claude": {"ticket": {"tokens": 10_000}}})
        with self.working() as (h, run_id, _), self.refused("is not known", attempts.Exhausted):
            self.do(h, run_id)

    def test_time(self):
        with self.working() as (h, run_id, _), unittest.mock.patch.object(attempts, "_allowed", lambda *a: {"timeout_s": 1, "tokens": None, "cents": None}):
            a = self.do(h, run_id, 1, self.says(claude(), "echo $$ > $HOME/pid", after="exec sleep 60"))[1]
            self.assertEqual((a["end"]["outcome"], a["end"]["reason"], a["end"]["exit"], a["end"]["usage"]["cost_usd"]), ("timed-out", "its time was over", -15, 0.254))
            self.assertTrue(1000 <= a["end"]["duration_ms"] < 5000)
            self.gone(self.pid())

    def test_whoever_is_done_too_late(self):
        """Its time was over when it ended by itself, although nobody had looked yet."""
        with self.working() as (h, run_id, _), unittest.mock.patch.object(attempts, "_allowed", lambda *a: {"timeout_s": 0.2, "tokens": None, "cents": None}):
            self.assertEqual(self.do(h, run_id, 1, self.says(claude(), "trap '' TERM; sleep 0.4"))[1]["end"]["outcome"], "timed-out")

    def test_what_does_not_want_to_end(self):
        """It is asked first, and then killed, with all that it started."""
        with self.working() as (h, run_id, _), unittest.mock.patch.object(attempts, "_allowed", lambda *a: {"timeout_s": 3, "tokens": None, "cents": None}):
            a = self.do(h, run_id, 1, "trap 'echo asked >> $HOME/asked' TERM; sleep 60 & echo $! > $HOME/pid; while true; do sleep 0.1; done")[1]
            self.assertEqual((a["end"]["outcome"], a["end"]["exit"]), ("timed-out", -9))
            self.assertEqual((self.worker_home / "asked").read_text(), "asked\n")  # once
            self.assertFalse(self.alive(self.pid()))

    def test_it_ends_well_when_it_is_asked(self):
        with self.working() as (h, run_id, _), unittest.mock.patch.object(attempts, "_allowed", lambda *a: {"timeout_s": 3, "tokens": None, "cents": None}):
            a = self.do(h, run_id, 1, f"trap 'echo kept > code/a.txt; exit 0' TERM\n{self.says(claude(), after='')}while true; do sleep 0.1; done")[1]
            self.assertEqual((a["end"]["outcome"], a["end"]["exit"], a["end"]["work"]["changed"]), ("timed-out", 0, 1))

    def test_what_it_prints(self):
        """Both of its outputs count together. No more than that is ever read, and none of it is written anywhere: what is over it is not even kept in memory."""
        with self.working() as (h, run_id, _), unittest.mock.patch.object(attempts, "BYTES", 100_000), unittest.mock.patch.object(supervisor, "GRACE", 60), self.bystanders(run_id):
            began = time.monotonic()
            for n, prompt, exit_ in ((1, "trap '' TERM; yes | head -c 3000000; exec sleep 30", (-9,)), (2, "trap '' TERM; (yes | head -c 60000; yes | head -c 3000000 >&2); exec sleep 30", (-9,)), (3, self.says(claude(result="x" * 99_000), "yes | head -c 1000 >&2"), (0, -9))):  # the last one can have ended by itself
                a = self.do(h, run_id, n, prompt)[1]
                self.assertEqual((a["end"]["outcome"], a["end"]["reason"], a["end"]["usage"]["quality"], sum(a["end"]["printed"].values())), ("failed", "it printed too much", "unknown", 100_000))
                self.assertIn(a["end"]["exit"], exit_)  # and it is not asked first
                self.assertEqual(sorted(f.name for f in self.artifacts(run_id).iterdir()), sorted(f"{i}.{x}" for i in range(1, n + 1) for x in ("end", "processes")))
                self.assertLess(sum(f.stat().st_size for f in self.artifacts(run_id).iterdir()), 3000)
            self.assertLess(time.monotonic() - began, 20)
            h.release(run_id, "abandoned")
        self.new_approval()
        with self.working() as (h, run_id, _), unittest.mock.patch.object(attempts, "BYTES", 100_000):
            long = claude(result="x" * (99_999 - len(claude(result=""))))
            self.assertEqual(self.do(h, run_id, 1, self.says(long))[1]["end"]["outcome"], "done")  # to the last byte
            prompt = self.says(claude(), "bash -c 'trap \"trap \\\"\\\" TERM; head -c 200000 /dev/zero; exit\" TERM; echo $$ > $HOME/pid; while true; do sleep 0.1; done' >&2 &\nwhile [ ! -s $HOME/pid ]; do sleep 0.05; done")
            a = self.do(h, run_id, 2, prompt)[1]  # and what stays behind, when it is asked to end
            self.assertEqual((a["end"]["outcome"], a["end"]["reason"], a["end"]["stopped"] > 0), ("failed", "it printed too much", True))
            a = self.do(h, run_id, 3, self.says(claude(), after="yes '' | head -c 3000000; exec sleep 30"))[1]  # there was a whole answer, and then more than there may be
            self.assertEqual((a["end"]["reason"], a["end"]["usage"]["quality"]), ("it printed too much", "unknown"))
        self.assertLessEqual(attempts.BYTES, 8 << 20)

    def test_how_much_of_it_is_read(self):
        """One byte more than may be printed, of both together, and only to know that there is more."""
        says = self.tmp / "read"
        counts = f"import os; real, me = os.read, os.getpid(); supervisor.os.read = lambda fd, n: (lambda part: (n in (4096, 1 << 20) or os.getpid() != me or open('{says}', 'a').write(str(len(part)) + ' '), part)[1])(real(fd, n))"
        with self.working() as (h, run_id, _), unittest.mock.patch.object(attempts, "BYTES", 100_000), self.supervised_with(counts):
            self.do(h, run_id, 1, "(yes | head -c 3000000 >&2) & yes | head -c 3000000; wait")
            self.assertEqual(sum(map(int, says.read_text().split())), 100_001)

    def test_all_of_it_is_read(self):
        """Also when everybody is gone before that, and it takes a while."""
        slowly = "import os, time; real, me = os.read, os.getpid(); supervisor.os.read = lambda fd, n: real(fd, n) if n in (4096, 1 << 20) or os.getpid() != me else time.sleep(0.02) or real(fd, min(n, 1000))"
        with self.working() as (h, run_id, _), self.supervised_with(slowly):
            a = self.do(h, run_id, 1, self.says(claude(result="x" * 20_000)))[1]
            self.assertEqual((a["end"]["outcome"], a["end"]["printed"]["out"]), ("done", len(claude(result="x" * 20_000)) + 1))

    def test_what_it_takes_to_read_an_answer(self):
        """The most memory is for one that is made for it: a list of lists. It is a multiple of what may be printed, and nothing else has a part in it."""
        for provider, text in (("claude", "[" + "[]," * 33_000 + "[]]"), ("codex", '{"type":""}\n' * 8_300)):
            tracemalloc.start()
            try:
                with contextlib.suppress(LookupError, TypeError, ValueError):
                    providers.ADAPTERS[provider].read(text)
                self.assertLess(tracemalloc.get_traced_memory()[1], 40 * len(text), provider)
            finally:
                tracemalloc.stop()

    def test_a_long_prompt(self):
        """It goes in as it is read, and whoever does not read it is not waited for."""
        text = "#" + "x" * 300_000 + "\n"
        with self.working() as (h, run_id, _):
            self.assertEqual(self.do(h, run_id, 1, text + self.says(claude()))[1]["end"]["outcome"], "done")
            pathlib.Path(self.worker.program).write_text(f"#!/bin/sh\ncat <<'END'\n{claude()}\nEND\n")
            self.assertEqual(self.do(h, run_id, 2, text)[1]["end"]["outcome"], "done")

    def test_a_large_file(self):
        """The kernel keeps every file of a session small, whoever writes it."""
        with self.working() as (h, run_id, where), unittest.mock.patch.object(attempts, "FILE", 50_000):
            a = self.do(h, run_id, 1, self.says(claude(), "bash -c 'head -c 3000000 /dev/zero > code/big'; echo $? > $HOME/how", "ulimit -Hf > $HOME/most", "ulimit -Hc > $HOME/core"))[1]
            self.assertEqual((a["end"]["outcome"], (where / "code/big").stat().st_size), ("done", 50_000))
            self.assertEqual([(self.worker_home / n).read_text().strip() for n in ("how", "most", "core")], [str(128 + signal.SIGXFSZ), str(50_000 // 1024), "0"])  # and nobody can raise it

    def test_no_room_on_the_disk(self):
        """It is asked for before anything begins. Nothing is recorded, so it can be tried again."""
        for where, what in ((statefiles, "SPARE"), (attempts, "DISK")):
            with self.subTest(what), self.working() as (h, run_id, _):
                self.env["LOAD_CHECK"] = self.program("asked", f"touch {self.tmp}/asked")
                with unittest.mock.patch.object(where, what, 1 << 60), self.refused("the disk has no room for a session", attempts.Deferred):
                    self.do(h, run_id)
                self.assertFalse((self.tmp / "asked").exists())
                self.assertFalse((self.worker_home / "argv").exists())
                self.assertEqual(self.run_(run_id)["state"], "active")
                h.release(run_id, "abandoned")

    def test_a_disk_that_nobody_named(self):
        """Without a TMPDIR everybody writes in /tmp, which can be another disk."""
        for env, places in (({}, ["/tmp"]), ({"HOME": str(self.tmp), "TMPDIR": str(self.worker_home)}, [str(self.tmp), str(self.worker_home)]), ({"HOME": "/no/where", "TMPDIR": "/no/where"}, ["/tmp"]), ({"HOME": os.path.relpath(self.tmp), "TMPDIR": os.path.relpath(self.worker_home)}, ["/tmp"])):  # what cannot be used is not used, and then it is /tmp
            self.assertEqual(statefiles.places(env), places)
        with unittest.mock.patch.object(statefiles.os, "access", lambda place, _: place != str(self.worker_home)):  # a home can have directories that can be written to when it cannot
            for env, places in (({"TMPDIR": str(self.worker_home)}, ["/tmp"]), ({"HOME": str(self.worker_home)}, [str(self.worker_home), "/tmp"])):
                self.assertEqual(statefiles.places(env), places)
        self.assertNotIn("TMPDIR", self.worker.env)
        slash_tmp = os.stat("/tmp").st_dev, os.stat("/tmp").st_ino

        def free(place):
            st = os.fstat(place) if isinstance(place, int) else os.stat(place)
            return 0 if (st.st_dev, st.st_ino) == slash_tmp else 9 << 30
        with self.working() as (h, run_id, _):
            with unittest.mock.patch.object(statefiles, "free", free), self.refused("the disk has no room", attempts.Deferred):
                self.do(h, run_id)
            with self.supervised_with(f"import os; supervisor.statefiles.free = lambda fd: 0 if (os.fstat(fd).st_dev, os.fstat(fd).st_ino) == {slash_tmp} else 9 << 30"):
                self.assertEqual(self.do(h, run_id)[1]["end"]["reason"], "the disk was getting full")
            self.assertFalse((self.worker_home / "argv").exists())

    def test_the_disk_gets_full_before_it_begins(self):
        """LOAD_CHECK, the worktree and the approvals take their time. It is asked for once more, right before, and the supervisor does so where it is."""
        with self.working() as (h, run_id, _):
            free = [9 << 30]

            def go_on(h_, run_id_, real=leases.Holder.go_on):
                free[0] = (5 << 30) - 1
                return real(h_, run_id_)
            with unittest.mock.patch.object(leases.Holder, "go_on", go_on), unittest.mock.patch.object(statefiles, "free", lambda _: free[0]), self.refused("the disk has no room", attempts.Deferred):
                self.do(h, run_id)
            self.assertEqual(attempts.of(h.store.db, run_id), [])
            with self.supervised_with(f"supervisor.statefiles.free = lambda _: {(5 << 30) - 1}"):
                a = self.do(h, run_id)[1]
                self.assertEqual((a["end"]["outcome"], a["end"]["reason"]), ("interrupted", "the disk was getting full"))
            with self.supervised_with(f"free, real = [9 << 30], supervisor.write; supervisor.statefiles.free = lambda _: free[0]; supervisor.write = lambda *a: free.__setitem__(0, {(5 << 30) - 1}) or real(*a)"):  # while it writes down who the provider is
                self.assertEqual(self.do(h, run_id, 2)[1]["end"]["reason"], "the disk was getting full")
            with self.supervised_with(f"supervisor.statefiles.free = lambda _: {(5 << 30) - 1}"):
                self.env["LOAD_CHECK"] = self.program("asked", f"touch {self.tmp}/asked")
                checkpoints.noted(h, run_id, attempts.of(h.store.db, run_id), self.env)  # the end of the second one, which would be written down now
                with self.refused("LOAD_CHECK gave no answer", attempts.Deferred):
                    self.do(h, run_id, 3)
            self.assertFalse((self.worker_home / "argv").exists() or (self.tmp / "asked").exists())

    def test_the_disk_gets_full_after_it_ended(self):
        """Something that it left behind goes on writing. It is not done then, whatever it said."""
        with self.working() as (h, run_id, _):
            says = self.worker_home / "free"
            says.write_text(str(9 << 30))
            left = "bash -c 'trap \"trap \\\"\\\" TERM; echo 1 > $HOME/new; mv $HOME/new $HOME/free\" TERM; echo $$ > $HOME/pid; while true; do sleep 0.1; done' >/dev/null 2>&1 &\nwhile [ ! -s $HOME/pid ]; do sleep 0.05; done"  # when it is asked to end
            with self.supervised_with(f"import os; supervisor.statefiles.free = lambda _: 9 << 30 if int(open('{says}').read()) > 1 or int(open('{self.worker_home}/pid').read()) not in supervisor.table() else 1"), unittest.mock.patch.object(supervisor, "GRACE", 30):
                a = self.do(h, run_id, 1, self.says(claude(), left))[1]
                self.assertEqual((a["end"]["outcome"], a["end"]["reason"], a["end"]["exit"], self.alive(self.pid())), ("interrupted", "the disk was getting full", 0, False))
                says.write_text(str(9 << 30))
                self.assertEqual(self.do(h, run_id, 2)[1]["end"]["outcome"], "done")
            with self.supervised_with(f"supervisor.statefiles.free = lambda _: int(open('{says}').read()); supervisor._nobody_has = lambda _: open('{says}', 'w').write('1')"):  # at the last look of all
                a = self.do(h, run_id, 3)[1]
                self.assertEqual((a["end"]["outcome"], a["end"]["reason"]), ("interrupted", "the disk was getting full"))

    def test_the_disk_gets_full_meanwhile(self):
        """Whoever fills it, the session ends at once, and safely: what it made is still there. What is free is a number of the test."""
        with self.working() as (h, run_id, where), self.bystanders(run_id):
            says = self.worker_home / "free"
            for n, free, outcome in ((1, (1 << 30) - 1, "interrupted"), (2, (5 << 30) - 1, "interrupted"), (3, 5 << 30, "done")):  # less than is spared; more gone than a session may take; and as much as it may
                says.write_text(str(9 << 30))
                with self.supervised_with(f"supervisor.statefiles.free = lambda _: int(open('{says}').read())"), unittest.mock.patch.object(supervisor, "GRACE", 60):
                    a = self.do(h, run_id, n, self.says(claude(), f"trap '' TERM; echo {n} > code/mine; echo {free} > $HOME/new; mv $HOME/new $HOME/free", after="exec sleep 0.8" if outcome == "done" else "exec sleep 30"))[1]
                self.assertEqual((a["end"]["outcome"], a["end"]["reason"], a["end"]["exit"]), ("interrupted", "the disk was getting full", -9) if outcome != "done" else ("done", "", 0))
                self.assertEqual((where / "code/mine").read_text(), f"{n}\n")

    def test_what_it_prints_when_it_is_asked_to_end(self):
        """It has until its grace is over, unless it fills the disk with it."""
        prompt = "trap 'trap \"\" TERM; yes | head -c 3000000; sleep 30' TERM; while true; do sleep 0.1; done"  # what it starts then is asked to end too, and does not listen
        with self.working() as (h, run_id, _), unittest.mock.patch.object(attempts, "BYTES", 100_000), unittest.mock.patch.object(supervisor, "GRACE", 60), \
                unittest.mock.patch.object(attempts, "_allowed", lambda *a: {"timeout_s": 2, "tokens": None, "cents": None}):
            began = time.monotonic()
            a = self.do(h, run_id, 1, prompt)[1]
            self.assertEqual((a["end"]["outcome"], a["end"]["exit"]), ("timed-out", -9))
            self.assertLess(time.monotonic() - began, 20)

    def program(self, name, text):
        p = self.tmp / "bin" / name
        p.write_text(f"#!/bin/bash\n{text}\n")
        p.chmod(0o755)
        return f"{p} --for 'a session'"

    def test_load_check(self):
        """It runs before a session. Any answer but 0 defers it, and nothing is recorded."""
        with self.working() as (h, run_id, _):
            self.env["LOAD_CHECK"] = self.program("load", f"echo \"$#$2\" > {self.tmp}/asked; env > {self.tmp}/env; exit 1")
            self.env |= {"MINE": "its own", "NO_TEXT": "\udcff", "PATH": f"{self.tmp}:/usr/bin:/bin"}
            self.asked.clear()
            with self.refused("this is not the moment (exit 1)", attempts.Deferred):
                self.do(h, run_id)
            self.assertEqual(((self.tmp / "asked").read_text(), self.asked, self.run_(run_id)["state"]), ("2a session\n", [], "active"))
            self.assertIn("MINE=its own\nPATH=/usr/bin:/bin\n", "\n".join(sorted((self.tmp / "env").read_text().splitlines())))
            for bad, why in (("load", "is not an absolute path"), ("'", "is not a command"), (str(self.tmp / "nothing"), "is not an executable file")):
                self.env["LOAD_CHECK"] = bad
                with self.refused_program(why):
                    self.do(h, run_id)
            self.assertFalse((self.worker_home / "argv").exists())
            self.env["LOAD_CHECK"] = self.program("load", "exit 0")
            self.assertEqual(self.do(h, run_id)[1]["end"]["outcome"], "done")
            self.env["LOAD_CHECK"] = "  "
            self.assertEqual(self.do(h, run_id, 2)[1]["end"]["outcome"], "done")
            self.assertEqual(sorted(f.name for f in self.artifacts(run_id).iterdir()), ["1.end", "1.processes", "2.end", "2.processes"])

    def test_load_check_is_supervised_too(self):
        """It has a limit for its time and for what it prints, and nothing that it started stays."""
        with self.working() as (h, run_id, _), self.bystanders(run_id), unittest.mock.patch.object(attempts, "BYTES", 100_000):
            for text, why, room in ((f"echo $$ > {self.worker_home}/pid; exec sleep 60", "gave no answer", 1), (f"sleep 60 & echo $! > {self.worker_home}/pid; exit 1", "exit 1", 60), (f"echo $$ > {self.worker_home}/pid; yes | head -c 3000000; exit 0", "gave no answer", 60)):
                self.env["LOAD_CHECK"] = self.program("load", text)
                with self.subTest(text), unittest.mock.patch.object(attempts, "ROOM", room), self.refused(why, attempts.Deferred):
                    self.do(h, run_id)
                self.assertFalse(self.alive(self.pid()))
                (self.worker_home / "pid").unlink()
            self.env["LOAD_CHECK"] = self.program("load", f"sleep 60 & echo $! > {self.worker_home}/pid; exit 0")
            self.assertEqual(self.do(h, run_id)[1]["end"]["outcome"], "done")
            self.assertFalse(self.alive(self.pid()))
        self.assertEqual(attempts.ROOM, 60)

    def test_what_load_check_left_is_not_proved_to_be_gone(self):
        """Then the run keeps its lease, and there is no session, until a person has looked."""
        with self.working() as (h, run_id, _):
            self.env["LOAD_CHECK"] = self.program("load", f"{AWAY} {self.worker_home}/pid; exit 0")
            with self.supervised_with(BLIND), self.assertRaisesRegex(leases.Alive, "a person has to look"):
                self.do(h, run_id)
            self.assertEqual(attempts.of(h.store.db, run_id), [])
            with self.nothing():
                for what in (lambda: self.do(h, run_id), lambda: h.release(run_id, "abandoned")):
                    with self.assertRaisesRegex(leases.Alive, "a person has to look"):
                        what()
            self.finish(self.pid())
            session, = h.confirm(run_id, "it was a sleep, and it is gone")
            self.assertRegex(session, r"^load-[0-9a-f]{16}$")
            self.env.pop("LOAD_CHECK")
            self.assertEqual(self.do(h, run_id)[1]["end"]["outcome"], "done")

    refused_program = Attempt.refused_program
    new_approval = Attempt.new_approval


# A child that leaves its session, closes what it inherited, and starts another one, as Node does and a daemon does
DAEMON = textwrap.dedent('''\
    import os, sys, time, signal
    if os.fork():
        time.sleep(float(sys.argv[2]))
        os._exit(0)
    os.setsid()
    os.closerange(3, 256)
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    if os.fork() == 0:
        open(os.environ["HOME"] + "/" + sys.argv[1], "w").write(str(os.getpid()))
        time.sleep(60)
    os._exit(0)
''')


class Children(Sessions):
    """AC7: what a run started keeps its lease for as long as it is alive, wherever it went."""

    def daemon(self, name="pid", stay=1.5):
        (self.tmp / "bin" / "daemon.py").write_text(DAEMON)
        return f"$PY -I -S {self.tmp}/bin/daemon.py {name} {stay}"

    def test_what_stays_behind_is_ended(self):
        """In its group, in another one, and in a session of its own whose parents are gone. And nobody else, however alike."""
        with self.working() as (h, run_id, _), self.bystanders(run_id):
            a = self.do(h, run_id, 1, self.says(claude(), "sleep 60 & echo $! > $HOME/pid1", "set -m; sleep 60 & echo $! > $HOME/pid2", self.daemon("pid3"), "set +m; (sleep 60 & echo $! > $HOME/pid4)"))[1]  # the parent of the last one is gone before anybody looks
            self.assertEqual((a["end"]["outcome"], a["end"]["stopped"]), ("done", 4))
            for n in (1, 2, 3, 4):
                self.assertFalse(self.alive(self.pid(f"pid{n}")))
            known = json.loads((self.artifacts(run_id) / "1.processes").read_text())
            self.assertEqual({k: v for k, v in known.items() if k not in ("sessions", "mark")}, {"boot": supervisor.boot(), "pids": {}, "over": True})

    @unittest.skipUnless(supervisor.LINUX, "macOS does not give an orphan to whoever started its parents: there this one gets away (#47)")
    def test_who_hides_in_every_way(self):
        """A session of its own, nothing of what the provider was given, no mark, and parents that are gone at once. The supervisor has adopted it."""
        with self.working() as (h, run_id, _), self.bystanders(run_id):
            a = self.do(h, run_id, 1, self.says(claude(), f"/usr/bin/env -i HOME=$HOME {self.daemon(stay=0).replace('$PY', PYTHON)} </dev/null >/dev/null 2>&1", "while [ ! -s $HOME/pid ]; do sleep 0.02; done"))[1]
            self.assertEqual((a["end"]["outcome"], a["end"]["stopped"], self.alive(self.pid())), ("done", 1, False))

    @unittest.skipIf(supervisor.LINUX, "there it is a child of the supervisor, seen or not")
    def test_one_look_that_shows_nobody_is_not_enough(self):
        """Whoever begins while the list is made is only in the next one."""
        late = f"""import pathlib
def follow(known, now, *a, real=supervisor.follow, pid=pathlib.Path('{self.worker_home}/pid'), empty=[]):
    theirs = int(pid.read_text() or 0) if pid.exists() else 0
    found = real(known, now if empty else {{p: row for p, row in now.items() if p != theirs}}, *a)
    empty += [1] * (not found['pids'])
    return found
supervisor.follow = follow
"""  # it is hidden until one look was empty, and not from the next one on
        hides = f"/usr/bin/env -i HOME=$HOME {PYTHON} -I -S -c 'import os, time; os.setsid(); os.closerange(0, 256); os.write(os.open(os.environ[\"HOME\"] + \"/pid\", os.O_CREAT | os.O_WRONLY), str(os.getpid()).encode()); os.closerange(0, 256); time.sleep(60)' &\nwhile [ ! -s $HOME/pid ]; do sleep 0.05; done"
        with self.working() as (h, run_id, _), self.supervised_with(f"exec({late!r})"):
            a = self.do(h, run_id, 1, self.says(claude(), hides, after="exec >&- 2>&-; sleep 0.5; exit 0"))[1]  # its outputs are known to be closed before it ends
            self.assertEqual((a["end"]["outcome"], a["end"]["stopped"], self.alive(self.pid())), ("done", 1, False))

    def test_two_supervisors_at_the_same_time(self):
        """Each ends its own, also when both sessions are the same program with the same prompt."""
        tmp = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory(prefix="greenlight-core-"))).resolve()
        where = os.open(tmp, os.O_RDONLY)
        self.addCleanup(os.close, where)
        both = [Supervisor.start(self, tmp / n, where, argv=["/bin/sh", "-c", f"sleep 60 & echo $! > {tmp}/{n}.pid; sleep 60"], mark=f"{n} {os.getpid()}", timeout_s=t) for n, t in (("a", 1), ("b", 60))]
        self.assertEqual(both[0].wait(20), 0)
        self.assertEqual(json.loads((tmp / "a.end").read_text())["why"], "timed-out")
        a, b = (int((tmp / f"{n}.pid").read_text()) for n in "ab")
        self.assertEqual((self.alive(a), self.alive(b)), (False, True))
        both[1].stdin.close()
        self.assertEqual((both[1].wait(20), self.alive(b)), (0, False))

    def test_whoever_cannot_be_ended(self):
        """A program of another user, for example. Nobody waits for ever, the lease stays, and it is named."""
        with self.working() as (h, run_id, _):
            with self.supervised_with(HELPLESS), self.assertRaisesRegex(leases.Alive, "still alive"):
                self.do(h, run_id, 1, self.says(claude(), "sleep 60 & echo $! > $HOME/pid"))
            alive = str(self.pid())
            with self.nothing():
                for what in (lambda: h.release(run_id, "abandoned"), lambda: h.confirm(run_id, "I think so"), lambda: self.do(h, run_id, 2)):  # what is known to be alive cannot be confirmed away
                    with self.assertRaisesRegex(leases.Alive, alive):
                        what()
            self.finish(self.pid())
            with self.assertRaisesRegex(leases.Alive, "a person has to look"):
                attempts.settle(h, run_id, self.env)
            self.assertEqual(h.confirm(run_id, "it is gone"), ["1"])
            a = attempts.settle(h, run_id, self.env)
            self.assertEqual((a["end"]["outcome"], a["end"]["exit"], a["end"]["usage"]["cost_usd"]), ("done", 0, 0.254))  # what is known of it is not lost

    def test_a_supervisor_that_fails(self):
        """It ends the session before it goes, and says nothing of its end."""
        with self.working() as (h, run_id, _):
            with self.supervised_with("real, looks = supervisor.follow, []; supervisor.follow = lambda *a: looks.append(1) or (real(*a) if len(looks) < 4 else {}['a mistake'])"), self.assertRaisesRegex(leases.Alive, "a person has to look"):
                self.do(h, run_id, 1, self.WORK)
            self.gone(self.pid())

    def test_somebody_who_got_away(self):
        """Nobody sees it. It still has the output of the session, and that is enough to know that somebody is there."""
        with self.working() as (h, run_id, _):
            with self.supervised_with(BLIND), self.assertRaisesRegex(leases.Alive, "a person has to look"):
                self.do(h, run_id, 1, self.says(claude(), f"{AWAY} $HOME/pid"))
            self.assertTrue(self.alive(self.pid()))
        self.finish(self.pid())
        self.assertIn("a person has to look", self.reconcile()["web"])  # that it was the only one is not known to anybody here
        with self.at("api") as h, self.refused("only one can be", leases.Held):  # and the host stays taken
            h.claim(ids.new_run_id(), 12)
        with self.at("web") as h:
            h.confirm(run_id, "it was a sleep, and it is gone")
            attempts.settle(h, run_id, self.env)
        self.assertEqual(self.reconcile(), {"web": "interrupted"})

    def test_somebody_who_got_away_without_a_word(self):
        """A daemon that prints nowhere. Whatever else it keeps open tells that it is there."""
        quiet = f"/usr/bin/env -i /bin/sleep 60 </dev/null >/dev/null 2>&1 & echo $! > $HOME/pid"
        with self.working() as (h, run_id, _):
            with self.supervised_with(BLIND), self.assertRaisesRegex(leases.Alive, "a person has to look"):
                self.do(h, run_id, 1, self.says(claude(), quiet))
            self.finish(self.pid())
            h.confirm(run_id, "it is gone")
            self.assertEqual(attempts.settle(h, run_id, self.env)["end"]["outcome"], "done")

    def test_no_two_marks_are_the_same(self):
        with unittest.mock.patch.object(attempts.os, "urandom", side_effect=[b"a" * 16, b"b" * 16]) as given:
            self.assertEqual([attempts._mark("run_x", 1) for _ in range(2)], [f"run_x.1.{'61' * 16}", f"run_x.1.{'62' * 16}"])
        self.assertEqual(given.call_args_list, [unittest.mock.call(16)] * 2)

    @unittest.skipIf(supervisor.LINUX, "there it is a child of the supervisor, whatever it keeps")
    def test_somebody_who_kept_only_an_output(self):
        """After too much was printed nothing is read any more. Whether somebody has the other end of it is looked at all the same."""
        keeps = f"/usr/bin/env -i HOME=$HOME {PYTHON} -I -S -c 'import os, time; os.closerange(3, 256); open(os.environ[\"HOME\"] + \"/pid\", \"w\").write(str(os.getpid())); time.sleep(60)' &\nwhile [ ! -s $HOME/pid ]; do sleep 0.05; done\nyes | head -c 100001"  # all of it is read, so whoever writes it is done
        with self.working() as (h, run_id, _), unittest.mock.patch.object(attempts, "BYTES", 100_000):
            with self.supervised_with(BLIND), self.assertRaisesRegex(leases.Alive, "a person has to look"):
                self.do(h, run_id, 1, keeps)
            self.finish(self.pid())

    def test_the_lock_is_not_given_to_a_provider(self):
        """Whoever has it could let go of it, or keep it for ever."""
        theirs = "import fcntl, os, stat; got = []\nfor fd in range(3, 256):\n    try: stat.S_ISREG(os.fstat(fd).st_mode) or os.fstat(-1); fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB); got.append(fd)\n    except OSError: pass\nopen(os.environ['HOME'] + '/WHO', 'w').write(repr(got))"
        with self.working() as (h, run_id, _):
            self.env["LOAD_CHECK"] = f'{PYTHON} -I -S -c "{theirs.replace("WHO", "load")}"'
            self.env["HOME"] = str(self.worker_home)
            self.assertEqual(self.do(h, run_id, 1, self.says(claude(), f"$PY -I -S - <<'END'\n{theirs.replace('WHO', 'provider')}\nEND"))[1]["end"]["outcome"], "done")
            self.assertEqual([(self.worker_home / who).read_text() for who in ("load", "provider")], ["[]", "[]"])

    def test_a_confirmation(self):
        """It is of one session of one run, needs a reason, and stays."""
        with self.working() as (h, run_id, _):
            with self.nothing():
                self.assertEqual(h.confirm(run_id, "nothing to confirm"), [])
            with self.supervised_with(BLIND), self.assertRaises(leases.Alive):
                self.do(h, run_id, 1, self.says(claude(), f"{AWAY} $HOME/pid"))
            self.finish(self.pid())
            for bad in ("", "  ", "a\nb", "x" * 501):
                with self.nothing(), self.assertRaisesRegex(ValueError, "in one line"):
                    h.confirm(run_id, bad)
            self.assertEqual(h.confirm(run_id, "I looked"), ["1"])
            with self.nothing():
                self.assertEqual(h.confirm(run_id, "I looked again"), [])
            self.assertEqual(self.sql("SELECT run_id, project_id, session, reason, recorded_at FROM confirmations"), [(run_id, self.ids["web"], "1", "I looked", stamp(START))])
            attempts.settle(h, run_id, self.env)
            with self.supervised_with(BLIND), self.assertRaises(leases.Alive):  # the next one has to be looked at again
                self.do(h, run_id, 2, self.says(claude(), f"{AWAY} $HOME/pid"))
            self.finish(self.pid())
            self.assertEqual(h.confirm(run_id, "I looked"), ["2"])
            attempts.settle(h, run_id, self.env)
            h.release(run_id, "abandoned")
            self.new_approval()
        with self.working() as (h, run_id, _):
            with self.supervised_with(BLIND), self.assertRaises(leases.Alive):  # nor does it say anything of the first one of another run
                self.do(h, run_id, 1, self.says(claude(), f"{AWAY} $HOME/pid"))
            self.finish(self.pid())
        for change in ("UPDATE confirmations SET reason = 'x'", "DELETE FROM confirmations", "INSERT OR REPLACE INTO confirmations SELECT * FROM confirmations", "INSERT OR REPLACE INTO confirmations SELECT NULL, run_id, project_id, session, 'x', actor, recorded_at FROM confirmations"):
            with self.subTest(change), self.nothing(), self.assertRaisesRegex(registry.sqlite3.IntegrityError, "append-only"):
                self.sql(change)

    def test_what_could_not_be_written_down(self):
        """Whoever comes after the supervisor would not know of it: the session is ended, and it is tried again until everybody is gone."""
        with self.working() as (h, run_id, _):
            files = [self.artifacts(run_id) / f"{n}.processes" for n in (1, 2)]
            a = self.do(h, run_id, 1, f"trap 'rmdir {files[0]}.new' TERM; mkdir {files[0]}.new; sleep 60 & echo $! > $HOME/pid; wait; wait")[1]
            self.assertEqual((a["end"]["outcome"], a["end"]["reason"]), ("interrupted", "what it started could not be written down"))
            self.assertFalse(self.alive(self.pid()))
            self.assertEqual((json.loads(files[0].read_text())["pids"], json.loads(files[0].read_text())["over"]), ({}, True))
            (self.worker_home / "pid").unlink()
            with self.assertRaisesRegex(leases.Alive, "a person has to look"):  # and if it stays so, nobody can read that they are gone
                self.do(h, run_id, 2, self.says(claude(), f"mkdir {files[1]}.new; sleep 60 & echo $! > $HOME/pid"))
            self.assertFalse(self.alive(self.pid()))
            h.confirm(run_id, "I looked")
            self.assertEqual((attempts.settle(h, run_id, self.env)["end"]["outcome"], attempts.of(h.store.db, run_id)[1]["end"]["stopped"]), ("interrupted", 1))

    def run_until_killed(self, prompt, *kill):
        """A run in a process that is killed while its provider works. Returns its run_id; `kill`: "core", "supervisor", in this order."""
        run_id = ids.new_run_id()

        def work():
            with self.at("web") as h:
                h.claim(run_id, 12)
                worktrees.create(h, run_id, self.env)
                self.do(h, run_id, 1, prompt)
        r, w = os.pipe()
        core = os.fork()
        if core == 0:
            try:
                os.close(r)
                work()
            finally:
                os._exit(1)
        os.close(w)
        os.close(r)
        self.addCleanup(self.end, core)
        self.pid()
        watcher, session, self.who[watcher] = next((p, row[1], row[2]) for p, row in supervisor.table().items() if row[0] == core)
        self.assertEqual(session, watcher)  # Control-C in the terminal of Greenlight does not reach it
        for who in kill:
            os.kill({"core": core, "supervisor": watcher}[who], signal.SIGKILL)
            if who == "core":
                os.waitpid(core, 0)
        self.watcher = watcher
        return run_id

    new_approval = Attempt.new_approval
    WORK = "echo mine > code/a.txt; echo $$ > $HOME/pid; exec sleep 60"

    def test_greenlight_is_gone(self):
        """AC6: what supervises the session ends it, and until then nobody else gets in."""
        run_id = self.run_until_killed(f"trap '' TERM; {self.WORK}", "core")
        seen = set()
        until = time.monotonic() + 20
        while self.alive(self.watcher):
            seen |= {tuple(self.reconcile().items())}
            self.assertLess(time.monotonic(), until)
        self.assertIn((("web", "held"),), seen)
        self.assertFalse(self.alive(self.pid()))
        self.assertEqual(self.reconcile(), {"web": "interrupted"})
        with self.at("web") as h:
            h.go_on(run_id)
            with self.nothing_moves(self.place(run_id)):
                a = attempts.settle(h, run_id, self.env)
            self.assertEqual((a["end"]["outcome"], a["end"]["reason"], a["end"]["exit"], a["end"]["work"]["changed"], a["end"]["usage"]["quality"]), ("interrupted", "it was stopped", -9, 1, "unknown"))
            with self.nothing():
                self.assertEqual(attempts.settle(h, run_id, self.env), a)
            self.assertEqual(self.do(h, run_id, 2)[1]["end"]["outcome"], "done")  # in the same worktree, with what the first one left
            self.assertEqual((self.place(run_id) / "code/a.txt").read_text(), "mine\n")
            h.release(run_id, "abandoned")

    def test_an_attempt_is_settled_wherever_temporary_files_go(self):
        """What git writes for a look has names of the worker in it. It is next to the worktree, also when this process is killed, and nowhere else."""
        run_id = self.run_until_killed(self.WORK, "core")
        while self.reconcile() == {"web": "held"}:
            time.sleep(0.05)
        with self.at("web") as h, unittest.mock.patch.dict(os.environ, {"TMPDIR": str(self.tmp / "dev/web")}):
            a = attempts.settle(h, run_id, self.env)
            self.assertEqual((a["end"]["outcome"], a["end"]["reason"], a["end"]["work"]["changed"]), ("interrupted", "it was stopped", 1))

    def test_a_run_is_not_closed_with_an_open_attempt(self):
        """What is known of it would be lost for whoever counts what was used."""
        run_id = self.run_until_killed(self.WORK, "core")
        while self.reconcile() == {"web": "held"}:
            time.sleep(0.05)
        with self.at("web") as h:
            for status in ("abandoned", "finished"):
                with self.refused("settle it first"):
                    h.release(run_id, status)
            (self.artifacts(run_id) / "1.end").unlink()  # and it can always be: what cannot be read is not known
            (self.artifacts(run_id) / "1.end").symlink_to(self.tmp / "nothing")
            a = attempts.settle(h, run_id, self.env)
            self.assertEqual((a["end"]["reason"], a["end"]["printed"]), ("nobody saw it end", None))
            h.release(run_id, "abandoned")

    @contextlib.contextmanager
    def signalled(self, number):
        """The supervisor gets this signal while its provider works."""
        real = subprocess.Popen

        def start(argv, **kw):
            s = real(argv, **kw)
            if argv == supervisor.command():
                self.started = s
            return s

        def send(h, run_id):
            self.pid()
            self.started.send_signal(number)
        with unittest.mock.patch.object(executables.subprocess, "Popen", start), unittest.mock.patch.object(attempts, "BEAT", 0.1), unittest.mock.patch.object(leases.Holder, "beat", send):
            yield

    def test_its_supervisor_is_asked_to_end(self):
        """As when the computer is turned off: it ends the session first."""
        for number in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            with self.subTest(number), self.working() as (h, run_id, _):
                with self.signalled(number):
                    a = self.do(h, run_id, 1, self.WORK)[1]
                self.assertEqual((a["end"]["outcome"], a["end"]["reason"], self.alive(self.pid())), ("interrupted", "it was stopped", False))
                (self.worker_home / "pid").unlink()
                h.release(run_id, "abandoned")

    def test_its_supervisor_is_gone(self):
        """The provider is still there, and keeps everybody out: this process too. When it has ended, nobody knows who else is there."""
        with self.working() as (h, run_id, _):
            with self.signalled(signal.SIGKILL):
                with self.assertRaisesRegex(leases.Held, "still alive"):
                    self.do(h, run_id, 1, self.WORK)
            alive = str(self.pid())
            for what in (lambda: self.do(h, run_id, 1, self.WORK), lambda: self.do(h, run_id, 2), lambda: attempts.settle(h, run_id, self.env), lambda: h.release(run_id, "abandoned"), lambda: h.release(run_id, "finished")):
                with self.refused(alive, leases.Held):
                    what()
            self.clock += leases.SECONDS
            with self.refused(alive, leases.Held):
                h.reconcile()
        self.assertIn(f"still alive (process {alive})", self.reconcile()["web"])
        with self.at("web") as h:
            for what in (lambda: h.go_on(run_id), lambda: self.do(h, run_id, 1, self.WORK), lambda: h.claim(ids.new_run_id(), 13)):
                with self.nothing(), self.assertRaises(registry.RegistryError):
                    what()
        with self.at("api") as h, self.refused("only one can be", leases.Held):
            h.claim(ids.new_run_id(), 12)
        self.finish(self.pid())
        with self.nothing():
            self.assertIn("a person has to look", self.reconcile()["web"])
        with self.at("web") as h:
            self.assertEqual(h.confirm(run_id, "I looked"), ["1"])
            a = attempts.settle(h, run_id, self.env)
            self.assertEqual((a["end"]["outcome"], a["end"]["reason"], a["end"]["exit"], a["end"]["duration_ms"]), ("interrupted", "nobody saw it end", None, None))
        self.assertEqual(self.reconcile(), {"web": "interrupted"})

    def test_only_what_the_provider_started_is_left(self):
        """Both were killed, the provider has ended, and a process that has no lock lives on in a session of its own."""
        run_id = self.run_until_killed(f"{self.daemon('child')}; {self.WORK}", "supervisor", "core")
        child = self.pid("child")
        self.finish(self.pid())
        with self.nothing():
            self.assertEqual(self.reconcile(), {"web": f"{run_id} started something that is still alive (process {child}): nothing goes on until it has ended"})
        with self.at("web") as h, self.refused(str(child), leases.Held):
            h.reconcile()
        with self.at("web") as h, self.refused(str(child), leases.Held):
            h.confirm(run_id, "I did not look")
        with self.at("api") as h, self.refused("only one can be", leases.Held):
            h.claim(ids.new_run_id(), 12)
        self.finish(child)
        with self.nothing():
            self.assertIn("a person has to look", self.reconcile()["web"])

    def test_the_computer_was_started_again_meanwhile(self):
        """That is a proof: nothing of before is left."""
        run_id = self.run_until_killed(self.WORK, "supervisor", "core")
        self.finish(self.pid())
        known = self.artifacts(run_id) / "1.processes"
        known.write_text(json.dumps({**json.loads(known.read_text()), "boot": "another"}))
        self.assertEqual(self.reconcile(), {"web": "interrupted"})

    def test_what_is_known_of_its_processes_cannot_be_read(self):
        """Then nobody can say that none is left."""
        run_id = self.run_until_killed(self.WORK, "supervisor", "core")
        self.finish(self.pid())
        known = self.artifacts(run_id) / "1.processes"
        text = known.read_text()
        good = json.loads(text)
        others = ({"boot": 5}, {"boot": None}, {"over": 1}, {"over": "true"}, {"mark": None}, {"more": 1}, {"pids": {"10": 5}}, {"pids": []}, {"sessions": {"10": ["x"]}}, {"sessions": {"10": 7}}, {"sessions": []})  # one of them could be taken for a proof
        for bad in ("", "{}", "[]", text.replace('"pids": {"', '"pids": {"x'), text + "x", *(json.dumps({**good, **other}) for other in others), json.dumps(without(good, "mark"))):
            with self.subTest(bad), self.nothing():
                known.write_text(bad)
                self.assertIn(f"what {run_id} started cannot be told", self.reconcile()["web"])
        known.unlink()
        for make in (lambda: os.mkfifo(known), lambda: known.symlink_to(self.tmp / "nothing"), known.mkdir):  # and nobody waits for it
            make()
            with self.nothing():
                self.assertIn(f"what {run_id} started cannot be told", self.reconcile()["web"])
            known.rmdir() if known.is_dir() else known.unlink()
        self.assertIn("a person has to look", self.reconcile()["web"])  # nor when nothing is there at all: something was written before the session began
        known.write_text(text.replace('"over": false', '"over": true'))
        self.assertEqual(self.reconcile(), {"web": "interrupted"})

    def test_whoever_ends_greenlight_politely(self):
        """Control-C: the session is ended and recorded before the process goes."""
        real = subprocess.Popen.wait
        calls = []

        def wait(s, timeout=None):
            calls.extend([timeout] * (s.args == supervisor.command()))
            if len(calls) == 1:
                self.pid()
                raise KeyboardInterrupt
            return real(s, timeout)
        with self.working() as (h, run_id, _):
            with unittest.mock.patch.object(subprocess.Popen, "wait", wait), self.assertRaises(KeyboardInterrupt):
                self.do(h, run_id, 1, self.WORK)
            self.assertFalse(self.alive(self.pid()))
            self.assertEqual([a["end"]["outcome"] for a in attempts.of(h.store.db, run_id)], ["interrupted"])


class Supervisor(unittest.TestCase):
    """Who belongs to a provider, on tables that the test writes."""

    def follow(self, pids, now, parent=None, sessions=None, ever=()):
        self.ever = set(ever)
        found = supervisor.follow({"pids": pids, "sessions": sessions or {}, "mark": "nobody"}, now, parent, self.ever)
        self.assertEqual(found.pop("mark"), "nobody")
        return found

    def test_who_belongs_to_it_on_linux(self):
        """The child of one that does, and whoever the supervisor has adopted. A session is only a number there."""
        now = {p: (*row, None, None) for p, row in {1: (0, 1, "1"), 10: (9, 10, "110"), 11: (10, 10, "111"), 12: (11, 12, "112"), 13: (1, 12, "113"), 14: (9, 14, "114"), 20: (1, 20, "120"), 21: (20, 21, "121")}.items()}
        still = {p: (row[2], row[0]) for p, row in now.items()}  # who has each number after the table was read, and whose child that one is
        with unittest.mock.patch.object(supervisor, "_who", lambda pid: still.get(pid, (None, None))):
            self.assertEqual(self.follow({10: "110"}, now, 9), {"pids": {10: "110", 11: "111", 12: "112", 14: "114"}, "sessions": {}})
            self.assertEqual(self.follow({10: "109"}, now)["pids"], {})  # the number was used again
            self.assertEqual(self.follow({99: "199"}, now)["pids"], {})
            still[12] = "112", 1  # it was the child of somebody else, who had the number of 11 before: that one is gone, and it has another parent now
            self.assertEqual(self.follow({10: "110"}, now)["pids"], {10: "110", 11: "111"})
            still[12] = "122", 11  # nor does it say anything of the one in the table when somebody else has its number
            self.assertEqual(self.follow({10: "110"}, now)["pids"], {10: "110", 11: "111"})
            still[12] = "112", 11
            asked = []
            with unittest.mock.patch.object(supervisor, "_who", lambda pid: asked.append(pid) or (("122", 10) if pid == 11 and 12 not in asked else still[pid])):  # 11 only gets its number when 12 was already looked at
                self.assertNotIn(12, self.follow({10: "110", 11: "111"}, now)["pids"])
            still[11] = "122", 10  # nor is 11 the one in the table any more
            self.assertEqual(self.follow({10: "110"}, now)["pids"], {10: "110"})

    def test_who_belongs_to_it_on_macos(self):
        """Whoever was started by one that does, whatever became of that one, and whoever is in a session that one of them began."""
        now = {1: (0, 1, "1", 1, 0), 10: (1, 10, "100", 100, 7), 11: (10, 10, "101", 101, 100), 12: (1, 12, "102", 102, 101), 13: (1, 12, "103", 103, 90), 20: (1, 20, "104", 104, 7), 21: (10, 21, "105", 105, 99)}
        with unittest.mock.patch.object(supervisor, "_who", side_effect=AssertionError):
            self.assertEqual(self.follow({10: "100"}, now), {"pids": {10: "100", 11: "101", 12: "102", 13: "103"}, "sessions": {10: "100", 12: "102"}})  # 21 has the number of its parent only
            self.assertEqual(self.follow({10: "99"}, now)["pids"], {21: "105"})  # its number is of somebody else now, and what it started is still there
            self.assertEqual(self.follow({10: "98"}, now)["pids"], {})
            now = {11: (1, 11, "101", 101, 100), 12: (1, 12, "102", 102, 101), 13: (1, 13, "103", 103, 99), 14: (1, 14, "104", 104, 98)}  # 100 has ended
            self.assertEqual(self.follow({10: "100"}, now, ever=[98]), {"pids": {11: "101", 12: "102", 14: "104"}, "sessions": {11: "101", 12: "102", 14: "104"}})
            self.assertEqual(self.ever, {98, 100, 101, 102, 104})  # and whoever belonged once is not forgotten: one of its children can be hard to see for a while

    def test_a_session_whose_number_can_be_of_somebody_else(self):
        """The one who began it has ended. Its number is only given again after all the others, and each process knows how many began before it."""
        round_ = supervisor.ROUND
        self.assertLess(round_, 99_999 - 10_000)  # of macOS, and as many as can be in use
        now = {11: (1, 10, str(99 + round_), 99 + round_, 7), 12: (1, 10, str(100 + round_), 100 + round_, 7)}
        self.assertEqual(self.follow({}, now, sessions={10: "100"})["pids"], {11: str(99 + round_)})
        self.assertEqual(self.follow({}, now)["pids"], {})  # nobody of the run began it

    def test_a_mark_of_somebody_who_has_its_number_later(self):
        """Its environment is read after the table was. It says something of the one in the table only if that one is still there."""
        now = {10: (1, 10, "100", 100, 7)} if not supervisor.LINUX else {10: (1, 10, "100", None, None)}
        for who, belongs in (("100", True), ("101", False), (None, False)):
            with unittest.mock.patch.object(supervisor, "marked", lambda *_: True), unittest.mock.patch.object(supervisor, "_who", lambda _: (who, 1)):
                self.assertEqual(bool(self.follow({}, now)["pids"]), belongs)

    def test_who_could_still_be_of_it(self):
        """Nobody is ended for that, and nobody says that nothing is left."""
        known = {"pids": {10: "100"}, "sessions": {10: "100"}}
        for what, row, doubt in (("in its session, and born too long after", (1, 10, "9", 9, 7), True), ("in another one", (1, 11, "9", 9, 7), False), ("nothing is said of it", (None,) * 5, True), ("Linux adopts them", (1, 10, "9", None, None), False)):
            with self.subTest(what):
                self.assertEqual(supervisor.doubtful(known, {12: row}, set()), doubt)
                self.assertFalse(supervisor.doubtful(known, {12: row}, {12}) and row[0] is None)
        self.assertFalse(supervisor.doubtful(known, {10: (1, 10, "100", 100, 7)}, set()))

    def test_the_provider_is_known_from_the_beginning(self):
        """It can have ended at the first look."""
        tmp = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory(prefix="greenlight-core-"))).resolve()
        where = os.open(tmp, os.O_RDONLY)
        self.addCleanup(os.close, where)
        first = "seen, real = [], supervisor.follow; supervisor.follow = lambda known, *a: seen.append(known) or real(known, *a); supervisor.write, real_write = lambda path, value: path.endswith('.end') and real_write(path + '.first', [len(seen[0][what]) for what in ('pids', 'sessions')]) or real_write(path, value), supervisor.write"
        self.assertEqual(self.start(tmp / "a", where, change=first).wait(20), 0)
        self.assertEqual(json.loads((tmp / "a.end.first").read_text()), [1, 0] if supervisor.LINUX else [1, 1])

    @unittest.skipIf(supervisor.LINUX, "there all of it is in one file")
    def test_somebody_new_of_whom_nothing_is_said(self):
        """It could be of the session, so nobody says that nothing is left. One that was there before the session is not."""
        tmp = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory(prefix="greenlight-core-"))).resolve()
        where = os.open(tmp, os.O_RDONLY)
        self.addCleanup(os.close, where)
        for name, since, sure in (("a", 0, True), ("b", 1, False)):
            change = f"real, looks = supervisor.table, []; supervisor.table = lambda: looks.append(1) or {{**real(), **({{4000001: (None,) * 5}} if len(looks) > {since} else {{}})}}"
            self.assertEqual(self.start(tmp / name, where, change=change, grace=0.3, patience=20 if sure else 0.2).wait(20), 0)
            self.assertEqual(json.loads((tmp / f"{name}.processes").read_text())["over"], sure)

    def test_the_system_itself_never_belongs_to_it(self):
        now = {0: (0, 0, "0", 1, 1), 1: (0, 1, "1", 1, 1), 10: (1, 10, "100", 100, 1), 20: (1, 0, "101", 101, 2), 21: (1, 1, "102", 102, 2)}
        for known in ({"pids": {1: "1", 0: "0", 10: "100"}}, {"pids": {10: "100"}, "ever": [1], "sessions": {0: "0", 1: "1"}}):
            self.assertEqual(self.follow(now=now, **known)["pids"], {10: "100"})
        with unittest.mock.patch.object(supervisor, "marked", lambda p, _: p < 11), unittest.mock.patch.object(supervisor, "_who", lambda p: (now[p][2], 1)):
            self.assertEqual(self.follow({}, now)["pids"], {10: "100"})

    def test_one_process_and_no_other_is_ended(self):
        """By its number and by who it is. The kernel is asked for that one: when it is gone meanwhile, whoever has its number now gets nothing."""
        def child():
            p = subprocess.Popen(["/bin/sleep", "60"], start_new_session=True)
            self.addCleanup(p.wait)
            self.addCleanup(p.kill)
            return p, supervisor.table()[p.pid][2]
        p, started = child()
        for number in (0, -1, 1, -p.pid, -os.getpgrp()):
            with unittest.mock.patch.object(supervisor, "_hold", lambda _: (started, 7)), unittest.mock.patch.object(supervisor.os, "close"), unittest.mock.patch.object(supervisor, "_signal", side_effect=AssertionError):
                self.assertFalse(supervisor.end(number, started, signal.SIGKILL), number)
        self.assertFalse(supervisor.end(p.pid, "another time", signal.SIGKILL))
        self.assertIsNone(p.poll())
        real = supervisor._hold

        def ends(pid):
            """It ends right after it was looked at, and its number is free."""
            said = real(pid)
            p.kill()
            p.wait()
            return said
        with unittest.mock.patch.object(supervisor, "_hold", ends):
            self.assertFalse(supervisor.end(p.pid, started, signal.SIGKILL))
        first, who = child()
        time.sleep(0.02)  # Linux tells them apart by the hundredth of a second, and does not give a number again before all the others
        second, _ = child()  # the first one ended in the same second, and this one has its number
        with unittest.mock.patch.object(supervisor, "_hold", lambda _: real(second.pid)):
            self.assertFalse(supervisor.end(second.pid, who, signal.SIGKILL))
        self.assertIsNone(second.poll())
        p, started = child()
        with unittest.mock.patch.object(supervisor.os, "kill", side_effect=AssertionError):  # that one only knows a number
            self.assertTrue(supervisor.end(p.pid, started, signal.SIGTERM))
        self.assertEqual(p.wait(10), -signal.SIGTERM)
        self.assertFalse(supervisor.end(p.pid, started, signal.SIGTERM))

    @unittest.skipUnless(supervisor.LINUX, "macOS always has 99,999 numbers")
    def test_a_system_with_few_numbers(self):
        """There a number could be given again within the hundredth of a second that tells two processes apart. So it could where most of them are in use."""
        p = subprocess.Popen(["/bin/sleep", "60"])
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        who = supervisor.table()[p.pid][2]
        for name, said in (("pid_max", b"4096\n"), ("loadavg", b"0.1 0.1 0.1 2/4194000 77\n")):
            with self.subTest(name), unittest.mock.patch.object(pathlib.Path, "read_bytes", lambda p, real=pathlib.Path.read_bytes: said if p.name == name else b"4194304\n" if p.name == "pid_max" else real(p)):
                with self.assertRaisesRegex(OSError, "one process only"):
                    supervisor._can_end()
                self.assertFalse(supervisor.end(p.pid, who, signal.SIGKILL))
        supervisor._can_end()
        self.assertIsNone(p.poll())

    def test_children_that_end_without_end(self):
        """The supervisor takes note of a part of them, and looks at its limits in between."""
        tmp = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory(prefix="greenlight-core-"))).resolve()
        where = os.open(tmp, os.O_RDONLY)
        self.addCleanup(os.close, where)
        ends = "import os, time; real, until = os.waitpid, time.monotonic() + 4; supervisor.os.waitpid = lambda *a: (4000001, 0) if time.monotonic() < until else real(*a)"
        self.assertEqual(self.start(tmp / "a", where, change=ends, argv=["/bin/sleep", "60"], timeout_s=0.5).wait(20), 0)
        end = json.loads((tmp / "a.end").read_text())
        self.assertEqual((end["why"], end["duration_ms"] < 3500), ("timed-out", True))

    def test_a_system_that_cannot_end_only_one(self):
        """Then nothing is started."""
        tmp = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory(prefix="greenlight-core-"))).resolve()
        where = os.open(tmp, os.O_RDONLY)
        self.addCleanup(os.close, where)
        for what, said in (("there is no such call", "int('not here')"), ("it does not work", "False"), *((("it does not tell one from a later one", "True"),) if not supervisor.LINUX else ())):
            with self.subTest(what):
                s = self.start(tmp / "a", where, change=f"supervisor._signal = lambda *_: {said}", argv=["/usr/bin/touch", str(tmp / "ran")])
                self.assertNotEqual(s.wait(20), 0)
                self.assertEqual(sorted(p.name for p in tmp.iterdir()), [])

    def start(self, files, where, change="0", **other):
        """A supervisor with a job of the test."""
        code = supervisor.command()
        code[5] = code[5].replace("supervisor.main()", f"{change}; supervisor.main()")
        s = subprocess.Popen(code, stdin=subprocess.PIPE, stderr=subprocess.DEVNULL, env={}, pass_fds=(where,), start_new_session=True)
        self.addCleanup(s.wait)
        self.addCleanup(s.stdin.close)
        job = {"files": str(files), "mark": f"a test of {os.getpid()}", "argv": ["/usr/bin/true"], "env": {}, "where": where, "prompt": "", "reads": None, "timeout_s": 60, "grace": 1, "patience": 20, "bytes": 1000, "file": 1 << 20, "spare": 0, "disk": 1 << 30, "lock": None}
        s.stdin.write(json.dumps({**job, **other}).encode() + b"\n")
        s.stdin.flush()
        return s

    def test_the_table_cannot_be_read(self):
        """For a moment that is nothing. When it stays so, nobody sees what the session starts: it is ended, and nobody says that nothing is left."""
        tmp = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory(prefix="greenlight-core-"))).resolve()
        where = os.open(tmp, os.O_RDONLY)
        self.addCleanup(os.close, where)
        blind = "real, looks = supervisor.table, []; supervisor.table = lambda: looks.append(1) or (real() if {} else int('no table'))"
        self.assertEqual(self.start(tmp / "a", where, change=blind.format("len(looks) != 3"), argv=["/bin/sleep", "1.2"]).wait(20), 0)
        self.assertEqual((json.loads((tmp / "a.end").read_text())["why"], json.loads((tmp / "a.processes").read_text())["over"]), ("exited", True))
        self.assertEqual(self.start(tmp / "b", where, change=blind.format("len(looks) < 3"), argv=["/bin/sleep", "30"], grace=0.5, patience=20 if supervisor.LINUX else 0.5).wait(20), 0)
        end = json.loads((tmp / "b.end").read_text())
        self.assertEqual((end["why"], end["exit"], json.loads((tmp / "b.processes").read_text())["over"]), ("not-seen", -signal.SIGTERM, supervisor.LINUX))  # on Linux, that it has no child left is a proof

    def test_the_table_of_this_computer(self):
        child = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE, start_new_session=True)
        try:
            now = supervisor.table()
            self.assertEqual(now[child.pid][:2], (os.getpid(), child.pid))
            self.assertEqual(now[child.pid][4], now[os.getpid()][3])
            self.assertEqual(now[child.pid][3] is None, supervisor.LINUX)
            self.assertEqual(supervisor._hold(child.pid)[0], now[child.pid][2])
            self.assertEqual(now[os.getpid()][1], os.getsid(0))
            time.sleep(1.1)
            self.assertEqual(supervisor.table()[child.pid], now[child.pid])  # when it started does not depend on when it is asked
            os.kill(child.pid, signal.SIGKILL)
            until = time.monotonic() + 10
            while child.pid in supervisor.table():  # it has ended, although nobody has waited for it
                self.assertLess(time.monotonic(), until)
        finally:
            child.communicate()

    @unittest.skipIf(supervisor.LINUX, "there all of it is in one file")
    def test_a_process_of_which_nothing_is_said(self):
        """macOS says nothing for a moment while a process changes its program. It is there all the same, and it is asked again."""
        me, real = os.getpid(), supervisor._unique
        whole = supervisor.table()[me]
        for what, said in (("for a moment", [(None, None, None)] * 3), ("another one has its number", [(real(me)[0] + 1, 1, 1)])):
            asked = list(said)
            with self.subTest(what), unittest.mock.patch.object(supervisor, "_unique", lambda pid: asked.pop() if pid == me and asked else real(pid)):
                self.assertEqual(supervisor.table()[me], whole)
                self.assertEqual(asked, [])
        with unittest.mock.patch.object(supervisor, "_unique", lambda pid: (None, None, None) if pid == me else real(pid)):
            self.assertEqual(supervisor.table()[me], (None, None, None, None, None))
        with unittest.mock.patch.object(supervisor.os, "getsid", lambda pid, real=os.getsid: real(pid if pid != me else 2 ** 22 + 1)):
            self.assertEqual(supervisor.table()[me], (None, None, None, None, None))
        with unittest.mock.patch.object(supervisor, "_unique", lambda pid: (None, None, None) if pid == me else real(pid)), unittest.mock.patch.object(supervisor, "_sysctl", lambda _: None):  # that it failed is not that it is gone
            self.assertEqual(supervisor.table()[me], (None, None, None, None, None))
        self.assertIsNone(supervisor._sysctl(b"no.such.name"))
        self.assertEqual(supervisor._sysctl((1, 14, 1, 2 ** 22 + 1)), b"")

    def test_one_of_which_nothing_is_said_stays(self):
        """It is not taken for gone, and not for one that could be ended."""
        now = self.follow({10: "100"}, {10: (None,) * 5}, sessions={10: "100"}, ever=[90])
        self.assertEqual((now, self.ever), ({"pids": {10: "100"}, "sessions": {10: "100"}}, {90, 100}))

    def test_a_mark(self):
        """It goes from a process to what it starts, whatever became of everybody between them."""
        its = f"run_{os.getpid()}.1"

        def start(**env):
            p = subprocess.Popen([PYTHON, "-I", "-S", "-c", "import sys; print(1, flush=True); sys.stdin.read()", f"GREENLIGHT_SESSION={its}"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env)
            self.addCleanup(p.communicate)
            p.stdout.readline()
            return p.pid
        ours, others, none, empty = start(A="1", GREENLIGHT_SESSION=its, Z="1"), start(GREENLIGHT_SESSION=f"{its}0"), start(A=f"GREENLIGHT_SESSION={its}"), start()
        self.assertEqual([supervisor.marked(p, supervisor.digest(its)) for p in (ours, others, none, empty, 1, 2 ** 22 + 1)], [True, False, False, False, False, False])  # an argument is no mark
        now = supervisor.table()
        self.assertEqual(supervisor.follow({"pids": {}, "sessions": {}, "mark": supervisor.digest(its)}, now)["pids"], {ours: now[ours][2]})

    def test_the_computer_was_started_again(self):
        """Then nobody of before is left, whoever has those numbers now."""
        self.assertEqual(supervisor.boot(), supervisor.boot())
        mine = f"x{os.getpid()}"
        me = {"boot": supervisor.boot(), "mark": supervisor.digest(mine), "pids": {os.getpid(): supervisor.table()[os.getpid()][2]}, "sessions": {}, "over": False}
        self.assertIn(os.getpid(), supervisor.left(me))
        self.assertFalse(supervisor.proved(me))
        for proof in ({"boot": "another"}, {"over": True}):
            self.assertEqual((supervisor.left({**me, **proof}), supervisor.proved({**me, **proof})), ({}, True))
        for bad in ({"over": 1}, {"over": "true"}, {"over": None}):
            self.assertFalse(supervisor.proved({**me, **bad}))
        child = subprocess.Popen([PYTHON, "-I", "-S", "-c", "import sys; print(1, flush=True); sys.stdin.read()"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, env={"GREENLIGHT_SESSION": mine})
        self.addCleanup(child.communicate)
        child.stdout.readline()
        self.assertEqual(set(supervisor.left({**me, "pids": {}})), {child.pid})  # the last look can have missed it: only the end says that nobody is left
        with unittest.mock.patch.object(supervisor, "_sysctl", lambda name: b"\0"), unittest.mock.patch.object(pathlib.Path, "read_bytes", lambda p: b"\n"), self.assertRaises(OSError):
            supervisor.boot()

    def test_it_does_not_look_all_the_time(self):
        """Every look at the table can start a program, whose end wakes it too."""
        tmp = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        where = os.open(tmp, os.O_RDONLY)
        self.addCleanup(os.close, where)
        counts = supervisor.command()
        counts[5] = counts[5].replace("supervisor.main()", f"looks, table = [], supervisor.table; supervisor.table = lambda: looks.append(1) or table(); supervisor.main(); open('{tmp}/looks', 'w').write(str(len(looks)))")
        s = subprocess.Popen(counts, stdin=subprocess.PIPE, env={}, pass_fds=(where,), start_new_session=True)
        self.addCleanup(s.stdin.close)
        s.stdin.write(json.dumps({"files": str(tmp / "a"), "mark": f"x of {os.getpid()}", "argv": ["/bin/sleep", "2"], "env": {}, "where": where, "prompt": "", "timeout_s": 60, "grace": 9, "patience": 9, "bytes": 1000, "reads": None, "file": 1 << 20, "spare": 0, "disk": 1 << 30, "lock": None}).encode() + b"\n")
        s.stdin.flush()
        self.assertEqual(s.wait(20), 0)
        self.assertLess(int((tmp / "looks").read_text()), 2 / supervisor.LOOK + 8)

    @unittest.skipUnless(supervisor.LINUX, "only there it adopts them")
    def test_whoever_no_look_at_the_table_shows(self):
        """There is a child to wait for, so somebody is left."""
        tmp = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        where = os.open(tmp, os.O_RDONLY)
        self.addCleanup(os.close, where)
        blind = supervisor.command()
        blind[5] = blind[5].replace("supervisor.main()", "supervisor.follow = lambda known, *_: {**known, 'pids': {}, 'sessions': {}}; supervisor.main()")
        for change in ("", "supervisor.table, first = (lambda real, n=[]: lambda: n.append(1) or (real() if len(n) == 1 else int('no table')))(supervisor.table), 0; "):  # and without any table there is still that proof
            with self.subTest(change[:20]):
                self.waits_for_its_child(blind, change, tmp, where)

    def waits_for_its_child(self, blind, change, tmp, where):
        blind = [*blind]
        blind[5] = blind[5].replace("supervisor.follow =", change + "supervisor.follow =")
        (tmp / "ran").unlink(missing_ok=True)
        files = tmp / f"a{len(change)}"
        s = subprocess.Popen(blind, stdin=subprocess.PIPE, env={}, pass_fds=(where,), start_new_session=True)
        self.addCleanup(s.stdin.close)
        s.stdin.write(json.dumps({"files": str(files), "mark": f"x of {os.getpid()}", "argv": [PYTHON, "-I", "-S", "-c", f"import os, time\nif os.fork() == 0:\n    os.closerange(0, 256)\n    time.sleep(0.8)\n    os.close(os.open('{tmp}/ran', os.O_CREAT))"], "env": {}, "where": where, "prompt": "", "timeout_s": 60, "grace": 9, "patience": 9, "bytes": 1000, "reads": None, "file": 1 << 20, "spare": 0, "disk": 1 << 30, "lock": None}).encode() + b"\n")
        s.stdin.flush()
        self.assertEqual(s.wait(20), 0)
        self.assertTrue((tmp / "ran").exists())

    def test_nothing_starts_unless_it_is_known(self):
        """The provider waits until its number is written down. Without that, it never begins."""
        tmp = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        where = os.open(tmp, os.O_RDONLY)
        self.addCleanup(os.close, where)
        job = {"mark": f"a test of {os.getpid()}", "argv": ["/usr/bin/touch", str(tmp / "ran")], "env": {}, "where": where, "prompt": "", "timeout_s": 60, "grace": 1, "patience": 20, "bytes": 1000, "reads": None, "file": 1 << 20, "spare": 0, "disk": 1 << 30, "lock": None}

        def start(**other):
            s = subprocess.Popen(supervisor.command(), stdin=subprocess.PIPE, stderr=subprocess.DEVNULL, env={}, pass_fds=(where,), start_new_session=True)
            s.stdin.write(json.dumps({**job, **other}).encode() + b"\n")
            s.stdin.flush()
            self.addCleanup(s.stdin.close)
            return s.wait(20)
        (tmp / "a.processes.new").mkdir()
        says = f"real = supervisor._start; supervisor._start = lambda *a: (lambda pid: open('{tmp}/pid', 'w').write(str(pid)) and pid)(real(*a))"
        self.assertNotEqual(self.start(tmp / "a", where, change=says, argv=job["argv"]).wait(20), 0)
        until = time.monotonic() + 10
        while int((tmp / "pid").read_text()) in supervisor.table():  # nor does it wait at the gate for ever
            self.assertLess(time.monotonic(), until)
            time.sleep(0.05)
        (tmp / "other").write_text("of somebody else")
        os.link(tmp / "other", tmp / "e.processes.new")
        self.assertEqual(start(files=str(tmp / "e")), 0)
        self.assertEqual((tmp / "other").read_text(), "of somebody else")
        os.mkfifo(tmp / "f.processes.new")  # nobody waits for whoever reads it
        self.assertEqual(start(files=str(tmp / "f")), 0)
        (tmp / "ran").unlink()
        self.assertEqual(start(files=str(tmp / "c")), 0)
        self.assertTrue((tmp / "ran").exists())
        self.assertEqual(json.loads((tmp / "c.end").read_text())["why"], "exited")
        self.assertEqual(start(files=str(tmp / "d"), argv=[str(tmp / "nothing")]), 0)
        self.assertEqual(json.loads((tmp / "d.end").read_text())["exit"], 127)


class Record(Sessions):
    def test_attempts_are_only_added(self):
        with self.working() as (h, run_id, _):
            self.do(h, run_id)
        for t in ("attempts", "attempt_ends"):
            for change in (f"UPDATE {t} SET number = 2", f"DELETE FROM {t}", f"INSERT OR REPLACE INTO {t} SELECT * FROM {t}"):
                with self.subTest(change), self.nothing(), self.assertRaisesRegex(registry.sqlite3.IntegrityError, "append-only"):
                    self.sql(change)
        with self.nothing(), self.assertRaisesRegex(registry.sqlite3.IntegrityError, "append-only"):
            self.sql("INSERT OR REPLACE INTO attempt_ends SELECT NULL, run_id, number, 'failed', result_json, recorded_at FROM attempt_ends")
        with self.nothing(), self.assertRaisesRegex(registry.sqlite3.IntegrityError, "append-only"):
            self.sql("INSERT OR REPLACE INTO attempts SELECT NULL, run_id, number, project_id, provider, 'x', ledger_commit, timeout_s, tokens, cents, started_at FROM attempts")

    def test_a_history_that_does_not_add_up(self):
        for alias, what, numbers, ends in (("web", "it begins with the second", (2,), ()), ("api", "one is missing", (1, 3), (1, 3)), ("tool", "two at the same time", (1, 2), (2,))):
            with self.subTest(what):
                run_id = self.claimed(alias)
                for n in numbers:
                    self.sql("INSERT INTO attempts VALUES (NULL, ?, ?, ?, 'claude', 'x', 'x', 60, NULL, NULL, 'x')", run_id, n, self.ids[alias])
                for n in ends:
                    self.sql("INSERT INTO attempt_ends VALUES (NULL, ?, ?, 'failed', '{}', 'x')", run_id, n)
                with self.store() as s, self.assertRaisesRegex(registry.InconsistentRecord, "do not follow"):
                    attempts.of(s.db, run_id)
                with self.at(alias) as h:
                    h.confirm(run_id, "there was no session")
                    h.reconcile()

    def test_an_interruption_at_every_write(self):
        """AC6: killed before and after each write of Greenlight. Each attempt is there once, with one end, and the run goes on."""
        def steps(n):
            count = [0]

            def tx(store, real=registry.Store.tx):
                @contextlib.contextmanager
                def both():
                    count[0] += 1
                    if count[0] == n:
                        os.kill(os.getpid(), signal.SIGKILL)
                    with real(store):
                        yield
                    count[0] += 1
                    if count[0] == n:
                        os.kill(os.getpid(), signal.SIGKILL)
                return both()
            with self.at("web") as h:
                h.go_on(self.run_id)
            pid = os.fork()
            if pid == 0:
                code = 99
                try:
                    with self.at("web") as h:
                        h.reconcile()
                        h.go_on(self.run_id)
                        with unittest.mock.patch.object(registry.Store, "tx", tx):
                            self.do(h, self.run_id, 1, prompt)
                    code = count[0]
                finally:
                    os._exit(code)
            return os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])
        prompt = self.says(claude(), "echo x >> $HOME/times")
        n = 1
        while True:
            with self.subTest(n):
                times = self.worker_home / "times"
                times.unlink(missing_ok=True)
                with self.working() as (h, self.run_id, _):
                    pass
                self.reconcile()
                said = steps(n)
                until = time.monotonic() + 20
                while (state := self.reconcile()["web"]) == "held":
                    self.assertLess(time.monotonic(), until)
                    time.sleep(0.05)
                self.assertEqual(state, "interrupted")
                with self.at("web") as h:
                    h.go_on(self.run_id)
                    self.do(h, self.run_id, 1, prompt)
                    made = attempts.of(h.store.db, self.run_id)
                    self.assertEqual((len(made), made[0]["end"]["outcome"] in ("done", "interrupted")), (1, True))
                    self.assertLessEqual(len(times.read_text().splitlines()) if times.exists() else 0, 1)  # never twice
                    h.release(self.run_id, "abandoned")
                self.wrong = {"web": {"ticket": policy.digest(["another", n])}}
            if said >= 0:
                self.assertEqual(said, 10)  # with the interruption that came before, written down first
                self.assertGreater(n, said)
                break
            n += 1


class Real(Whole):
    """The real questions of test_leases.Whole, with a worktree and a session between the claim and the release."""
    for _name in [n for n in dir(Whole) if n.startswith("test_")]:
        locals()[_name] = None  # they run there
    del _name

    def test_from_the_claim_to_the_release(self):
        worker = self.w.tmp / "worker"
        worker.mkdir()
        program = self.w.bin / "provider"
        program.write_text(PROVIDER)
        program.chmod(0o755)
        env = self.w.env(SHIM_GITHUB=str(self.file))
        run_id = ids.new_run_id()
        given = {"claude": providers.Worker(str(program), {"HOME": str(worker), "PATH": f"{os.path.dirname(GIT)}:/usr/bin:/bin"})}
        with unittest.mock.patch.dict(os.environ, {"TMPDIR": str(self.w.tmp)}), self.at() as h:
            _, run = h.claim(run_id, 12)
            _, where = worktrees.create(h, run_id, env)
            self.assertEqual((where, self.head(where)), (self.home / "worktrees" / self.a / f"12-{run_id}", run["base_commit"]))
            with self.assertRaisesRegex(registry.RegistryError, "this host has no worker for claude"):
                attempts.attempt(h, run_id, 1, "exit 0", env)
            with unittest.mock.patch.object(providers, "workers", lambda: given):
                _, a = attempts.attempt(h, run_id, 1, Sessions.says(claude(), "echo work > new.txt"), env)
            self.assertEqual((a["end"]["outcome"], a["end"]["work"]["added"], a["ledger_commit"]), ("done", 1, self.head(self.approvals)))
            h.release(run_id, "finished")
            self.assertEqual(worktrees.remove(h, run_id, env)[0], "kept")
            self.assertEqual((where / "new.txt").read_text(), "work\n")


del Host, Whole  # what they test runs in their own module
if __name__ == "__main__":
    unittest.main()
