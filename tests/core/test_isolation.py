"""Several projects in one Registry and one GREENLIGHT_HOME (P5): what is done to one never reaches another.

Three synthetic projects with different stacks share a host. Around every operation on one of them the others are
compared byte by byte: their rows in every table, their files with inode and time, their overrides. The tables are
read from the database itself, so one that does not say whose its rows are fails here.
"""
import concurrent.futures
import contextlib
import copy
import fcntl
import json
import os
import pathlib
import shutil
import signal
import sqlite3
import subprocess
import tempfile
import time
import unittest
import unittest.mock

from greenlight_core import cli, registry
from support import CLI, World
from test_discover import GREENFIELD
from test_integrity import VALIDATOR, example
from test_onboarding import APPLY, HALFWAY, ROLLBACK, Faults, forked
from test_policy import a_check

HASH0 = "sha256:" + "0" * 64
STACKS = {
    # alias: (profile, restrictions, files that were there before Greenlight, a command only this stack has)
    "web": ("web-react", {"limits": {"max_attempts": 2}}, {"AGENTS.md": "# Web\n\nUse tabs.\n", "CLAUDE.md": "# Claude for web\n"}, "npm run build"),
    "api": ("backend-api", {"add_required_checks": [a_check("api-tests")]}, {"AGENTS.md": "# API\n"}, "uv run python3 -m pytest"),
    "tool": ("cli", None, {}, "go test ./..."),
}


class Fleet(unittest.TestCase):
    fresh = None  # the prepared world, made once for the module and put back at the same path for every test
    onboarded = None  # the same with the three projects registered, applied and verified: (files, ids, plan hashes)
    policy = None  # another directory of policy files, for the tests that change them

    def setUp(self):
        if Fleet.fresh is None:
            self.w = World()
            self.addCleanup(self.w.close)
            self.w.configure()
            for alias, (profile, restrict, brownfield, _) in STACKS.items():
                repo = self.w.repo(alias, remote=f"https://github.com/synthetic/{alias}.git", node_id=f"R_synth_{alias}")
                for name, text in {**GREENFIELD[profile], **brownfield}.items():
                    (repo / name).parent.mkdir(parents=True, exist_ok=True)
                    (repo / name).write_text(text)
            Fleet.fresh = copy.deepcopy(self.w), self.keep()
        else:
            self.w = copy.deepcopy(Fleet.fresh[0])
            self.addCleanup(self.w.close)
            self.put_back(Fleet.fresh[1])
        self.db = self.w.ghome / "greenlight.db"
        self.ids = {}

    def keep(self):
        saved = tempfile.mkdtemp(prefix="greenlight-core-")
        unittest.addModuleCleanup(shutil.rmtree, saved)
        shutil.copytree(self.w.tmp, saved, symlinks=True, dirs_exist_ok=True)
        return saved

    def put_back(self, saved):
        shutil.rmtree(self.w.tmp, ignore_errors=True)
        shutil.copytree(saved, self.w.tmp, symlinks=True)

    def ready(self):
        """Three verified projects. Returns their plan hashes."""
        if Fleet.onboarded is None:
            self.register()
            hashes = self.onboard()
            Fleet.onboarded = self.keep(), dict(self.ids), hashes
        saved, ids, hashes = Fleet.onboarded
        self.put_back(saved)
        self.ids = dict(ids)
        return dict(hashes)

    def own_policy(self):
        self.policy = self.w.tmp / "policy"
        shutil.copytree(cli.POLICY, self.policy)
        return self.policy

    # ---------------------------------------------------------------- commands
    def run_(self, *args, rc=0, **env):
        def main(argv):
            with unittest.mock.patch.object(cli, "POLICY", self.policy or cli.POLICY):
                return cli.main(argv)
        p = forked(self.w, list(args), main, **env)
        self.assertNotIn("Traceback", p.stderr)
        self.assertEqual(p.returncode, rc, (args, p.stdout + p.stderr))
        return p

    def json(self, *args, **kw):
        return json.loads(self.run_(*args, "--json", **kw).stdout)

    def register(self, *aliases):
        for alias in aliases or STACKS:
            self.ids[alias] = self.json("register", "--repo", str(self.repo(alias)), "--name", alias)["project_id"]
            restrict = STACKS[alias][1]
            if restrict:
                self.overrides(alias).write_text(json.dumps({"schema_version": 1, "project_id": self.ids[alias], "restrict": restrict}))

    def repo(self, alias):
        return self.w.root / alias

    def overrides(self, alias):
        return self.w.ghome / f"overrides-{self.ids[alias]}.json"

    def config(self, alias, **kw):
        return self.json("config", "apply", "--project", alias, "--profile", f"{STACKS[alias][0]}@1", **kw)

    def plan(self, alias, **kw):
        return self.json("init", "--project", alias, "--plan", **kw)

    def init(self, alias, *args, **kw):
        return self.json("init", "--project", alias, *args, **kw)

    def onboard(self, *aliases):
        """{alias: plan hash} of projects that are configured, applied and verified."""
        hashes = {}
        for alias in aliases or STACKS:
            self.config(alias)
            hashes[alias] = self.plan(alias)["plan_hash"]
            self.init(alias, *APPLY, hashes[alias])
            self.init(alias, "--verify")
        return hashes

    def record(self, alias):
        return json.loads(self.run_("projects", "show", alias).stdout)

    def refused(self, *args, words=(), rc=1, **kw):
        err = self.run_(*args, rc=rc, **kw).stderr
        for word in words:
            self.assertIn(word, err)
        return err

    # ---------------------------------------------------------------- what belongs to a project
    def rows(self):
        """{project_id or None for the host: {table: rows}} of the whole database."""
        out = {}
        if not self.db.exists():
            return out
        with contextlib.closing(sqlite3.connect(self.db)) as c:
            c.execute("BEGIN")  # every table at one moment
            tables = [t for t, in c.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")]
            owner = dict(c.execute("SELECT operation_id, project_id FROM bootstrap_operations")) if "bootstrap_operations" in tables else {}
            for t in tables:
                columns = [d[1] for d in c.execute(f"PRAGMA table_info({t})")]
                for row in c.execute(f"SELECT * FROM {t} ORDER BY rowid"):
                    values = dict(zip(columns, row))
                    if t == "meta":
                        whose = None
                    elif "project_id" in columns:
                        whose = values["project_id"]
                    else:
                        whose = owner[values["operation_id"]]  # KeyError: a table that does not say whose its rows are
                    out.setdefault(whose, {}).setdefault(t, []).append(row)
        return out

    def files(self, alias):
        out = {}
        for d, dirs, names in os.walk(self.repo(alias)):
            for p in [pathlib.Path(d), *(pathlib.Path(d, n) for n in [*names, *dirs])]:
                st = p.lstat()
                content = os.readlink(p) if p.is_symlink() else p.read_bytes() if p.is_file() and st.st_mode & 0o400 else None
                out[str(p)] = (st.st_mode, st.st_ino, st.st_mtime_ns, st.st_nlink, content)
        return out

    def state(self, alias, locks=True):
        """The files of GREENLIGHT_HOME that carry the name of a project."""
        out = {}
        for p in self.w.ghome.iterdir():
            if self.ids[alias] in p.name and (locks or p.suffix != ".lock"):
                st = p.stat()
                out[p.name] = (st.st_mode, st.st_ino, st.st_mtime_ns, st.st_nlink, p.read_bytes() if st.st_mode & 0o400 else None)
        return out

    def fingerprint(self, alias, locks=True):
        return self.rows().get(self.ids[alias]), self.files(alias), self.state(alias, locks)

    @contextlib.contextmanager
    def only(self, *mine, locks=True):
        """Nothing that belongs to another project changes, and nothing appears that belongs to nobody."""
        others = [a for a in self.ids if a not in mine]
        before, host = {a: self.fingerprint(a, locks) for a in others}, self.rows().get(None)
        yield
        for a in others:
            rows, files, state = self.fingerprint(a, locks)
            self.assertEqual(rows, before[a][0], a)
            self.assertEqual({p for p in files.keys() | before[a][1].keys() if files.get(p) != before[a][1].get(p)}, set(), a)
            self.assertEqual(state, before[a][2], a)
        if host is not None:  # the first command makes the database
            self.assertEqual(self.rows().get(None), host)
        self.assertLessEqual(set(self.rows()), {None, *self.ids.values()})
        host_files = {"config.json", *(f"greenlight.db{s}" for s in ("", "-wal", "-shm", ".init.lock"))}
        for name in set(os.listdir(self.w.ghome)) - host_files:
            self.assertTrue(any(pid in name for pid in self.ids.values()), name)

    @contextlib.contextmanager
    def nothing(self):
        """No project changes at all. An operation that is refused may leave the lock file of its project: new, and empty."""
        def locks():
            return {p.name: (p.stat().st_ino, p.stat().st_mtime_ns, p.stat().st_size) for p in self.w.ghome.glob("*.lock")}
        before = locks()
        with self.only(locks=False):
            yield
        after = locks()
        self.assertEqual({n: after.get(n) for n in before}, before)
        self.assertEqual({v[2] for v in after.values()} - {0}, set())

    def not_eligible(self):
        """AC10."""
        for alias in self.ids:
            rec = self.record(alias)
            self.assertIn(rec["lifecycle"], ("REGISTERED", "BLOCKED"))
            self.assertEqual((rec["config"]["approved_hash"], rec["credentials"], rec["merge"]), (None, {"worker": None, "gate": None}, {"mode": "human-only"}))


class Flow(Fleet):
    """AC1-AC4, AC9, AC10: the complete flow of each project, one step of each in turn."""

    def test_the_complete_flow_interleaved(self):
        before = {}
        for alias in STACKS:
            with self.only(alias):
                self.register(alias)
            before[alias] = self.files(alias)
        self.assertEqual(len(set(self.ids.values())), 3)
        hashes, seen = {}, {}

        def answered(alias, out):
            """Every answer says which project it is about."""
            self.assertEqual((out["project_id"], out["alias"]), (self.ids[alias], alias))
            for other in self.ids.keys() - {alias}:
                self.assertNotIn(self.ids[other], json.dumps(out))
                self.assertNotIn(str(self.repo(other)), json.dumps(out))
            return out

        def discover(alias):
            out = answered(alias, self.json("bootstrap", "discover", "--project", alias))
            self.assertEqual(out["recommended_profile"], {"name": STACKS[alias][0], "version": 1})

        def plan(alias):
            out = answered(alias, self.plan(alias))
            hashes[alias] = out["plan_hash"]
            self.assertEqual((out["plan"]["project"]["project_id"], out["plan"]["project"]["checkout_root"]), (self.ids[alias], str(self.repo(alias))))

        def applied(alias):
            answered(alias, self.init(alias, *APPLY, hashes[alias]))
            text = (self.repo(alias) / "AGENTS.md").read_text()
            for other, (*_, brownfield, command) in STACKS.items():
                self.assertEqual(command in text, other == alias, (alias, other))
                self.assertEqual(brownfield.get("AGENTS.md", "\0") in text, other == alias and "AGENTS.md" in brownfield)

        def status(alias):
            out = answered(alias, self.json("bootstrap", "status", "--project", alias))
            self.assertEqual((out["onboarding"], out["plan_hash"], len(out["operations"])), ("verified", hashes[alias], 1))
            shown = answered(alias, json.loads(self.run_("config", "show", "--project", alias).stdout))
            history = json.loads(self.run_("config", "history", "--project", alias).stdout)
            self.assertEqual([h["effective_config_hash"] for h in history], [shown["effective_config_hash"]])

        def rollback(alias):
            answered(alias, self.init(alias, *ROLLBACK, hashes[alias]))
            self.assertEqual({p: v[-1] for p, v in self.files(alias).items() if ".git/" not in p}, {p: v[-1] for p, v in before[alias].items() if ".git/" not in p})

        for step in (lambda a: self.assertEqual(answered(a, self.json("doctor", "--project", a))["status"], "ok"),
                     lambda a: seen.setdefault(a, answered(a, self.config(a))),
                     discover, plan, applied, lambda a: answered(a, self.init(a, "--verify")), status):
            for alias in STACKS:
                with self.only(alias):
                    step(alias)
                self.not_eligible()
        records = {a: self.record(a) for a in STACKS}
        for what in (lambda r: r["config"]["profile"]["name"], lambda r: r["config"]["effective_config_hash"], lambda r: r["onboarding"]["plan_hash"],
                     lambda r: r["repo"]["node_id"], lambda r: r["repo"]["canonical_remote"], lambda r: r["checkout_root"]):
            self.assertEqual(len({what(r) for r in records.values()}), 3)
        self.assertEqual([records[a]["limits"]["max_attempts"] for a in STACKS], [2, 3, 3])
        self.assertEqual([[c["name"] for c in records[a]["policy"]["required_checks"]] for a in STACKS], [[], ["api-tests"], []])
        for alias in ("api", "web", "tool"):  # in another order than the one they were applied in
            with self.only(alias):
                rollback(alias)
            self.not_eligible()
        self.assertEqual({a: self.record(a)["onboarding"]["state"] for a in STACKS}, dict.fromkeys(STACKS, "none"))

    def test_every_reference_form_is_exact(self):
        self.ready()
        with self.nothing():
            for alias, pid in self.ids.items():
                self.assertEqual(self.record(pid), self.record(alias))
                self.assertEqual(self.json("bootstrap", "status", "--project", pid)["alias"], alias)
            pid = self.ids["web"]
            for ref in ("we", "WEB", "web ", "web%", "*", "", pid.upper(), "synthetic/web", str(self.repo("web")), "R_synth_web", f"{pid}' OR '1'='1"):
                self.refused("projects", "show", ref, words=["no project with alias or project_id"])
            for ref in (pid[:-1], "github.com/synthetic/web"):  # and every command reads it the same way
                for args in (["projects", "show", ref], ["doctor", "--project", ref], ["config", "show", "--project", ref], ["config", "history", "--project", ref],
                             ["config", "apply", "--project", ref, "--profile", "cli@1"], ["bootstrap", "discover", "--project", ref],
                             ["bootstrap", "status", "--project", ref], ["init", "--project", ref, "--plan"], ["init", "--project", ref, "--verify"],
                             ["init", "--project", ref, *APPLY, HASH0], ["init", "--project", ref, *ROLLBACK, HASH0]):
                    self.refused(*args, words=["no project with alias or project_id"])

    def test_the_working_directory_chooses_nothing(self):
        self.register()
        with self.only("api"):
            p = self.w.run("config", "apply", "--project", "api", "--profile", "backend-api@1", cwd=self.repo("web"))
            self.assertEqual(p.returncode, 0, p.stderr)

    def test_the_existing_contracts_carry_the_identity(self):
        """AC9: the documents that B1 and B5 will write cannot leave out whose they are, nor say it in another form.

        That the project and the repository belong together no contract can say; whoever writes them has to check it.
        """
        self.ready()
        for alias in STACKS:
            rec = self.record(alias)
            VALIDATOR.check("project", rec)
            repo = rec["repo"]["canonical_remote"]
            for contract in ("event", "checkpoint"):
                doc = {**example(contract), "project_id": rec["project_id"], "repo": repo}
                self.assertEqual(VALIDATOR.errors(contract, doc), [])
                for wrong in (alias, rec["project_id"].upper(), rec["project_id"] + "\n", "", None):
                    self.assertNotEqual(VALIDATOR.errors(contract, {**doc, "project_id": wrong}), [], (contract, wrong))
                for wrong in ("", None, rec["repo"], "https://github.com/synthetic/web.git", "github.com/synthetic"):
                    self.assertNotEqual(VALIDATOR.errors(contract, {**doc, "repo": wrong}), [], (contract, wrong))
                for missing in ("project_id", "repo"):
                    self.assertNotEqual(VALIDATOR.errors(contract, {k: v for k, v in doc.items() if k != missing}), [], (contract, missing))

    def test_ready_is_not_storable_for_any(self):
        self.ready()
        with contextlib.closing(sqlite3.connect(self.db)) as c:
            for pid in self.ids.values():
                with self.assertRaises(sqlite3.IntegrityError):
                    c.execute("UPDATE projects SET lifecycle = 'READY' WHERE project_id = ?", (pid,))
        store = registry.Store(self.db, VALIDATOR, create=False)
        self.addCleanup(store.close)
        for alias in STACKS:
            with self.assertRaises(registry.RegistryError):
                store.set_lifecycle(alias, "READY", [])


class Foreign(Fleet):
    """AC5: plans, references and files of another project."""

    def test_a_plan_of_another_project(self):
        self.register()
        plans = {a: self.plan(a)["plan_hash"] for a in STACKS}
        with self.nothing():
            for alias in STACKS:
                for other in STACKS.keys() - {alias}:
                    self.refused("init", "--project", alias, *APPLY, plans[other], words=["not the plan of this project"])
                    self.refused("init", "--project", alias, *ROLLBACK, plans[other], words=["not the last plan applied to this project"])
        self.init("web", *APPLY, plans["web"])
        with self.nothing():  # also once it is applied to its own project
            for alias in ("api", "tool"):
                self.refused("init", "--project", alias, *APPLY, plans["web"], words=["not the plan of this project"])
                self.refused("init", "--project", alias, *ROLLBACK, plans["web"], words=["not the last plan applied to this project"])

    def test_a_rollback_with_the_plan_of_another_project_that_is_applied_too(self):
        hashes = self.ready()
        with self.nothing():
            for alias in STACKS:
                for other in STACKS.keys() - {alias}:
                    self.refused("init", "--project", alias, *ROLLBACK, hashes[other], words=["not the last plan applied to this project"])
                    self.refused("init", "--project", alias, *ROLLBACK, hashes[other], "--keep-changed", words=["not the last plan applied to this project"])

    def test_a_rollback_repeated_asks_too_whose_repository_it_is(self):
        hashes = self.ready()
        self.init("api", *ROLLBACK, hashes["api"])
        self.assertEqual(self.init("api", *ROLLBACK, hashes["api"])["action"], "unchanged")
        self.w.git("remote", "set-url", "origin", "https://github.com/synthetic/web.git", cwd=self.repo("api"))
        with self.nothing():
            self.refused("init", "--project", "api", *ROLLBACK, hashes["api"], words=["does not match its record"])

    def test_equal_projects_have_different_plans(self):
        """The same files, profile and configuration: only the identity differs."""
        self.register("tool")
        twin = self.w.repo("twin", remote="https://github.com/synthetic/twin.git", node_id="R_synth_twin")
        for name, text in GREENFIELD["cli"].items():
            (twin / name).write_text(text)
        self.ids["twin"] = self.json("register", "--repo", str(twin), "--name", "twin")["project_id"]
        one, two = self.plan("tool"), self.plan("twin")
        self.assertEqual((one["plan"]["discovery_hash"], one["plan"]["files"]), (two["plan"]["discovery_hash"], two["plan"]["files"]))
        self.assertNotEqual(one["plan_hash"], two["plan_hash"])
        proposed = [p["plan"]["config"]["proposed"] for p in (one, two)]
        self.assertEqual(proposed[0]["policy_hash"], proposed[1]["policy_hash"])
        self.assertNotEqual(proposed[0]["effective_config_hash"], proposed[1]["effective_config_hash"])
        with self.nothing():
            self.refused("init", "--project", "twin", *APPLY, one["plan_hash"])
        with self.only("tool"):
            self.init("tool", *APPLY, one["plan_hash"])

    def test_an_identity_that_is_taken(self):
        self.ready()
        web = self.repo("web")
        other = self.w.repo("other", remote="https://github.com/synthetic/other.git", node_id="R_synth_other")
        with self.nothing():
            self.refused("register", "--repo", str(other), "--name", "web", words=["taken"])
            self.refused("register", "--repo", str(web), "--name", "web2", words=["already registered"])
            self.w.node_ids["synthetic/other"] = "R_synth_web"
            self.refused("register", "--repo", str(other), "--name", "other")
            self.w.git("remote", "set-url", "origin", "git@github.com:Synthetic/Web.git", cwd=other)
            self.refused("register", "--repo", str(other), "--name", "other", words=["already registered"])

    def test_a_project_that_takes_the_identity_of_another(self):
        """Its remote now says that it is web: it is blocked, and nothing of it is written, under either name."""
        hashes = self.ready()
        self.w.git("remote", "set-url", "origin", "https://github.com/synthetic/web.git", cwd=self.repo("api"))
        with self.only("api"):
            self.refused("init", "--project", "api", *ROLLBACK, hashes["api"], words=["does not match its record"])
            self.refused("init", "--project", "api", "--verify")
            self.run_("doctor", "--project", "api", rc=1)
        self.assertEqual((self.record("api")["lifecycle"], self.record("web")["lifecycle"]), ("BLOCKED", "REGISTERED"))
        self.assertEqual(self.init("web", "--verify")["onboarding"], "verified")

    def test_a_configuration_needs_the_repository_it_is_for(self):
        """AC9: also the operation that writes nothing in it asks whether the project is still the same one."""
        self.register()
        config = ("config", "apply", "--project", "api", "--profile", "backend-api@1")
        with self.nothing():
            for more in ((), ("--plan",)):
                self.refused(*config, *more, rc=2, words=["could not be verified"], SHIM_NODE_IDS="{}")
        self.w.git("remote", "set-url", "origin", "https://github.com/synthetic/web.git", cwd=self.repo("api"))
        with self.nothing():
            for more in ((), ("--plan",)):
                self.refused(*config, *more, words=["does not match its record"])
        shutil.rmtree(self.repo("api"))
        with self.nothing():
            self.refused(*config, words=["is not there any more"])

    def test_overrides_of_another_project(self):
        self.register()
        shutil.copy(self.overrides("web"), self.overrides("tool"))
        with self.nothing():
            self.refused("config", "apply", "--project", "tool", "--profile", "cli@1")
            self.assertEqual(self.plan("tool", rc=1)["status"], "blocked")
        with self.only("web"):
            self.config("web")

    def test_files_that_lead_to_another_project(self):
        """A link from one checkout into another: the plan skips it, and the other project's file is not even opened for writing."""
        self.register()
        api, web = self.repo("api"), self.repo("web")
        for link in (lambda: (api / "AGENTS.md").symlink_to(web / "AGENTS.md"), lambda: os.link(web / "AGENTS.md", api / "AGENTS.md")):
            (api / "AGENTS.md").unlink()
            link()
            with self.subTest(linked=(api / "AGENTS.md").is_symlink()), self.only("api"):
                h = self.json("init", "--project", "api", "--plan", "--profile", "backend-api@1")["plan_hash"]
                self.assertEqual(self.init("api", *APPLY, h, "--profile", "backend-api@1")["files"], {"AGENTS.md": "skip", "CLAUDE.md": "skip"})
                self.refused("init", "--project", "api", "--verify", words=["AGENTS.md"])
                self.init("api", *ROLLBACK, h)

    def test_a_repository_inside_another(self):
        self.register("web")
        inner = self.w.repo("web/packages", remote="https://github.com/synthetic/inner.git", node_id="R_synth_inner")
        for name, text in GREENFIELD["cli"].items():
            (inner / name).write_text(text)
        self.ids["inner"] = self.json("register", "--repo", str(inner), "--name", "inner")["project_id"]
        plan = self.plan("web")
        self.assertEqual([c["manifest"] for c in plan["plan"]["discovery"]["components"]], ["package.json"])
        mine = {n: (self.repo("web") / n).read_bytes() for n in ("AGENTS.md", "CLAUDE.md", "package.json")}
        self.init("inner", *APPLY, self.plan("inner")["plan_hash"])
        self.assertEqual({n: (self.repo("web") / n).read_bytes() for n in mine}, mine)
        inside = {p: v[-1] for p, v in self.files("web").items() if str(inner) in p}
        self.init("web", *APPLY, plan["plan_hash"])  # what is done to the inner one is not an input of the outer plan
        self.assertEqual({p: v[-1] for p, v in self.files("web").items() if str(inner) in p}, inside)

    def test_what_is_inside_another_repository_is_not_even_counted(self):
        self.register("web")
        before = self.plan("web")
        inner = self.w.repo("web/packages", remote="https://github.com/synthetic/inner.git", node_id="R_synth_inner")
        outer = self.plan("web")
        for i in range(40):
            (inner / f"f{i}").touch()
        with unittest.mock.patch.object(cli.bootstrap, "MAX_ENTRIES", 30):
            self.assertEqual(self.plan("web")["plan_hash"], outer["plan_hash"])
        # nor its workflows, when the repository is .github itself or a directory of it
        shutil.rmtree(inner)
        self.assertEqual(self.plan("web")["plan_hash"], before["plan_hash"])
        for where in ("web/.github", "web/.github/workflows"):
            with self.subTest(where):
                other = self.w.repo(where, remote="https://github.com/synthetic/ci.git", node_id="R_synth_ci")
                child = self.repo("web") / ".github/workflows/child.yml"
                without = self.plan("web")["plan"]["discovery"]
                child.parent.mkdir(exist_ok=True)
                child.touch()
                self.assertEqual(self.plan("web")["plan"]["discovery"], without)
                self.assertIn("is another repository", " ".join(without["gaps"]))
                shutil.rmtree(self.repo("web") / ".github")
                del other

    def test_a_stored_operation_of_another_project(self):
        """Its hash is right and its record was made to agree: only the identity in the plan tells."""
        self.register("web", "tool")
        hashes = self.onboard("web")
        web, tool = self.ids["web"], self.ids["tool"]
        rec = self.record("tool")
        forged = json.dumps({**rec, "onboarding": {**rec["onboarding"], "state": "applied", "plan_hash": hashes["web"]}},
                            sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        with contextlib.closing(sqlite3.connect(self.db)) as c, c:
            for t in ("project_revisions_no_update", "bootstrap_operations_no_update"):
                c.execute(f"DROP TRIGGER {t}")
            c.execute("UPDATE bootstrap_operations SET project_id = ? WHERE project_id = ?", (tool, web))
            c.execute("UPDATE projects SET record_json = ? WHERE project_id = ?", (forged, tool))
            c.execute("UPDATE project_revisions SET record_json = ? WHERE project_id = ? AND revision = ?", (forged, tool, rec["revision"]))
        self.assertEqual(self.record("tool")["onboarding"]["plan_hash"], hashes["web"])
        files = self.files("tool"), self.files("web")
        for args in (["bootstrap", "status", "--project", "tool"], ["init", "--project", "tool", *ROLLBACK, hashes["web"]], ["init", "--project", "tool", "--verify"],
                     ["init", "--project", "tool", *APPLY, hashes["web"]], ["init", "--project", "tool", "--plan"]):
            self.refused(*args, words=["'tool' is inconsistent"])
        self.assertEqual((self.files("tool"), self.files("web")), files)

    def test_an_operation_is_finished_only_for_its_own_project(self):
        self.register()
        plans = {a: self.plan(a) for a in ("web", "tool")}
        store = registry.Store(self.db, VALIDATOR, create=False)
        self.addCleanup(store.close)
        ops = {a: store.begin_bootstrap(store.get(a), "apply", p["plan_hash"], {"plan": p["plan"], "replaced": {}}) for a, p in plans.items()}
        shipped = cli.policy.read(VALIDATOR, cli.POLICY, "cli", 1)
        with self.nothing():
            for op, project in (("web", "tool"), ("tool", "web"), ("web", "api")):
                with self.assertRaises(registry.RegistryError):
                    store.finish_bootstrap(ops[op], self.ids[project], shipped, None)
            with self.assertRaises(registry.RegistryError):  # and a plan starts only for the project it is of
                store.begin_bootstrap(store.get("api"), "apply", plans["web"]["plan_hash"], {"plan": plans["web"]["plan"], "replaced": {}})
        self.assertEqual(store.finish_bootstrap(ops["tool"], self.ids["tool"], shipped, None)["onboarding"]["state"], "applied")
        # a rollback has no configuration that would tell
        undo = store.begin_bootstrap(store.get("tool"), "rollback", plans["tool"]["plan_hash"], undoes=ops["tool"]["operation_id"])
        with self.nothing():
            for project in ("web", "api"):  # with an unfinished operation of its own, and without one
                with self.assertRaises(registry.RegistryError):
                    store.finish_bootstrap(undo, self.ids[project])
        with self.nothing(), self.assertRaises(TypeError):  # what kind it is, is what was stored: an apply needs a configuration
            store.finish_bootstrap({**ops["web"], "kind": "rollback"}, self.ids["web"])
        self.assertEqual(store.finish_bootstrap(undo, self.ids["tool"])["onboarding"]["state"], "none")


class Concurrent(Fleet):
    """AC6: real processes, through bin/greenlight."""

    def process(self, *args):
        p = subprocess.run([str(CLI), *args], env=self.w.env(), capture_output=True, text=True, timeout=120)
        self.assertEqual(p.returncode, 0, (args, p.stdout + p.stderr))
        return p.stdout

    def flow(self, alias):
        """The complete flow after registering. Every command has to succeed: nobody else is in the way."""
        def do(*args):
            return json.loads(self.process(*args, "--json"))
        self.assertEqual(do("doctor", "--project", alias)["status"], "ok")
        do("config", "apply", "--project", alias, "--profile", f"{STACKS[alias][0]}@1")
        do("bootstrap", "discover", "--project", alias)
        h = do("init", "--project", alias, "--plan")["plan_hash"]
        do("init", "--project", alias, *APPLY, h)
        self.assertEqual(do("init", "--project", alias, "--verify")["onboarding"], "verified")
        self.assertEqual(do("bootstrap", "status", "--project", alias)["plan_hash"], h)
        do("init", "--project", alias, *ROLLBACK, h)
        return alias

    def story(self, alias):
        """What happened to a project, without what differs between two runs: times, and names that are random."""
        rows = self.rows()[self.ids[alias]]
        kinds = {op[1]: i for i, op in enumerate(rows["bootstrap_operations"])}
        return ([(r[1], r[4]) for r in rows["project_revisions"]], [r[1] for r in rows["config_revisions"]],
                [(op[3], op[6] and kinds[op[6]]) for op in rows["bootstrap_operations"]], [(kinds[e[1]], e[2], e[3]) for e in rows["bootstrap_events"]])

    def test_complete_flows_at_the_same_time(self):
        """At once, the same happens to each project as one after the other."""
        stories = []
        for workers in (1, 3):
            self.put_back(Fleet.fresh[1])
            with concurrent.futures.ThreadPoolExecutor(workers) as ex:
                out = ex.map(lambda a: self.process("register", "--repo", str(self.repo(a)), "--name", a, "--json"), STACKS)
                self.ids = {a: json.loads(o)["project_id"] for a, o in zip(STACKS, out)}
                files = {a: self.contents(a) for a in STACKS}
                self.assertEqual(list(ex.map(self.flow, STACKS)), list(STACKS))
            self.assertEqual({a: self.contents(a) for a in STACKS}, files)
            self.not_eligible()
            stories.append({a: self.story(a) for a in STACKS})
        self.assertEqual(stories[0], stories[1])
        self.assertEqual([len(s[2]) for s in stories[1].values()], [2, 2, 2])

    def contents(self, alias):
        return {p: v[-1] for p, v in self.files(alias).items() if "/.git/" not in p}

    def test_a_busy_project_does_not_hold_the_others(self):
        self.register()
        fd = os.open(self.w.ghome / f"project-{self.ids['web']}.lock", os.O_CREAT | os.O_RDWR, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        with self.only("api", "tool"):
            for alias in ("api", "tool"):
                self.config(alias)
                h = self.plan(alias)["plan_hash"]
                self.init(alias, *APPLY, h)
                self.init(alias, "--verify")
                self.init(alias, *ROLLBACK, h)
            self.refused("init", "--project", "web", "--verify", words=["another operation"])

    def test_a_process_that_hangs_while_opening_the_registry_is_not_waited_for_for_ever(self):
        self.register()
        fd = os.open(self.w.ghome / "greenlight.db.init.lock", os.O_RDWR)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        with self.nothing(), unittest.mock.patch.object(registry, "PATIENCE", 0.3):
            self.refused("doctor", "--project", "tool", words=["in use"])
            self.refused("bootstrap", "status", "--project", "tool", words=["in use"])
        fcntl.flock(fd, fcntl.LOCK_UN)
        self.assertEqual(self.json("doctor", "--project", "tool")["status"], "ok")

    def test_reading_one_project_while_the_others_write(self):
        self.register()
        self.onboard("tool")
        stop = []

        def write(alias):
            while not stop:
                self.flow(alias)
        with concurrent.futures.ThreadPoolExecutor(2) as ex:
            writers = [ex.submit(write, a) for a in ("web", "api")]
            try:
                with self.only("web", "api"):
                    answers = {self.process("bootstrap", "status", "--project", "tool", "--json") for _ in range(4)}
                    plans = {self.process("init", "--project", "tool", "--plan", "--json") for _ in range(4)}
            finally:
                stop.append(True)
            for w in writers:
                w.result()
        self.assertEqual((len(answers), len(plans)), (1, 1))


class Interrupted(Fleet):
    """AC7: one project is stopped at every write; the others are as they were, and can go on meanwhile."""

    def child(self, alias, action, n, *args):
        p = forked(self.w, ["init", "--project", alias, *args], lambda argv: Faults.with_faults(action, n, argv))
        self.assertNotIn("Traceback", p.stderr)
        points = [line for line in p.stderr.splitlines() if line.startswith("points=")]
        return p.returncode, int(points[0][7:]) if points else None

    def test_at_every_write_of_an_apply_and_of_a_rollback(self):
        hashes = self.ready()
        self.init("web", *ROLLBACK, hashes["web"])
        hashes["web"] = self.plan("web")["plan_hash"]
        original = {n: (self.repo("web") / n).read_bytes() for n in ("AGENTS.md", "CLAUDE.md")}
        for args in (APPLY, ROLLBACK):
            saved = self.keep()
            rc, points = self.child("web", lambda _: None, 0, *args, hashes["web"])
            self.assertEqual(rc, 0)
            self.assertGreater(points, 20)
            for n in range(1, points + 1):
                self.put_back(saved)
                with self.only("web"):
                    self.assertEqual(self.child("web", Faults.kill, n, *args, hashes["web"])[0], -signal.SIGKILL)
                way = (APPLY if n % 2 else ROLLBACK) if args is APPLY else ROLLBACK  # both ways out, in turn
                with self.only("web"):
                    if way is APPLY or self.record("web")["onboarding"]["state"] != "none":
                        self.init("web", *way, hashes["web"])
                out = self.json("bootstrap", "status", "--project", "web")
                self.assertEqual((out["pending"], out["onboarding"], out["plan_hash"]), (None, *(("applied", hashes["web"]) if way is APPLY else ("none", None))))
                now = {n: (self.repo("web") / n).read_bytes() for n in original}
                self.assertEqual([now[n] == original[n] for n in original], [way is ROLLBACK] * 2)
                self.assertEqual([p.name for p in self.repo("web").iterdir() if p.name.startswith(".greenlight-")], [])
            self.put_back(saved)
            if args is APPLY:
                self.init("web", *APPLY, hashes["web"])

    def test_the_others_work_while_one_is_unfinished(self):
        self.register()
        plan = self.plan("web")["plan_hash"]
        self.child("web", Faults.kill, HALFWAY, *APPLY, plan)
        self.assertEqual(self.record("web")["onboarding"]["state"], "planned")
        with self.only("api", "tool"):
            for alias, h in self.onboard("api", "tool").items():
                self.assertEqual(self.json("doctor", "--project", alias)["status"], "ok")
                self.init(alias, *ROLLBACK, h)
        with self.only("web"):
            self.assertEqual(self.init("web", *APPLY, plan)["action"], "applied")
            self.assertEqual(self.init("web", "--verify")["onboarding"], "verified")

    def test_the_others_work_while_one_is_in_the_middle(self):
        """Not stopped but running: it holds its lock, half of its files are written, and it goes on afterwards."""
        self.register()
        plan = self.plan("web")["plan_hash"]
        there, go_on = self.w.tmp / "there", self.w.tmp / "go-on"

        def wait(_):
            there.touch()
            until = time.monotonic() + 300
            while not go_on.exists():
                if time.monotonic() > until:
                    os._exit(98)  # never on without being told
                time.sleep(0.02)
        pid = os.fork()
        if pid == 0:
            rc = 99
            try:
                rc = self.child("web", wait, HALFWAY, *APPLY, plan)[0]
            finally:
                os._exit(rc)
        try:
            until = time.monotonic() + 60
            while not there.exists() and time.monotonic() < until:
                time.sleep(0.02)
            self.assertTrue(there.exists())
            self.refused("init", "--project", "web", "--verify", words=["another operation"])
            with self.only("api", "tool"):
                for alias, h in self.onboard("api", "tool").items():
                    self.init(alias, *ROLLBACK, h)
            with self.only("web"):
                go_on.touch()
                self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]), 0)
                pid = None
        finally:
            if pid:
                os.kill(pid, signal.SIGKILL)
                os.waitpid(pid, 0)
        self.assertEqual(self.init("web", "--verify")["onboarding"], "verified")

    def test_two_unfinished_at_once_each_with_its_own_way_out(self):
        self.register()
        plans = {a: self.plan(a)["plan_hash"] for a in STACKS}
        for alias, n in (("web", HALFWAY), ("api", 12)):
            with self.only(alias):
                self.child(alias, Faults.kill, n, *APPLY, plans[alias])
        with self.only("tool"):
            self.init("tool", *APPLY, plans["tool"])
        with self.nothing():
            for alias, other in (("web", "api"), ("api", "web")):
                for way in (APPLY, ROLLBACK):
                    self.refused("init", "--project", alias, *way, plans[other], words=["unfinished", plans[alias]])
        with self.only("api"):
            self.init("api", *ROLLBACK, plans["api"])
        with self.only("web"):
            self.init("web", *APPLY, plans["web"])
        self.assertEqual([self.record(a)["onboarding"]["state"] for a in STACKS], ["applied", "none", "applied"])
        self.not_eligible()


class Failures(Fleet):
    """AC8: whatever goes wrong with web stays with web."""

    def setUp(self):
        super().setUp()
        self.hashes = self.ready()

    def healthy(self):
        for alias in ("api", "tool"):
            self.assertEqual(self.json("doctor", "--project", alias)["status"], "ok")
            self.assertEqual(self.init(alias, "--verify")["onboarding"], "verified")
            self.assertEqual(self.record(alias)["onboarding"], {**self.record(alias)["onboarding"], "state": "verified", "plan_hash": self.hashes[alias]})

    def broken(self, *failing):
        """web fails in each of these ways, the others do not notice."""
        with self.only("web"):
            for args, rc in failing:
                self.run_(*args, rc=rc)
        self.healthy()
        self.not_eligible()

    DOCTOR, VERIFY = ("doctor", "--project", "web"), ("init", "--project", "web", "--verify")

    def test_a_checkout_that_is_gone(self):
        shutil.rmtree(self.repo("web"))
        self.broken((self.DOCTOR, 1), (self.VERIFY, 1), (("init", "--project", "web", "--plan"), 1), (("init", "--project", "web", *ROLLBACK, self.hashes["web"]), 1))
        self.assertEqual(self.record("web")["lifecycle"], "BLOCKED")

    def test_an_identity_that_cannot_be_checked(self):
        with self.only("web"):
            for args in (self.DOCTOR, self.VERIFY):
                self.run_(*args, rc=2, SHIM_NODE_IDS=json.dumps({k: v for k, v in self.w.node_ids.items() if "web" not in k}))
        self.healthy()

    def test_its_profile_is_damaged(self):
        path = self.own_policy() / "profiles/web-react.v1.json"
        path.write_text("{")
        self.broken((self.DOCTOR, 1), (self.VERIFY, 1), (("config", "apply", "--project", "web", "--profile", "web-react@1"), 1))

    def test_its_overrides_are_damaged_or_unreadable(self):
        self.overrides("web").write_text("{")
        self.broken((self.VERIFY, 1), (("config", "apply", "--project", "web", "--profile", "web-react@1"), 1))
        self.overrides("web").chmod(0)
        self.broken((self.VERIFY, 2), (("config", "apply", "--project", "web", "--profile", "web-react@1"), 2))

    def test_its_artifacts_were_edited(self):
        (self.repo("web") / "AGENTS.md").write_text("mine\n")
        self.broken((self.VERIFY, 1), (("init", "--project", "web", *ROLLBACK, self.hashes["web"]), 1),
                    (("init", "--project", "web", *ROLLBACK, self.hashes["web"], "--keep-changed"), 0))

    def test_its_record_is_corrupt(self):
        """The Registry says that web is inconsistent, for web. Only what looks at every project stops for all."""
        with contextlib.closing(sqlite3.connect(self.db)) as c, c:
            c.execute("UPDATE projects SET record_json = '{' WHERE alias = 'web'")
        for alias in ("api", "tool"):
            with self.only(alias):
                self.assertEqual(self.json("doctor", "--project", alias)["status"], "ok")
                self.assertEqual(self.init(alias, "--verify")["onboarding"], "verified")
                self.assertEqual(self.init(alias, *ROLLBACK, self.hashes[alias])["action"], "rolled-back")
        with self.nothing():
            self.refused("projects", "show", "web", words=["'web' is inconsistent"])
            self.refused("projects", "list", words=["'web' is inconsistent"])
            other = self.w.repo("other", remote="https://github.com/synthetic/other.git", node_id="R_synth_other")
            self.refused("register", "--repo", str(other), "--name", "other", words=["'web' is inconsistent"])

    def test_a_configuration_history_that_is_corrupt_stops_configurations_not_states(self):
        """The policy documents ever used are facts of the host: without them no configuration can be judged, and nothing changes."""
        with contextlib.closing(sqlite3.connect(self.db)) as c, c:
            c.execute("DROP TRIGGER config_revisions_no_update")
            c.execute("UPDATE config_revisions SET inputs_json = '{' WHERE project_id = ?", (self.ids["web"],))
        with self.nothing():
            for alias in ("api", "tool"):
                self.refused("config", "apply", "--project", alias, "--profile", f"{STACKS[alias][0]}@1", words=["inconsistent"])
                self.refused("init", "--project", alias, "--verify", words=["inconsistent"])
        for alias in ("api", "tool"):
            with self.only(alias):
                self.assertEqual(self.json("doctor", "--project", alias)["status"], "ok")
                self.assertEqual(self.init(alias, *ROLLBACK, self.hashes[alias])["action"], "rolled-back")

    def test_a_new_global_policy_changes_nobody_until_their_own_command(self):
        """The policy in force is of the host. Applying it to web leaves the others with the one they have, and doctor says so for each."""
        path = self.own_policy() / "global.json"
        path.write_text(json.dumps({**json.loads(path.read_text()), "version": 2}))
        with self.only("web"):
            self.config("web")
        with self.only("api"):
            self.config("api")
            self.assertEqual(self.json("doctor", "--project", "api")["status"], "ok")
        with self.only("tool"):
            self.run_("doctor", "--project", "tool", rc=1)
        self.assertEqual([self.record(a)["lifecycle"] for a in STACKS], ["REGISTERED", "REGISTERED", "BLOCKED"])
        self.not_eligible()


if __name__ == "__main__":
    unittest.main()
