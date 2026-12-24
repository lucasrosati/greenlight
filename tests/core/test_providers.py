"""B3: the sessions of a provider (spec v1 §5, §10, §11; #45; docs/providers.md).

No provider is started here. What is started in its place is a small program of the test that carries out its prompt, so each test says what its provider does and
answers. The processes, the locks and the repositories are real.
"""
import contextlib
import json
import os
import pathlib
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
import unittest.mock

from greenlight_core import attempts, cli, eligibility, executables, ids, leases, policy, providers, registry, statefiles, supervisor, worktrees
from support import PYTHON
from test_integrity import VALIDATOR
from test_leases import START, Host, Whole, stamp
from test_worktrees import GIT, Repositories

TOKENS = {"inputTokens": 100, "outputTokens": 20, "cacheReadInputTokens": 1000, "cacheCreationInputTokens": 10, "webSearchRequests": 0, "costUSD": 0.25, "contextWindow": 200000}
CLAUDE = {"type": "result", "subtype": "success", "is_error": False, "duration_ms": 10, "duration_api_ms": 9, "num_turns": 3, "result": "a text that decides nothing", "stop_reason": "end_turn", "session_id": "0b7c9d2e-0000-4000-8000-000000000001",
          "total_cost_usd": 0.254, "usage": {"input_tokens": 1, "output_tokens": 1}, "modelUsage": {"model-a": TOKENS, "model-b[1m]": {**TOKENS, "outputTokens": 1}}, "permission_denials": []}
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
        self.assertEqual(said, ("done", "", 3, CLAUDE["session_id"], {"provider": "claude", "model": "model-a,model-b[1m]", "quality": "observed", "input_tokens": 2220, "output_tokens": 21, "source": "claude: modelUsage",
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
        self.assertEqual(said, ("done", "", 1, CODEX[0]["thread_id"], {**UNKNOWN, "provider": "codex", "model": None, "quality": "observed", "input_tokens": 500, "output_tokens": 60, "source": "codex: turn.completed"}))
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
        said = self.read("claude", claude(session_id="x y", num_turns=-1, modelUsage={"a\nb": TOKENS}))
        self.assertEqual((said.session, said.turns, said.usage["model"], said.usage["quality"]), (None, None, None, "observed"))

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


PROVIDER = """\
#!/bin/bash
printf '%s\\n' "$@" > "$HOME/argv"
env > "$HOME/env"
pwd -P > "$HOME/cwd"
eval "$(cat)"
"""


class Sessions(Repositories):
    """A project whose run has its worktree, and a provider that does what its prompt says."""
    implementer, grace = "claude", 1

    def setUp(self):
        super().setUp()
        self.worker_home = self.tmp / "worker"
        (self.tmp / "bin").mkdir()
        self.worker_home.mkdir()
        program = self.tmp / "bin" / "provider"
        program.write_text(PROVIDER)
        program.chmod(0o755)
        self.worker = providers.Worker(str(program), {"HOME": str(self.worker_home), "PATH": f"{os.path.dirname(GIT)}:/usr/bin:/bin", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "PY": PYTHON,
                                                     **{f"GIT_{who}_{what}": v for who in ("AUTHOR", "COMMITTER") for what, v in (("NAME", "a worker"), ("EMAIL", "worker@example.invalid"))}})
        self.workers = {self.implementer: self.worker}
        for where, name, value in ((providers, "workers", lambda: self.workers), (supervisor, "GRACE", self.grace), (attempts, "LOOK", 0.1)):
            p = unittest.mock.patch.object(where, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.nobody_left)

    def nobody_left(self):
        """Of a test that failed. Only what is proved to be of one of its sessions, by when it started: a number alone can be of somebody else by now."""
        for known in self.db.parent.glob("artifacts/*/*/*.processes"):
            with contextlib.suppress(OSError, LookupError, ValueError, AttributeError, TypeError):
                for pid in supervisor.left(json.loads(known.read_text())):
                    with contextlib.suppress(ProcessLookupError):
                        os.kill(pid, signal.SIGKILL)

    def shipped(self):
        doc = policy.read(VALIDATOR, cli.POLICY, "generic", 1)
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
                return int((self.worker_home / name).read_text())
            time.sleep(0.02)
        self.fail(f"no {name}")

    @staticmethod
    def alive(pid):
        return pid in supervisor.table()

    def gone(self, pid, wait=10):
        until = time.monotonic() + wait
        while self.alive(pid):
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
            out = {x: (self.artifacts(run_id) / f"1.{x}").read_bytes() for x in ("out", "err")}
            self.assertEqual({k: v for k, v in end.items() if k != "duration_ms"}, {
                "outcome": "done", "recorded_at": stamp(START), "reason": "", "exit": 0, "stopped": 0, "turns": 3, "session": CLAUDE["session_id"], "usage": providers.ADAPTERS["claude"].read(claude()).usage, "over": [],
                "work": {"head": head, "branch": head, "commits": 1, "changed": 0, "added": 1}, "printed": {x: "sha256:" + attempts.hashlib.sha256(d).hexdigest() for x, d in out.items()}})
            self.assertEqual((out["out"].decode(), out["err"]), (claude() + "\n", b"complaint\n"))
            self.assertTrue(0 <= end["duration_ms"] < 60_000)
            self.assertEqual((self.worker_home / "argv").read_text().split("\n")[:-1], providers.ADAPTERS["claude"].argv({"cents": None}))
            self.assertEqual((self.worker_home / "cwd").read_text().strip(), str(where))
            self.assertFalse((self.worker_home / "pipe").exists())  # Python ignores that signal, and the provider does not
            env = dict(line.partition("=")[::2] for line in (self.worker_home / "env").read_text().splitlines())
            self.assertEqual({k: v for k, v in env.items() if k not in ("_", "SHLVL", "PWD", "OLDPWD", "__CF_USER_TEXT_ENCODING")}, {**self.worker.env, "GREENLIGHT_SESSION": f"{run_id}.1"})  # nothing of Greenlight's own, but the mark
            for f in self.artifacts(run_id).iterdir():
                self.assertEqual(f.stat().st_mode & 0o777, 0o600, f)
            self.assertEqual(sorted(f.name for f in self.artifacts(run_id).iterdir()), ["1.end", "1.err", "1.out", "1.processes"])
            with self.nothing():
                self.assertEqual(self.do(h, run_id, 1, prompt), ("unchanged", {**a, "end": end}))
                with self.assertRaisesRegex(registry.Conflict, "had another prompt"):
                    self.do(h, run_id, 1, "exit 0")
                for wrong in (0, 3, -1):
                    with self.assertRaisesRegex(ValueError, "is number 2"):
                        self.do(h, run_id, wrong)
            h.release(run_id, "finished")
            self.assertEqual(self.do(h, run_id, 1, prompt)[0], "unchanged")

    def test_how_it_can_end(self):
        """AC5: it is only done if its exit, its answer and the worktree all say so."""
        self.limit(max_attempts=3)
        branch = "git checkout -q --orphan other; git commit -q -m x"
        for what, prompt, outcome, reason, exit_ in (
                ("it says that it failed", self.says(claude(subtype="error_during_execution", is_error=True), after="exit 1"), "failed", "it says error_during_execution", 1),
                ("it says that it is done, and fails", self.says(claude(), after="exit 3"), "failed", "it ended with 3", 3), ("it dies", self.says(claude(), after="kill -9 $$"), "failed", "it ended with -9", -9),
                ("it says nothing", "exit 0", "failed", "not an answer", 0), ("it says something else", "echo done", "failed", "not an answer", 0), ("not a text", "printf '\\377'", "failed", "not an answer", 0),
                ("its budget is over", self.says(claude(subtype="error_max_budget_usd", is_error=True), after="exit 1"), "over-budget", "error_max_budget_usd", 1),
                ("the worktree cannot be used", self.says(claude(), branch), "failed", "does not come from the commit of the claim", 0)):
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
            self.assertIn("is not the directory that Greenlight made", a["end"]["reason"])

    def test_a_change_while_the_host_is_asked_for_room(self):
        """That can take a minute, so the worktree is looked at after it."""
        with self.working() as (h, run_id, where):
            with unittest.mock.patch.object(attempts, "_room", lambda _: self.git("config", "core.hooksPath", self.evil, cwd=where)), self.refused("git configuration", worktrees.WorktreeError):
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
            a = self.do(h, run_id, 1, self.says(codex(), "echo x > code/a.txt"))[1]
            self.assertEqual((a["provider"], a["end"]["outcome"], a["end"]["usage"]["input_tokens"], a["end"]["usage"]["cost_usd"], a["end"]["work"]["changed"]), ("codex", "done", 500, None, 1))
            self.assertEqual((self.worker_home / "argv").read_text().split("\n")[:-1], providers.ADAPTERS["codex"].argv({}))
            self.assertEqual(self.do(h, run_id, 2, self.says(claude()))[1]["end"]["outcome"], "failed")  # an answer of another provider is none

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
            a = self.do(h, run_id, 1, "trap '' TERM; sleep 60 & echo $! > $HOME/pid; while true; do sleep 1; done")[1]
            self.assertEqual((a["end"]["outcome"], a["end"]["exit"]), ("timed-out", -9))
            self.assertFalse(self.alive(self.pid()))

    def test_it_ends_well_when_it_is_asked(self):
        with self.working() as (h, run_id, _), unittest.mock.patch.object(attempts, "_allowed", lambda *a: {"timeout_s": 3, "tokens": None, "cents": None}):
            a = self.do(h, run_id, 1, f"trap 'echo kept > code/a.txt; exit 0' TERM\n{self.says(claude(), after='')}while true; do sleep 0.1; done")[1]
            self.assertEqual((a["end"]["outcome"], a["end"]["exit"], a["end"]["work"]["changed"]), ("timed-out", 0, 1))

    def test_what_it_prints(self):
        with self.working() as (h, run_id, _), unittest.mock.patch.object(attempts, "BYTES", 100_000), unittest.mock.patch.object(supervisor, "GRACE", 60):
            began = time.monotonic()
            for n, prompt in ((1, "trap '' TERM; yes | head -c 3000000; exec sleep 30"), (2, self.says(claude(result="x" * 100_000)))):
                a = self.do(h, run_id, n, prompt)[1]
                self.assertEqual((a["end"]["outcome"], a["end"]["reason"], a["end"]["usage"]["quality"]), ("failed", "it printed too much", "unknown"))  # it is not even read
                self.assertEqual(a["end"]["exit"], -9 if n == 1 else 0)  # and it is not asked first
            self.assertLess(time.monotonic() - began, 20)
            a = self.do(h, run_id, 3, self.says(claude(), "head -c 100000 /dev/zero >&2"))[1]  # and whoever ends before anybody looks
            self.assertEqual((a["end"]["outcome"], a["end"]["reason"], a["end"]["exit"]), ("failed", "it printed too much", 0))
            self.new_approval()
            h.release(run_id, "abandoned")
        with self.working() as (h, run_id, _), unittest.mock.patch.object(attempts, "BYTES", 100_000):
            prompt = self.says(claude(), "bash -c 'trap \"head -c 200000 /dev/zero; exit\" TERM; echo $$ > $HOME/pid; while true; do sleep 0.1; done' >&2 &\nwhile [ ! -s $HOME/pid ]; do sleep 0.05; done")
            a = self.do(h, run_id, 1, prompt)[1]  # and what stays behind, when it is asked to end
            self.assertEqual((a["end"]["outcome"], a["end"]["reason"], a["end"]["stopped"] > 0), ("failed", "it printed too much", True))

    def test_what_it_prints_when_it_is_asked_to_end(self):
        """It has until its grace is over, unless it fills the disk with it."""
        prompt = "trap 'yes | head -c 3000000; sleep 30' TERM; while true; do sleep 0.1; done"
        with self.working() as (h, run_id, _), unittest.mock.patch.object(attempts, "BYTES", 100_000), unittest.mock.patch.object(supervisor, "GRACE", 60), \
                unittest.mock.patch.object(attempts, "_allowed", lambda *a: {"timeout_s": 2, "tokens": None, "cents": None}):
            began = time.monotonic()
            a = self.do(h, run_id, 1, prompt)[1]
            self.assertEqual((a["end"]["outcome"], a["end"]["exit"]), ("timed-out", -9))
            self.assertLess(time.monotonic() - began, 20)

    def test_load_check(self):
        """It runs before a session. Any answer but 0 defers it, and nothing is written."""
        def check(text):
            p = self.tmp / "bin" / "load"
            p.write_text(f"#!/bin/bash\n{text}\n")
            p.chmod(0o755)
            self.env["LOAD_CHECK"] = f"{p} --for 'a session'"
        with self.working() as (h, run_id, _):
            check(f"echo \"$#$2\" > {self.tmp}/asked; exit 1")
            self.asked.clear()
            with self.refused("this is not the moment (exit 1)", attempts.Deferred):
                self.do(h, run_id)
            self.assertEqual(((self.tmp / "asked").read_text(), self.asked, self.run_(run_id)["state"]), ("2a session\n", [], "active"))
            for bad, why in (("load", "is not an absolute path"), ("'", "is not a command"), (str(self.tmp / "nothing"), "is not an executable file")):
                self.env["LOAD_CHECK"] = bad
                with self.refused_program(why):
                    self.do(h, run_id)
            check("exit 0")
            with unittest.mock.patch.object(executables, "run_given", side_effect=subprocess.TimeoutExpired("x", 60)), self.refused("gave no answer", attempts.Deferred):
                attempts._room(self.env)
            self.assertFalse((self.worker_home / "argv").exists())
            self.assertEqual(self.do(h, run_id)[1]["end"]["outcome"], "done")
            self.env["LOAD_CHECK"] = "  "
            self.assertEqual(self.do(h, run_id, 2)[1]["end"]["outcome"], "done")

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
        """In its group, in another one, and in a session of its own whose parents are gone."""
        with self.working() as (h, run_id, _):
            a = self.do(h, run_id, 1, self.says(claude(), "sleep 60 & echo $! > $HOME/pid1", "set -m; sleep 60 & echo $! > $HOME/pid2", self.daemon("pid3")))[1]
            self.assertEqual((a["end"]["outcome"], a["end"]["stopped"]), ("done", 3))
            for n in (1, 2, 3):
                self.assertFalse(self.alive(self.pid(f"pid{n}")))
            known = json.loads((self.artifacts(run_id) / "1.processes").read_text())
            self.assertEqual({k: v for k, v in known.items() if k != "sessions"}, {"boot": supervisor.boot(), "pids": {}, "mark": f"{run_id}.1", "over": True})

    def test_what_could_not_be_written_down(self):
        """Whoever comes after the supervisor would not know of it: the session is ended, and it is tried again until everybody is gone."""
        with self.working() as (h, run_id, _):
            files = [self.artifacts(run_id) / f"{n}.processes" for n in range(1, 4)]
            a = self.do(h, run_id, 1, f"trap 'rmdir {files[0]}.new' TERM; mkdir {files[0]}.new; sleep 60 & echo $! > $HOME/pid; wait; wait")[1]
            self.assertEqual((a["end"]["outcome"], a["end"]["reason"]), ("interrupted", "what it started could not be written down"))
            self.assertFalse(self.alive(self.pid()))
            self.assertEqual((json.loads(files[0].read_text())["pids"], json.loads(files[0].read_text())["over"]), ({}, True))
            for n, more in ((2, f"mkdir {files[1]}.new"), (3, f"rm {self.artifacts(run_id)}/3.out")):  # also when it ends at the same moment, and without the file it is measured by
                (self.worker_home / "pid").unlink()
                a = self.do(h, run_id, n, self.says(claude(), f"{more}; sleep 60 & echo $! > $HOME/pid"))[1]
                self.assertEqual((a["end"]["outcome"], a["end"]["exit"], a["end"]["stopped"], self.alive(self.pid())), ("interrupted" if n == 2 else "failed", 0, 1, False))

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
        watcher, session = next((p, session) for p, (parent, session, _) in supervisor.table().items() if parent == core)
        self.assertEqual(session, watcher)  # Control-C in the terminal of Greenlight does not reach it
        for who in kill:
            os.kill({"core": core, "supervisor": watcher}[who], signal.SIGKILL)
            if who == "core":
                os.waitpid(core, 0)
        self.watcher = watcher
        return run_id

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

    def test_an_attempt_can_be_settled_without_a_place_for_temporary_files(self):
        run_id = self.run_until_killed(self.WORK, "core")
        while self.reconcile() == {"web": "held"}:
            time.sleep(0.05)
        with self.at("web") as h, unittest.mock.patch.dict(os.environ, {"TMPDIR": str(self.tmp / "dev/web")}):
            a = attempts.settle(h, run_id, self.env)
            self.assertEqual((a["end"]["outcome"], a["end"]["work"]), ("interrupted", None))
            self.assertIn("TMPDIR", a["end"]["reason"])

    def test_a_run_is_not_closed_with_an_open_attempt(self):
        """What is known of it would be lost for whoever counts what was used."""
        run_id = self.run_until_killed(self.WORK, "core")
        while self.reconcile() == {"web": "held"}:
            time.sleep(0.05)
        with self.at("web") as h:
            for status in ("abandoned", "finished"):
                with self.refused("settle it first"):
                    h.release(run_id, status)
            end, out = (self.artifacts(run_id) / f"1.{x}" for x in ("end", "out"))  # and it can always be: what cannot be read is not known
            end.write_text('{"why": "exited"}')
            out.unlink()
            out.symlink_to(self.tmp / "nothing")
            with unittest.mock.patch.object(attempts.hashlib, "file_digest", side_effect=OSError("I/O error")):  # of the one that is left
                a = attempts.settle(h, run_id, self.env)
            self.assertEqual((a["end"]["reason"], a["end"]["printed"]), ("nobody saw it end", {}))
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
        """The provider is still there, and keeps everybody out: this process too."""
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
        self.assertEqual(self.reconcile(), {"web": "held"})  # the provider has the lock
        with self.assertRaises(leases.Held), self.at("web"):
            pass
        with self.at("api") as h, self.refused("only one can be", leases.Held):
            h.claim(ids.new_run_id(), 12)
        os.kill(self.pid(), signal.SIGTERM)
        self.gone(self.pid())
        self.assertEqual(self.reconcile(), {"web": "interrupted"})
        with self.at("web") as h:
            a = attempts.settle(h, run_id, self.env)
            self.assertEqual((a["end"]["outcome"], a["end"]["reason"], a["end"]["exit"], a["end"]["duration_ms"]), ("interrupted", "nobody saw it end", None, None))

    def test_only_what_the_provider_started_is_left(self):
        """Both were killed, the provider has ended, and a process that has no lock lives on in a session of its own."""
        run_id = self.run_until_killed(f"{self.daemon('child')}; {self.WORK}", "supervisor", "core")
        child = self.pid("child")
        os.kill(self.pid(), signal.SIGKILL)
        self.gone(self.pid())
        with self.nothing():
            self.assertEqual(self.reconcile(), {"web": f"{run_id} started something that is still alive (process {child}): nothing goes on until it has ended"})
        with self.at("web") as h, self.refused(str(child), leases.Held):
            h.reconcile()
        with self.at("api") as h, self.refused("only one can be", leases.Held):
            h.claim(ids.new_run_id(), 12)
        os.kill(child, signal.SIGKILL)
        self.gone(child)
        self.assertEqual(self.reconcile(), {"web": "interrupted"})

    def test_what_is_known_of_its_processes_cannot_be_read(self):
        """Then nobody can say that none is left."""
        run_id = self.run_until_killed(self.WORK, "supervisor", "core")
        os.kill(self.pid(), signal.SIGKILL)
        self.gone(self.pid())
        known = self.artifacts(run_id) / "1.processes"
        text = known.read_text()
        for bad in ("", "{}", "[]", text.replace('"pids": {"', '"pids": {"x'), text + "x"):
            with self.subTest(bad), self.nothing():
                known.write_text(bad)
                self.assertIn(f"what {run_id} started cannot be told", self.reconcile()["web"])
        known.unlink()
        for make in (lambda: os.mkfifo(known), lambda: known.symlink_to(self.tmp / "nothing"), known.mkdir):  # and nobody waits for it
            make()
            with self.nothing():
                self.assertIn(f"what {run_id} started cannot be told", self.reconcile()["web"])
            known.rmdir() if known.is_dir() else known.unlink()
        known.write_text(text)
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

    def follow(self, known, now, parent=None, **sessions):
        found = supervisor.follow({"pids": known, "sessions": {int(s[1:]): when for s, when in sessions.items()}, "mark": "nobody"}, now, parent)
        self.assertEqual(found.pop("mark"), "nobody")
        return found

    def test_who_belongs_to_it(self):
        now = {1: (0, 1, "a"), 10: (1, 10, "b"), 11: (10, 10, "c"), 12: (11, 12, "d"), 13: (1, 12, "e"), 20: (1, 20, "f"), 21: (20, 21, "g")}
        self.assertEqual(self.follow({10: "b"}, now), {"pids": {10: "b", 11: "c", 12: "d", 13: "e"}, "sessions": {10: "b", 12: "d"}})  # 13: its parent is gone, and its session tells whose it was
        self.assertEqual(self.follow({10: "another time"}, now), {"pids": {}, "sessions": {}})  # the number was used again
        self.assertEqual(self.follow({99: "z"}, now), {"pids": {}, "sessions": {}})
        self.assertEqual(self.follow({99: "z"}, now, s12="d"), {"pids": {12: "d", 13: "e"}, "sessions": {12: "d"}})
        self.assertEqual(self.follow({99: "z"}, now, s12="another time"), {"pids": {}, "sessions": {}})  # that number began another session
        self.assertEqual(self.follow({99: "z"}, now, s77="z"), {"pids": {}, "sessions": {77: "z"}})  # nobody is seen in it now, and somebody can be at the next look
        orphan = {13: (1, 12, "e")}  # whoever began the session has ended
        self.assertEqual(self.follow({}, orphan, s12="d"), {"pids": {13: "e"}, "sessions": {12: "d"}})
        self.assertEqual(self.follow({13: "e"}, {**orphan, 14: (1, 12, "h")}), {"pids": {13: "e"}, "sessions": {}})  # nobody knows who began it: 14 can be of somebody else
        self.assertEqual(self.follow({21: "g"}, {**now, 21: (1, 20, "g")}), {"pids": {21: "g"}, "sessions": {}})  # in a session of somebody else
        self.assertEqual(self.follow({}, now, parent=20), {"pids": {21: "g"}, "sessions": {21: "g"}})

    def test_a_look_before_the_provider_has_begun_its_session(self):
        """It is still in the one of whoever looks, who is not one of them. And its own is not forgotten: it can have ended at the next look."""
        found = self.follow({10: "b"}, {10: (5, 5, "b"), 5: (1, 5, "a")}, s10="b")
        self.assertEqual(found, {"pids": {10: "b"}, "sessions": {10: "b"}})
        self.assertEqual(self.follow(found["pids"], {11: (1, 10, "c"), 5: (1, 5, "a")}, s10="b"), {"pids": {11: "c"}, "sessions": {10: "b"}})

    def test_the_table_of_this_computer(self):
        child = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE, start_new_session=True)
        try:
            now = supervisor.table()
            self.assertEqual(now[child.pid][:2], (os.getpid(), child.pid))
            self.assertEqual(now[os.getpid()][1], os.getsid(0))
            time.sleep(1.1)
            self.assertEqual(supervisor.table()[child.pid], now[child.pid])  # when it started does not depend on when it is asked
            os.kill(child.pid, signal.SIGKILL)
            until = time.monotonic() + 10
            while child.pid in supervisor.table():  # it has ended, although nobody has waited for it
                self.assertLess(time.monotonic(), until)
        finally:
            child.communicate()

    @unittest.skipIf(supervisor.LINUX, "there the session is in the same file as the rest")
    def test_a_process_whose_session_is_not_said(self):
        """macOS does not say it for a moment while a process changes its program. It is there all the same."""
        with unittest.mock.patch.object(supervisor.os, "getsid", side_effect=ProcessLookupError):
            now = supervisor.table()
        self.assertEqual(now[os.getpid()][:2], (os.getppid(), 0))

    def test_a_mark(self):
        """It goes from a process to what it starts, whatever became of everybody between them."""
        def start(**env):
            p = subprocess.Popen([PYTHON, "-I", "-S", "-c", "import sys; print(1, flush=True); sys.stdin.read()", "GREENLIGHT_SESSION=run_x.1"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env)
            self.addCleanup(p.communicate)
            p.stdout.readline()
            return p.pid
        ours, others, none, empty = start(A="1", GREENLIGHT_SESSION="run_x.1", Z="1"), start(GREENLIGHT_SESSION="run_x.10"), start(A="GREENLIGHT_SESSION=run_x.1"), start()
        self.assertEqual([supervisor.marked(p, "run_x.1") for p in (ours, others, none, empty, 1, 2 ** 22 + 1)], [True, False, False, False, False, False])  # an argument is no mark
        now = supervisor.table()
        self.assertEqual(supervisor.follow({"pids": {}, "sessions": {}, "mark": "run_x.1"}, now)["pids"], {ours: now[ours][2]})

    def test_the_computer_was_started_again(self):
        """Then nobody of before is left, whoever has those numbers now."""
        self.assertEqual(supervisor.boot(), supervisor.boot())
        me = {"boot": supervisor.boot(), "mark": "x", "pids": {str(os.getpid()): supervisor.table()[os.getpid()][2]}, "sessions": {}, "over": False}
        self.assertIn(os.getpid(), supervisor.left(me))
        self.assertEqual(supervisor.left({**me, "boot": "another"}), set())
        self.assertEqual(supervisor.left({**me, "over": True}), set())
        child = subprocess.Popen([PYTHON, "-I", "-S", "-c", "import sys; print(1, flush=True); sys.stdin.read()"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, env={"GREENLIGHT_SESSION": "x"})
        self.addCleanup(child.communicate)
        child.stdout.readline()
        self.assertEqual(supervisor.left({**me, "pids": {}}), {child.pid})  # the last look can have missed it: only the end says that nobody is left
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
        s.stdin.write(json.dumps({"files": str(tmp / "a"), "mark": "x", "argv": ["/bin/sleep", "2"], "env": {}, "where": where, "prompt": "", "timeout_s": 60, "grace": 9, "bytes": 1000}).encode() + b"\n")
        s.stdin.flush()
        self.assertEqual(s.wait(20), 0)
        self.assertLess(int((tmp / "looks").read_text()), 12)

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
        s.stdin.write(json.dumps({"files": str(files), "mark": "x", "argv": ["/bin/sh", "-c", f"(sleep 1.5; touch {tmp}/ran) & exit 0"], "env": {}, "where": where, "prompt": "", "timeout_s": 60, "grace": 9, "bytes": 1000}).encode() + b"\n")
        s.stdin.flush()
        self.assertEqual(s.wait(20), 0)
        self.assertTrue((tmp / "ran").exists())

    def test_nothing_starts_unless_it_is_known(self):
        """The provider waits until its number is written down. Without that, it never begins."""
        tmp = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        where = os.open(tmp, os.O_RDONLY)
        self.addCleanup(os.close, where)
        job = {"mark": "a test", "argv": ["/usr/bin/touch", str(tmp / "ran")], "env": {}, "where": where, "prompt": "", "timeout_s": 60, "grace": 1, "bytes": 1000}

        def start(**other):
            s = subprocess.Popen(supervisor.command(), stdin=subprocess.PIPE, stderr=subprocess.DEVNULL, env={}, pass_fds=(where,), start_new_session=True)
            s.stdin.write(json.dumps({**job, **other}).encode() + b"\n")
            s.stdin.flush()
            self.addCleanup(s.stdin.close)
            return s.wait(20)
        (tmp / "a.processes.new").mkdir()
        self.assertNotEqual(start(files=str(tmp / "a")), 0)
        (tmp / "other").write_text("of somebody else")
        os.link(tmp / "other", tmp / "e.processes.new")
        self.assertEqual(start(files=str(tmp / "e")), 0)
        self.assertEqual((tmp / "other").read_text(), "of somebody else")
        os.mkfifo(tmp / "f.processes.new")  # nobody waits for whoever reads it
        self.assertEqual(start(files=str(tmp / "f")), 0)
        (tmp / "ran").unlink()
        (tmp / "b.out").write_text("of another session")
        self.assertNotEqual(start(files=str(tmp / "b")), 0)
        time.sleep(0.3)
        self.assertFalse((tmp / "ran").exists())
        self.assertEqual((tmp / "b.out").read_text(), "of another session")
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
                self.reconcile()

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
                self.assertEqual(said, 8)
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
