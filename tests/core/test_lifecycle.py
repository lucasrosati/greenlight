"""Lifecycle and onboarding are independent dimensions (ADR-0006, spec v1 §5): the spec, the contract and the core agree.

Nothing here makes a project eligible for tickets. The tests at the end say what a READY record that is valid against the
v1 contract does not prove, so that whoever chooses projects (B1) cannot rely on the contract alone.
"""
import contextlib
import copy
import json
import re
import sqlite3
import unittest

from greenlight_core import bootstrap, registry
from support import ROOT
from test_integrity import VALIDATOR, example
from test_onboarding import APPLY, HALFWAY, Base, Faults, forked

SPEC = (ROOT / "docs/spec/v1.md").read_text(encoding="utf-8")
SCHEMAS = ROOT / "schemas/v1"
LIFECYCLES = json.loads((SCHEMAS / "common.schema.json").read_text())["$defs"]["project_lifecycle"]["enum"]
ONBOARDING = json.loads((SCHEMAS / "project.schema.json").read_text())["properties"]["onboarding"]["properties"]["state"]["enum"]
OTHER, OWN = "https://github.com/synthetic/other.git", "https://github.com/synthetic/fixture-a.git"


def section(title):
    """The text of one heading of the spec, up to the next heading of the same level or above."""
    level = title.split(" ")[0]
    start = SPEC.index(f"\n{title}\n") + 1
    end = re.search(rf"^#{{1,{len(level)}}} ", SPEC[start + len(title):], re.M)
    return SPEC[start:start + len(title) + end.start()] if end else SPEC[start:]


def states(text):
    """The first column of the table in a section."""
    return re.findall(r"^\| `([A-Za-z]+)` \|", text, re.M)


class Spec(unittest.TestCase):
    def test_the_spec_explains_every_lifecycle_of_the_contract(self):
        lifecycle = section("### Lifecycle")
        self.assertIn("ONBOARDING", LIFECYCLES)  # the contract stays as it is
        self.assertEqual(states(lifecycle), [s for s in LIFECYCLES if s != "ONBOARDING"])
        self.assertIn("`ONBOARDING` is a value of the v1 contract that Greenlight never writes", " ".join(lifecycle.split()))

    def test_the_spec_explains_every_onboarding_state_of_the_contract(self):
        self.assertEqual(states(section("### Onboarding")), ONBOARDING)

    def test_the_spec_lists_what_eligibility_requires(self):
        text = section("### Eligibility for tickets")
        found = {int(n): " ".join(body.split()) for n, body in re.findall(r"^(\d)\. (.*?)(?=^\d\. |^- |\Z)", text, re.M | re.S)}
        required = {1: ("identity is not `provisional`", "checked now", "starts from a commit that GitHub, asked now, gives", "not from whatever the checkout holds"), 2: ("No apply and no rollback is unfinished",),
                    3: ("is `verified`, and the same verification passes when it is made again now, on the commit the work starts from",), 4: ("give now",),
                    5: ("`READY`", "`node_id`", "`effective_config_hash`", "`policy_hash`", "`onboarding.plan_hash`", "in force in the ledger now", "in that commit, exactly the content that the approved plan gives them",
                        "does not come back"),
                    6: ("not `BLOCKED`, `PAUSED` or `ARCHIVED`", "nothing that was checked differs"), 7: ("an error", "could not be checked", "not eligible")}
        self.assertEqual(set(found), set(required))
        for n, phrases in required.items():
            for phrase in phrases:
                self.assertIn(phrase, found[n], n)
        self.assertIn("All seven requirements hold, or the project is not eligible", " ".join(text.split()))
        self.assertIn("It is never stored", text)
        self.assertIn("one database transaction that finds the project's record and its approval at the revision that was evaluated", text)
        rule = " ".join(text.split())
        self.assertIn("If either changed meanwhile, also by a command that does not take the lock, such as `doctor`, there is no claim, and the evaluation starts again", rule)
        self.assertIn("have to give the hashes that were evaluated; if they do not, or cannot be read, there is no claim either", rule)

    def test_every_adr_is_in_the_index(self):
        index = (ROOT / "docs/adr/README.md").read_text(encoding="utf-8")
        for adr in (ROOT / "docs/adr").glob("0*.md"):
            self.assertIn(f"]({adr.name})", index)


class Independent(Base):
    def pair(self):
        rec = self.record()
        return rec["lifecycle"], rec["onboarding"]["state"]

    def reach(self, state):
        h = self.hash()
        if state == "planned":
            forked(self.w, ["init", "--project", "alpha", *APPLY, h], lambda argv: Faults.with_faults(Faults.kill, HALFWAY, argv))
        elif state != "none":
            self.do(h=h)
        if state == "verified":
            self.go("--verify")
        return h

    def block(self):
        self.w.git("remote", "set-url", "origin", OTHER, cwd=self.repo)
        self.assertEqual(self.doctor()[0], 1)
        self.w.git("remote", "set-url", "origin", OWN, cwd=self.repo)

    def separate(self):
        """In the whole history no revision moved both dimensions."""
        with contextlib.closing(sqlite3.connect(self.db)) as c:
            history = [json.loads(r) for r, in c.execute("SELECT record_json FROM project_revisions WHERE project_id = ? ORDER BY revision", (self.a,))]
        for before, after in zip(history, history[1:]):
            moved = before["lifecycle"] != after["lifecycle"], any(before["onboarding"][k] != after["onboarding"][k] for k in ("state", "plan_hash"))
            self.assertNotEqual(moved, (True, True), after["revision"])
        return history

    def test_every_onboarding_state_exists_under_both_lifecycles(self):
        for state in ONBOARDING:
            with self.subTest(state):
                self.doCleanups()
                self.setUp()
                self.reach(state)
                self.assertEqual(self.pair(), ("REGISTERED", state))
                self.block()
                self.assertEqual(self.pair(), ("BLOCKED", state))  # what doctor finds says nothing about the bootstrap
                self.separate()

    def test_the_bootstrap_never_moves_the_lifecycle(self):
        for blocked in (False, True):
            with self.subTest(blocked=blocked):
                self.doCleanups()
                self.setUp()
                h = self.reach("verified")
                lifecycle = "REGISTERED"
                if blocked:
                    self.block()
                    lifecycle = "BLOCKED"
                    self.assertIn("BLOCKED", self.go("--verify", rc=1).stderr)  # it looks at the block, and does not change it
                    self.assertEqual(self.pair(), ("BLOCKED", "applied"))
                self.undo(h)
                self.assertEqual(self.pair(), (lifecycle, "none"))
                self.assertEqual({r["lifecycle"] for r in self.separate()}, {"REGISTERED", lifecycle})

    def test_no_other_lifecycle_can_be_stored(self):
        store = registry.Store(self.db, VALIDATOR, create=False)
        self.addCleanup(store.close)
        with self.assertRaises(registry.LifecycleError):  # shown by `register --plan`, and the database alone would take it
            store.register({**store.get("alpha"), "lifecycle": "DISCOVERED"})
        with self.assertRaises(registry.LifecycleError):
            store.set_lifecycle("alpha", "DISCOVERED", [])
        with self.assertRaises(registry.LifecycleError):
            store.update("alpha", lambda r: r.update(lifecycle="DISCOVERED"), "forged")
        others = set(LIFECYCLES) - {"REGISTERED", "BLOCKED", "DISCOVERED"}
        self.assertEqual(others, {"ONBOARDING", "READY", "PAUSED", "ARCHIVED"})
        for value in others:
            with self.subTest(value):
                with self.assertRaises(registry.LifecycleError):
                    store.set_lifecycle("alpha", value, [])
                with self.assertRaises(registry.RegistryError):
                    store.update("alpha", lambda r, value=value: r.update(lifecycle=value), "forged")
                with contextlib.closing(sqlite3.connect(self.db)) as c, self.assertRaises(sqlite3.IntegrityError):
                    c.execute("UPDATE projects SET lifecycle = ?", (value,))
        self.assertEqual(self.pair(), ("REGISTERED", "none"))

    def test_a_provisional_project_is_registered_configured_and_onboarded_and_nothing_more(self):
        local = self.w.repo("local", remote=None)
        self.write({"go.mod": (self.repo / "go.mod").read_text()}, local)
        offline = {"SHIM_NODE_IDS": "{}"}  # there is nothing to ask GitHub
        pid = json.loads(self.w.run("register", "--repo", str(local), "--name", "local", "--json", check=True, **offline).stdout)["project_id"]
        self.w.run("config", "apply", "--project", "local", "--profile", "cli@1", check=True, **offline)
        h = self.hash(ref="local")
        self.do(h=h, ref="local", **offline)
        self.go("--verify", ref="local", **offline)
        self.w.run("doctor", "--project", "local", check=True, **offline)
        rec = self.record("local")
        self.assertEqual((rec["project_id"], rec["repo"]["provisional"], rec["repo"]["node_id"]), (pid, True, None))
        self.assertEqual((rec["lifecycle"], rec["onboarding"]["state"], rec["config"]["approved_hash"]), ("REGISTERED", "verified", None))
        self.go("--rollback", "--plan-hash", h, ref="local", **offline)


class VerifiedIsNotApproved(Base):
    def test_a_verification_can_pass_on_files_that_are_not_those_of_the_plan(self):
        """Why requirement 5 asks for the content of the approved plan, and not only for a verification that passes."""
        h = self.hash()
        self.do(h=h)
        approved = {f["path"]: f["after_sha256"] for f in self.status()["operations"][-1]["files"]}
        self.assertEqual({n: bootstrap.sha256((self.repo / n).read_bytes()) for n in approved}, approved)
        self.write({"Makefile": "test:\n"})  # a new command, and the block that belongs to it, written by hand
        agents = next(f for f in self.init()["plan"]["files"] if f["path"] == "AGENTS.md")
        self.write({"AGENTS.md": agents["text"]})
        self.assertEqual(self.go("--verify")["onboarding"], "verified")
        self.assertEqual(self.onboarding(), ("verified", h))  # the plan it says is the old one
        self.assertNotEqual(bootstrap.sha256((self.repo / "AGENTS.md").read_bytes()), approved["AGENTS.md"])

    def test_the_same_hashes_can_come_back(self):
        """Why an approval that ended does not return with them: only the operation is another one."""
        self.apply(check=True)
        h = self.hash()
        first = self.do(h=h)["operation_id"]
        before = self.record()
        self.undo(h)
        second = self.do(h=h)["operation_id"]
        after = self.record()
        for of in (lambda r: r["config"], lambda r: r["policy"]["policy_hash"], lambda r: r["onboarding"]["plan_hash"]):
            self.assertEqual(of(before), of(after))
        self.assertNotEqual(first, second)


class ContractIsNotEnough(unittest.TestCase):
    """The v1 contract is closed and stays as it is. It says what a READY record must look like, not that it is true now."""

    def ready(self, **changes):
        rec = example("project")
        rec["lifecycle"] = "READY"
        rec["onboarding"]["state"] = "verified"
        for path, value in changes.items():
            *parents, last = path.split("__")
            at = rec
            for p in parents:
                at = at[p]
            at[last] = value
        return VALIDATOR.errors("project", copy.deepcopy(rec))

    def test_what_it_refuses(self):
        self.assertEqual(self.ready(), [])
        for changes in ({"onboarding__state": "planned"}, {"onboarding__state": "applied"}, {"onboarding__state": "none"},
                        {"onboarding__doctor__status": "failing"}, {"onboarding__doctor__status": "unknown"}, {"config__approved_hash": None},
                        {"config__effective_config_hash": None}, {"policy__policy_hash": None}, {"blocked_reasons": ["x"]}):
            with self.subTest(changes):
                self.assertNotEqual(self.ready(**changes), [])

    def test_what_a_valid_record_does_not_prove(self):
        """Each of these is a valid READY record of v1. None of them proves the requirement: that needs evidence of now."""
        local = {"host": "local", "node_id": None, "owner": "local", "name": "x", "canonical_remote": "local/x", "provisional": True}
        for requirement, changes in {
            "1, a provisional identity": {"repo": local},
            "2 and 3, a verification without the plan it was of": {"onboarding__plan_hash": None},
            "3, evidence of long ago": {"onboarding__doctor__observed_at": "2000-01-01T00:00:00Z"},
            "3, evidence of no date": {"onboarding__doctor__observed_at": None},
            "5, an approval of nothing known": {"config__approved_hash": "sha256:" + "0" * 64},
        }.items():
            with self.subTest(requirement):
                self.assertEqual(self.ready(**changes), [])


del Base

if __name__ == "__main__":
    unittest.main()
