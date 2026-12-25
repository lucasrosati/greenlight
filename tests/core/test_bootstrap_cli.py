"""bin/greenlight bootstrap discover and init --plan, end to end (P3, AC1-AC3, AC5-AC10)."""
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import unittest
import unittest.mock

from greenlight_core import bootstrap, policy
from support import ROOT, World
from test_config_cli import Base as ConfigBase
from test_discover import GREENFIELD, REACT, npm
from test_policy import a_check

HASH = re.compile(r"sha256:[0-9a-f]{64}")


class Base(ConfigBase):
    """ConfigBase registers project "alpha" at dev/a."""

    def setUp(self):
        super().setUp()
        self.repo = self.w.root / "a"
        self.write(GREENFIELD["cli"])

    def write(self, files, repo=None):
        for path, text in files.items():
            p = (repo or self.repo) / path
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)

    def init(self, *more, ref="alpha", rc=0, **kw):
        p = self.w.run("init", "--project", ref, "--plan", "--json", *more, **kw)
        self.assertEqual(p.returncode, rc, p.stdout + p.stderr)
        return json.loads(p.stdout)

    def hash(self, *more, **kw):
        out = self.init(*more, **kw)
        self.assertEqual(out["status"], "proposed")
        self.assertRegex(out["plan_hash"], HASH)
        self.assertEqual(policy.digest(out["plan"]), out["plan_hash"])
        return out["plan_hash"]

    def ambiguous(self):
        self.write({"web/package.json": npm(dependencies=REACT)})

    def everything(self):
        """Path, mode, mtime and content of the whole world: repositories, state, HOME."""
        out = {}
        for d, _, files in os.walk(self.w.tmp):
            for p in [d, *(os.path.join(d, f) for f in files)]:
                st = os.lstat(p)
                if p != str(self.w.tmp):  # TMPDIR itself holds the private copy of the database meanwhile
                    out[p] = (st.st_mode, st.st_mtime_ns, pathlib.Path(p).read_bytes() if p != d else None)
        return out


class Discover(Base):
    def discover(self, *more, rc=0, **kw):
        p = self.w.run("bootstrap", "discover", "--project", "alpha", *more, **kw)
        self.assertEqual(p.returncode, rc, p.stdout + p.stderr)
        return p.stdout

    def test_reports_stack_commands_gaps_and_a_versioned_recommendation(self):
        out = json.loads(self.discover("--json"))
        self.assertEqual((out["project_id"], out["alias"], out["lifecycle"], out["writes"]), (self.a, "alpha", "REGISTERED", "none"))
        self.assertEqual(out["recommended_profile"], {"name": "cli", "version": 1})
        self.assertEqual(out["discovery"]["recommendation"]["profile"], "cli")
        self.assertEqual(out["discovery_hash"], policy.digest(out["discovery"]))
        self.assertEqual(out["discovery"]["tools"], ["go"])
        text = self.discover()
        for part in ("cli@1", "go test ./...", "  go.mod: github.com/spf13/cobra\n", "no lint command", "no CI workflow"):
            self.assertIn(part, text)

    def test_an_ambiguous_stack_is_an_answer_not_an_error(self):
        self.ambiguous()
        out = json.loads(self.discover("--json"))
        self.assertIsNone(out["recommended_profile"])
        self.assertEqual(out["discovery"]["recommendation"]["candidates"], ["cli", "web-react"])
        text = self.discover()
        self.assertIn("ambiguous", text)
        self.assertNotIn("recommended", text)

    def test_missing_tools_depend_on_the_host_and_stay_out_of_the_hash(self):
        path = self.w.env()["PATH"]
        self.write({"Makefile": "test:\n", "package.json": npm(scripts={"test": "x"}), "yarn.lock": ""})
        empty = self.w.tmp / "yarn-bin"
        empty.mkdir()
        before = json.loads(self.discover("--json", PATH=path))
        (empty / "yarn").write_text("#!/bin/sh\nexit 99\n")
        (empty / "yarn").chmod(0o755)
        after = json.loads(self.discover("--json", PATH=f"{empty}{os.pathsep}{path}"))
        self.assertNotIn("yarn", after["missing_tools"])
        self.assertEqual(before["discovery_hash"], after["discovery_hash"])

    def test_remote_and_base_branch_are_prerequisites(self):
        self.assertNotIn("base branch", self.discover())
        self.assertNotIn("no remote", self.discover())
        bare = self.w.repo("empty", remote=None, commit=False)
        self.w.run("register", "--repo", str(bare), "--name", "empty", check=True)
        out = json.loads(self.w.run("bootstrap", "discover", "--project", "empty", "--json", check=True).stdout)
        gaps = " ".join(out["discovery"]["gaps"])
        self.assertIn("no remote", gaps)
        self.assertIn("no commit on the base branch main", gaps)
        self.assertEqual(out["discovery"]["recommendation"]["status"], "unknown")
        text = self.w.run("bootstrap", "discover", "--project", "empty", check=True).stdout
        self.assertIn("  nothing found\n", text)
        self.assertIn("  none\n", text)
        self.write({"package.json": npm()}, bare)
        self.assertIn("  package.json: no known signal\n", self.w.run("bootstrap", "discover", "--project", "empty", check=True).stdout)
        (bare / "package.json").unlink()
        self.w.git("checkout", "-q", "-b", "main/not-the-base", cwd=bare)
        self.write({"x": ""}, bare)
        self.w.git("add", "x", cwd=bare)
        self.w.git("commit", "-q", "-m", "x", cwd=bare)
        out = json.loads(self.w.run("bootstrap", "discover", "--project", "empty", "--json", check=True).stdout)
        self.assertIn("no commit on the base branch main", " ".join(out["discovery"]["gaps"]))


class Plan(Base):
    def test_a_plan_identifies_project_inputs_profile_and_hashes(self):
        out = self.init()
        self.assertEqual((out["status"], out["profile_source"], out["writes"], out["approved"]), ("proposed", "recommendation", "none", False))
        p, rec = out["plan"], self.record()
        for k in ("project_id", "alias", "checkout_root", "base_branch", "repo"):
            self.assertEqual(p["project"][k], rec[k])
        self.assertEqual(p["profile"], {"name": "cli", "version": 1})
        self.assertEqual([f["path"] for f in p["discovery"]["files"]], ["go.mod"])
        self.assertEqual(p["discovery_hash"], policy.digest(p["discovery"]))
        self.assertEqual({f["path"]: f["action"] for f in p["files"]}, {"AGENTS.md": "create", "CLAUDE.md": "create"})
        self.assertEqual(p["config"]["current"], {"policy_hash": None, "effective_config_hash": None, "overrides_hash": None})
        self.assertEqual(p["config"]["action"], "apply")

    def test_the_proposed_configuration_is_what_config_apply_records(self):
        self.overrides(self.a, limits={"max_attempts": 1}, add_required_checks=[a_check("lint")])
        proposed = self.init()["plan"]["config"]["proposed"]
        applied = json.loads(self.apply(check=True).stdout)
        self.assertEqual({k: proposed[k] for k in ("policy_hash", "effective_config_hash")}, {k: applied[k] for k in ("policy_hash", "effective_config_hash")})
        config = self.init()["plan"]["config"]
        self.assertEqual((config["action"], config["current"], config["proposed"]), ("unchanged", proposed, proposed))

    def test_it_is_deterministic(self):
        first = self.init()
        self.assertEqual(self.init(), first)
        elsewhere = self.w.root / "elsewhere"
        elsewhere.mkdir()
        self.write(GREENFIELD["web-react"], elsewhere)
        self.assertEqual(self.init(cwd=elsewhere), first)
        # what a plan does not depend on
        self.write({"notes.md": "x", ".env": "A=1", "internal/x.go": "package x\n"})
        os.utime(self.repo / "go.mod", (1, 1))
        self.doctor()  # a new revision of the record, with the same identity and configuration
        self.assertEqual(self.init()["plan_hash"], first["plan_hash"])

    def test_every_input_changes_the_hash(self):
        seen = [self.hash()]

        def changed(what):
            h = self.hash()
            self.assertNotIn(h, seen, what)
            seen.append(h)

        self.write({"go.mod": GREENFIELD["cli"]["go.mod"] + "// comment\n"})
        changed("a byte of a manifest")
        self.write({".golangci.yml": ""})
        changed("a tool's configuration file")
        self.write({".github/workflows/ci.yml": ""})
        changed("a workflow")
        self.write({"cmd/go.mod": GREENFIELD["cli"]["go.mod"]})
        changed("a component")
        self.write({"AGENTS.md": "# Mine\n"})
        changed("a file that would be modified")
        self.write({"AGENTS.md": "# Mine too\n"})
        changed("its content")
        self.write({"CLAUDE.md": "x\n"})
        changed("the other file")
        self.overrides(self.a)
        changed("an overrides file that restricts nothing")
        self.overrides(self.a, limits={"max_attempts": 2})
        changed("the overrides")
        self.apply(check=True)
        changed("the applied configuration")
        self.w.git("update-ref", "-d", "refs/heads/main", cwd=self.repo)
        changed("the base branch")

    def test_the_applied_overrides_are_an_input_even_without_effect(self):
        plans = []
        for alias in ("b", "c"):
            pid = self.register(alias, f"p-{alias}")
            self.write(GREENFIELD["cli"], self.w.root / alias)
            if alias == "c":
                self.overrides(pid, limits={"max_attempts": 3})  # what is inherited anyway
            self.apply(f"p-{alias}", check=True)
            self.overrides(pid, limits={"max_attempts": 1})
            plans.append(self.init(ref=f"p-{alias}")["plan"]["config"])
        self.assertIsNone(plans[0]["current"]["overrides_hash"])
        self.assertRegex(plans[1]["current"]["overrides_hash"], HASH)
        for p in plans:
            self.assertRegex(p["proposed"]["overrides_hash"], HASH)

    def test_a_new_policy_makes_a_plan_stale(self):
        copy = self.w.own_checkout()
        before = self.hash()
        g = json.loads((copy / "policy/global.json").read_text())
        (copy / "policy/global.json").write_text(json.dumps({**g, "version": 2}))
        after = self.hash()
        self.assertNotEqual(before, after)
        # the newest version of a profile is the one recommended; an older one can still be chosen
        p = json.loads((copy / "policy/profiles/cli.v1.json").read_text())
        for v in (2, 10):
            (copy / f"policy/profiles/cli.v{v}.json").write_text(json.dumps({**p, "version": v}))
        out = self.init()
        self.assertEqual(out["plan"]["profile"], {"name": "cli", "version": 10})
        self.assertEqual(self.hash("--profile", "cli@1"), after)

    def test_carrying_out_the_preview_leaves_nothing_to_do(self):
        for f in self.init()["plan"]["files"]:
            self.write({f["path"]: f["text"]})
        self.assertEqual({f["action"] for f in self.init()["plan"]["files"]}, {"unchanged"})

    def test_text_output_shows_the_files_and_that_nothing_was_written(self):
        self.write({"AGENTS.md": "# Private notes\n"})
        p = self.w.run("init", "--project", "alpha", "--plan", check=True)
        for part in ("cli@1", "modify AGENTS.md", "create CLAUDE.md", "nothing was written", "not an approval", self.hash()):
            self.assertIn(part, p.stdout)
        self.assertIn("  | - test: `go test ./...`", p.stdout)
        self.assertNotIn("Private", p.stdout)
        (self.repo / "AGENTS.md").write_bytes(b"\xff")
        self.assertIn("skip AGENTS.md: is not UTF-8 text\n", self.w.run("init", "--project", "alpha", "--plan", check=True).stdout)

    def test_incomplete_requests(self):
        for args in (["init", "--project", "alpha"], ["init", "--project", "alpha", "--apply"], ["init", "--project", "alpha", "--plan", "--apply"],
                     ["init", "--plan"], ["bootstrap"], ["bootstrap", "apply", "--project", "alpha"]):
            self.assertEqual(self.w.run(*args).returncode, 2, args)


class Decision(Base):
    """AC5: without one clear profile, a human decides."""

    def test_an_ambiguous_stack_lists_the_options_and_has_no_hash(self):
        self.ambiguous()
        out = self.init(rc=1)
        self.assertEqual((out["status"], out["plan_hash"], out["plan"]), ("needs-decision", None, None))
        self.assertIsNone(out["profile_source"])
        options = {o["profile"]["name"]: o for o in out["options"]}
        self.assertEqual([o["profile"]["name"] for o in out["options"]], ["ai-agent", "backend-api", "cli", "generic", "mobile", "web-react"])
        self.assertEqual(options["cli"]["evidence"], ["go.mod: github.com/spf13/cobra"])
        self.assertEqual(options["web-react"]["evidence"], ["web/package.json: react-dom"])
        self.assertEqual(options["generic"]["evidence"], [])
        self.assertIn("playwright", options["web-react"]["capabilities"])
        self.assertEqual({o["action"] for o in out["options"]}, {"apply"})
        self.assertEqual(self.record()["config"]["effective_config_hash"], None)
        text = self.w.run("init", "--project", "alpha", "--plan").stdout
        for part in ("needs-decision", "cli@1", "web-react@1", "web/package.json: react-dom", "--profile NAME@VERSION", "cannot be loosened"):
            self.assertIn(part, text)

    def test_the_human_decides(self):
        self.ambiguous()
        out = self.init("--profile", "web-react@1")
        self.assertEqual((out["status"], out["profile_source"], out["plan"]["profile"]["name"]), ("proposed", "operator", "web-react"))
        self.assertNotEqual(self.hash("--profile", "cli@1"), out["plan_hash"])
        self.assertEqual(self.init(rc=1)["status"], "needs-decision")  # the choice is not remembered

    def test_a_choice_against_the_evidence_is_said(self):
        out = self.init("--profile", "mobile@1")
        self.assertIn("points to cli", " ".join(out["notes"]))
        self.assertEqual(self.init("--profile", "cli@1")["notes"], [])

    def test_an_empty_repository_asks(self):
        (self.repo / "go.mod").unlink()
        out = self.init(rc=1)
        self.assertEqual((out["status"], len(out["options"])), ("needs-decision", 6))
        self.assertEqual(self.init("--profile", "generic@1")["plan"]["profile"], {"name": "generic", "version": 1})

    def test_the_applied_profile_is_a_decision_already_made(self):
        self.ambiguous()
        self.apply(check=True)
        out = self.init()
        self.assertEqual((out["profile_source"], out["plan"]["profile"]["name"]), ("registry", "cli"))
        self.assertIn("ambiguous: cli, web-react", " ".join(out["notes"]))
        self.write({"Gemfile": ""})
        self.assertIn("ambiguous: Gemfile", " ".join(self.init()["notes"]))

    def test_options_say_what_p2_would_refuse(self):
        self.ambiguous()
        self.apply(profile="cli@1", check=True)
        out = self.init("--profile", "web-react@1", rc=1)
        self.assertEqual((out["status"], out["plan_hash"], out["plan"]), ("blocked", None, None))
        self.assertIn("less restrictive", " ".join(out["blockers"]))
        actions = {o["profile"]["name"]: o["action"] for o in out["options"]}
        self.assertEqual(actions, {"cli": "unchanged", "generic": "apply", "ai-agent": "refused", "backend-api": "refused", "mobile": "refused", "web-react": "refused"})
        self.assertIn("refused", self.w.run("init", "--project", "alpha", "--plan", "--profile", "web-react@1").stdout)

    def test_overrides_that_do_not_fit_the_recommended_profile_block_it(self):
        self.overrides(self.a, capabilities=["playwright"])
        out = self.init(rc=1)
        self.assertEqual((out["status"], out["plan_hash"]), ("blocked", None))
        self.assertIn("capabilities", " ".join(out["blockers"]))

    def test_the_text_says_why_an_option_is_refused(self):
        self.ambiguous()
        self.overrides(self.a, capabilities=["playwright"])
        text = self.w.run("init", "--project", "alpha", "--plan").stdout
        self.assertRegex(text, r"  cli@1: refused \(.*capabilities.*\)\n")
        self.assertIn("  web-react@1: apply; capabilities playwright\n", text)
        self.overrides(self.a, capabilities=[])
        self.assertIn("  cli@1: apply; capabilities none\n", self.w.run("init", "--project", "alpha", "--plan").stdout)

    def test_an_unknown_version_blocks(self):
        self.assertIn("cli.v9.json", " ".join(self.init("--profile", "cli@9", rc=1)["blockers"]))

    def test_a_blocked_project_has_no_plan(self):
        self.w.git("remote", "set-url", "origin", "https://github.com/synthetic/other.git", cwd=self.repo)
        self.assertEqual(self.doctor()[0], 1)
        p = self.w.run("init", "--project", "alpha", "--plan")
        self.refused(p, "does not match its record")
        self.w.git("remote", "set-url", "origin", "https://github.com/synthetic/fixture-a.git", cwd=self.repo)
        out = self.init(rc=1)
        self.assertEqual((out["status"], out["plan_hash"]), ("blocked", None))
        self.assertIn("BLOCKED", " ".join(out["blockers"]))


class ReadOnly(Base):
    """AC1-AC3: nothing is written, nothing of the project runs, no secret is opened."""

    def trap(self):
        """Everything a careless discovery could run or read."""
        canary = self.w.tmp / "canary"
        sh = f"#!/bin/sh\necho \"$0\" >> '{canary}'\n"
        for name in ("npm", "node", "yarn", "go", "uv", "python", "make", "cargo", "corepack"):
            (self.w.bin / name).write_text(sh)
            (self.w.bin / name).chmod(0o755)
        self.write({"package.json": npm(dependencies=REACT, scripts={k: str(self.repo / "run.sh") for k in ("preinstall", "prepare", "build", "test", "lint")}),
                    "Makefile": f"X := $(shell touch {canary})\ntest:\n\ttouch {canary}\n", "setup.py": f"open({str(canary)!r}, 'w')\n",
                    "run.sh": sh, "gradlew": sh, "build.gradle": "", ".envrc": sh, "conftest.py": f"open({str(canary)!r}, 'w')\n",
                    ".env": "TOKEN=s3cr3t\n", ".env.local": "TOKEN=s3cr3t\n", "api/.env.production": "s3cr3t", ".npmrc": "s3cr3t", "id_rsa": "s3cr3t"})
        hook = self.repo / ".git/hooks/post-index-change"
        hook.parent.mkdir(exist_ok=True)
        for f in (hook, self.repo / "run.sh", self.repo / "gradlew"):
            f.write_text(sh)
            f.chmod(0o755)
        self.w.git("config", "core.fsmonitor", str(self.repo / "run.sh"), cwd=self.repo)
        return canary

    def test_nothing_is_written_and_nothing_runs(self):
        canary = self.trap()
        for profile in ([], ["--profile", "web-react@1"]):
            before = self.everything()
            self.w.run("bootstrap", "discover", "--project", "alpha", check=True)
            out = self.w.run("init", "--project", "alpha", "--plan", "--json", *profile)
            self.assertIn(out.returncode, (0, 1))
            self.assertNotIn("s3cr3t", out.stdout + out.stderr)
            self.assertEqual(self.everything(), before)
        self.assertFalse(canary.exists())
        self.assertFalse(self.w.refused.exists())

    def test_a_git_or_gh_in_the_checkout_is_not_run(self):
        canary = self.trap()
        for name in ("git", "gh"):
            shutil.copy(self.repo / "run.sh", self.repo / name)
        for path in (".", "", str(self.repo)):
            p = self.w.run("init", "--project", "alpha", "--plan", "--profile", "cli@1", cwd=self.repo, PATH=f"{path}{os.pathsep}{self.w.env()['PATH']}", )
            self.assertEqual(p.returncode, 0, p.stderr)
        linked = self.w.tmp / "linked-bin"
        linked.mkdir()
        (linked / "git").symlink_to(self.repo / "git")
        for rc, kw in ((2, {"GH_BIN": str(self.repo / "gh")}), (2, {"GH_BIN": "./gh"}), (0, {"PATH": f"{linked}{os.pathsep}{self.w.env()['PATH']}"})):
            p = self.w.run("init", "--project", "alpha", "--plan", "--profile", "cli@1", cwd=self.repo, **kw)
            self.assertEqual(p.returncode, rc, p.stdout + p.stderr)
        self.assertFalse(canary.exists())

    def test_only_manifests_are_opened_and_only_git_and_gh_started(self):
        self.trap()
        log = self.w.tmp / "audit.log"
        code = ("import json, os, sys\n"
                f"sys.path.insert(0, {str(ROOT / 'core')!r})\n"
                "from greenlight_core.cli import main\n"
                "seen = []\n"
                "sys.addaudithook(lambda e, a: seen.append((e, str(a[0]) if e != 'subprocess.Popen' else str(a[1][0]))) if e in ('open', 'subprocess.Popen', 'os.system', 'os.exec', 'os.posix_spawn', 'socket.connect') else None)\n"
                "rc = main(sys.argv[2:])\n"
                "opened = list(seen)\n"
                "open(sys.argv[1], 'w').write(json.dumps(opened))\n")
        p = subprocess.run([sys.executable, "-B", "-c", code, str(log), "init", "--project", "alpha", "--plan", "--profile", "web-react@1"],
                           env=self.w.env(), capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        seen = json.loads(log.read_text())
        self.assertEqual({os.path.basename(a) for e, a in seen if e != "open"}, {"git", "gh"})
        names = [os.path.basename(a) for e, a in seen if e == "open"]
        self.assertIn("package.json", names)
        relative = {a for e, a in seen if e == "open" and not os.path.isabs(a) and not a.isdigit()}
        shelf = {"skills"} | {p.name for p in (ROOT / "skills").rglob("*") if p.name not in (".DS_Store", "LICENSE")}  # Greenlight's own, opened name by name too
        self.assertEqual([p for p in self.repo.rglob("*") if p.name in shelf], [])  # the project has nothing that is called like one
        self.assertEqual(relative - shelf, {".github", "api", "package.json", "go.mod", "build.gradle", "Makefile", "AGENTS.md", "CLAUDE.md"})
        inside = {os.path.relpath(a, self.repo) for e, a in seen if e == "open" and a.startswith(str(self.repo))}
        self.assertEqual(inside, {".", ".git/config"})  # git gets the text of the second

    def test_a_database_from_p1_is_read_as_it_is(self):
        self.sql("DROP TABLE config_revisions")
        before = self.w.snapshot()
        self.init()
        self.assertEqual(self.w.snapshot(), before)

    def test_without_a_database_nothing_is_created(self):
        w = World()
        self.addCleanup(w.close)
        w.configure()
        for args in (["bootstrap", "discover", "--project", "x"], ["init", "--project", "x", "--plan"]):
            self.refused(w.run(*args), "no project")
        self.assertEqual(w.db_files(), [])


class Trust(Base):
    def test_a_moved_or_replaced_checkout_is_refused(self):
        self.repo.rename(self.w.root / "moved")
        self.refused(self.w.run("init", "--project", "alpha", "--plan"), "checkout")
        outside = self.w.tmp / "outside"
        shutil.copytree(self.w.root / "moved", outside)
        self.repo.symlink_to(outside)
        self.refused(self.w.run("init", "--project", "alpha", "--plan"), "checkout")

    def test_the_root_must_still_be_authorized(self):
        other = self.w.tmp / "other"
        other.mkdir()
        self.w.configure(roots=[other])
        self.refused(self.w.run("bootstrap", "discover", "--project", "alpha"), "outside every authorized root")

    def test_the_identity_must_still_be_confirmed(self):
        self.w.node_ids["synthetic/fixture-a"] = "R_another"
        self.refused(self.w.run("bootstrap", "discover", "--project", "alpha"), "node_id changed")

    def test_a_missing_gh_is_a_refusal(self):
        p = self.w.run("bootstrap", "discover", "--project", "alpha", GH_BIN="/no/such/gh")
        self.assertEqual((p.returncode, p.stdout), (2, ""))
        self.assertIn("GH_BIN", p.stderr)

    def test_an_altered_history_of_another_project_stops_the_plan(self):
        b = self.register("b", "beta")
        self.apply("beta", check=True)
        self.tamper(("UPDATE config_revisions SET inputs_json = '{}' WHERE project_id = ?", (b,)))
        self.refused(self.w.run("init", "--project", "alpha", "--plan"), "inconsistent")

    def observe(self, recheck, **patches):
        env = self.w.env()
        before = len(os.listdir("/dev/fd"))
        with unittest.mock.patch.object(bootstrap.identity, "recheck", recheck), unittest.mock.patch.multiple(bootstrap, **patches) if patches else unittest.mock.MagicMock():
            try:
                return bootstrap.observe(self.record(), self.w.roots, self.w.ghome, env)
            finally:
                self.assertEqual(len(os.listdir("/dev/fd")), before)

    def test_a_checkout_replaced_during_the_check_is_refused(self):
        def recheck(*_):
            return [], None
        self.assertEqual(self.observe(recheck)[0]["recommendation"]["profile"], "cli")

        def swap(*_):
            self.repo.rename(self.w.root / "old")
            shutil.copytree(self.w.root / "old", self.repo)
            return [], None
        with self.assertRaisesRegex(bootstrap.BootstrapError, "replaced"):
            self.observe(swap)
        with self.assertRaisesRegex(bootstrap.BootstrapError, "changed while it was being read"):
            self.observe(recheck, discover=unittest.mock.Mock(side_effect=OSError))

    def test_overrides_of_another_project_are_refused(self):
        b = self.register("b", "beta")
        self.overrides(self.a, _bound_to=b)
        self.assertEqual(self.init(rc=1)["status"], "blocked")

    def test_a_file_in_the_repository_is_not_authority(self):
        before = self.init()["options"]
        self.write({"policy/global.json": "{}", "greenlight.json": '{"profile": "web-react@1"}', f"overrides-{self.a}.json": "{}", "config.json": "{}"})
        out = self.init(cwd=self.repo)
        self.assertEqual((out["options"], out["plan"]["profile"]["name"]), (before, "cli"))


class Isolation(Base):
    def test_projects_do_not_influence_each_other(self):
        b = self.register("b", "beta")
        self.write(GREENFIELD["web-react"], self.w.root / "b")
        a_plan, b_plan = self.init(), self.init(ref="beta")
        self.assertEqual((a_plan["plan"]["profile"]["name"], b_plan["plan"]["profile"]["name"]), ("cli", "web-react"))
        self.assertNotIn("dev/b", json.dumps(a_plan))
        self.assertNotIn(b, json.dumps(a_plan))
        # everything that can happen to beta leaves alpha's plan as it was
        self.overrides(b, limits={"max_attempts": 1})
        self.apply("beta", "web-react@1", check=True)
        self.write({"AGENTS.md": "x\n", "api/pyproject.toml": "x ="}, self.w.root / "b")
        self.assertEqual(self.init(), a_plan)
        shutil.rmtree(self.w.root / "b")
        self.assertEqual(self.doctor("beta")[0], 1)
        self.assertEqual(self.init(), a_plan)

    def test_the_same_content_in_two_projects_is_two_plans(self):
        self.register("b", "beta")
        self.write(GREENFIELD["cli"], self.w.root / "b")
        a, b = self.init(), self.init(ref="beta")
        self.assertEqual(a["plan"]["discovery_hash"], b["plan"]["discovery_hash"])
        self.assertNotEqual(a["plan_hash"], b["plan_hash"])

    def test_planning_one_project_changes_no_row_of_any(self):
        b = self.register("b", "beta")
        before = self.dump(self.a), self.dump(b)
        self.init()
        self.init(ref="beta", rc=1)
        self.assertEqual((self.dump(self.a), self.dump(b)), before)


del ConfigBase  # its tests, if any, belong to test_config_cli

if __name__ == "__main__":
    unittest.main()
