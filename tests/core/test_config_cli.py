"""bin/greenlight config apply/show/history and doctor's policy drift, end to end (P2, AC4-AC10)."""
import contextlib
import json
import random
import sqlite3
import subprocess
import threading
import unittest

from greenlight_core import policy, registry, schema
from support import ROOT, World
from test_policy import a_check

V = schema.Validator.from_dir(ROOT / "schemas" / "v1")


class Base(unittest.TestCase):
    def setUp(self):
        self.w = World()
        self.addCleanup(self.w.close)
        self.w.configure()
        self.w.quick = True
        self.db = self.w.ghome / "greenlight.db"
        self.a = self.register("a", "alpha")

    def register(self, x, alias):
        repo = self.w.repo(x, remote=f"https://github.com/synthetic/fixture-{x}.git", node_id=f"R_synth{x}")
        return json.loads(self.w.run("register", "--repo", str(repo), "--name", alias, "--json", check=True).stdout)["project_id"]

    def overrides_path(self, pid):
        return self.w.ghome / f"overrides-{pid}.json"

    def overrides(self, pid, _bound_to=None, **restrict):
        self.overrides_path(pid).write_text(json.dumps({"schema_version": 1, "project_id": _bound_to or pid, "restrict": restrict}))

    def apply(self, ref="alpha", profile="cli@1", *more, **kw):
        return self.w.run("config", "apply", "--project", ref, "--profile", profile, "--json", *more, **kw)

    def show(self, ref="alpha"):
        return json.loads(self.w.run("config", "show", "--project", ref, check=True).stdout)

    def record(self, ref="alpha"):
        return json.loads(self.w.run("projects", "show", ref, check=True).stdout)

    def doctor(self, ref="alpha"):
        p = self.w.run("doctor", "--project", ref, "--json")
        return p.returncode, json.loads(p.stdout)

    def sql(self, *statements):
        with contextlib.closing(sqlite3.connect(self.db)) as c, c:
            for s in statements:
                c.execute(*s) if isinstance(s, tuple) else c.execute(s)

    def tamper(self, *statements):
        """Write behind the CLI's back. Every command recreates the triggers, so they are dropped each time."""
        self.sql(*(f"DROP TRIGGER IF EXISTS {t}_revisions_no_{op}" for t in ("project", "config") for op in ("update", "delete")), *statements)

    def dump(self, pid):
        """Every row of one project, in every table."""
        with contextlib.closing(sqlite3.connect(self.db)) as c:
            return {t: c.execute(f"SELECT * FROM {t} WHERE project_id = ? ORDER BY revision", (pid,)).fetchall()
                    for t in ("projects", "project_revisions", "config_revisions")}

    def refused(self, p, *words):
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertNotIn("Traceback", p.stderr)
        for w in words:
            self.assertIn(w, p.stderr)


class Apply(Base):
    def test_whoever_configures_a_project_sees_its_checks(self):
        """C2: what a person approves with the configuration can be started later, so it is shown as it is. Nothing of it runs now."""
        unit = {"id": "unit", "adapter": "tests", "argv": ["sh", "-c", f"touch {self.w.tmp}/ran"], "cwd": "code", "timeout_s": 60}
        self.overrides(self.a, add_verification=[unit])
        p = self.w.run("config", "apply", "--project", "alpha", "--profile", "cli@1", "--plan", check=True)
        self.assertIn(f"\ncheck unit (tests, in code, 60 s): sh -c 'touch {self.w.tmp}/ran'\n", p.stdout)
        self.assertEqual((json.loads(self.apply(check=True).stdout)["verification"], self.show()["effective"]["verification"]), ([unit], [unit]))
        self.refused(self.apply(profile="generic@1"), "'unit' needs verify-local")
        self.overrides(self.a)
        self.refused(self.apply(), "verification drops or changes 'unit'")
        self.assertFalse((self.w.tmp / "ran").exists())

    def test_a_registered_project_starts_unconfigured(self):
        s = self.show()
        self.assertEqual((s["configured"], s["effective"], s["approved"]), (False, None, False))

    def test_apply_records_the_effective_configuration_and_grants_nothing(self):
        self.overrides(self.a, limits={"max_attempts": 2}, add_required_checks=[a_check("lint")])
        before = self.record()
        out = json.loads(self.apply(check=True).stdout)
        self.assertEqual(out["action"], "applied")
        rec = self.record()
        self.assertEqual(V.errors("project", rec), [])
        self.assertEqual((rec["lifecycle"], rec["config"]["approved_hash"]), ("REGISTERED", None))
        self.assertEqual(rec["revision"], before["revision"] + 1)
        self.assertEqual(rec["limits"]["max_attempts"], 2)
        self.assertEqual(rec["policy"]["required_checks"], [a_check("lint")])
        self.assertEqual((rec["merge"], rec["credentials"]), ({"mode": "human-only"}, {"worker": None, "gate": None}))
        self.assertEqual(rec["onboarding"]["doctor"], {"status": "unknown", "observed_at": None, "reasons": []})
        self.assertEqual(rec["onboarding"]["state"], "none")
        s = self.show()
        self.assertEqual((s["configured"], s["approved"]), (True, False))
        self.assertEqual(policy.digest(s["effective"]), rec["config"]["effective_config_hash"])
        self.assertEqual(s["policy_hash"], rec["policy"]["policy_hash"])
        for f in ("project_id", "alias", "repo", "checkout_root", "base_branch", "created_at"):
            self.assertEqual(rec[f], before[f])

    def test_applying_again_is_a_no_op(self):
        self.apply(check=True)
        before = self.dump(self.a)
        self.assertEqual(json.loads(self.apply(check=True).stdout)["action"], "unchanged")
        self.assertEqual(self.dump(self.a), before)

    def test_reordered_overrides_are_the_same_configuration(self):
        self.overrides(self.a, capabilities=["pr-open", "branch-push"])
        self.apply(check=True)
        self.overrides(self.a, capabilities=["branch-push", "pr-open"])
        self.assertEqual(json.loads(self.apply(check=True).stdout)["action"], "unchanged")

    def test_plan_writes_nothing(self):
        before = self.w.snapshot()
        self.overrides(self.a, limits={"max_attempts": 1})
        out = json.loads(self.apply("alpha", "cli@1", "--plan", check=True).stdout)
        self.assertEqual((out["action"], out["writes"]), ("apply", "none"))
        self.assertEqual(self.w.snapshot(), before)
        applied = json.loads(self.apply(check=True).stdout)
        self.assertEqual(applied["effective_config_hash"], out["effective_config_hash"])

    def test_plan_refuses_what_apply_refuses(self):
        self.overrides(self.a, capabilities=["ios-simulator"])
        before = self.w.snapshot()
        self.refused(self.apply("alpha", "cli@1", "--plan"), "capabilities")
        self.refused(self.apply(), "capabilities")
        self.assertEqual(self.w.snapshot(), before)

    def test_plan_without_a_database_creates_nothing(self):
        w = World()
        self.addCleanup(w.close)
        w.configure()
        for more in ([], ["--plan"]):
            self.refused(w.run("config", "apply", "--project", "x", "--profile", "cli@1", *more), "no project")
        self.assertEqual(w.db_files(), [])

    def test_a_database_from_p1_is_used_as_it_is(self):
        self.sql("DROP TABLE config_revisions")
        before = self.w.snapshot()
        self.assertEqual(json.loads(self.apply("alpha", "cli@1", "--plan", check=True).stdout)["action"], "apply")
        self.assertEqual(self.w.snapshot(), before)  # not even the new table
        self.assertEqual(self.record()["revision"], 1)
        self.assertEqual(self.doctor()[0], 0)
        self.assertEqual(json.loads(self.apply(check=True).stdout)["action"], "applied")

    def test_invalid_requests(self):
        for profile in ("cli", "cli@0", "cli@x", "../cli@1", "cli@1\n", "cli@٣"):
            with self.subTest(profile):
                self.assertEqual(self.apply("alpha", profile).returncode, 2)
        self.refused(self.apply("alpha", "cli@7"), "cli")
        self.refused(self.apply("alpha", "nope@1"), "nope")
        self.refused(self.apply("nobody"), "nobody")
        self.refused(self.apply("github.com/synthetic/fixture-a"))
        self.assertFalse(self.show()["configured"])


class OverridesFile(Base):
    def test_overrides_bound_to_another_project_are_refused(self):
        b = self.register("b", "beta")
        self.overrides(self.a, _bound_to=b)
        self.refused(self.apply(), "project_id")
        self.assertFalse(self.show()["configured"])

    def test_unsafe_files_are_refused(self):
        target = self.w.root / "a" / "overrides.json"
        target.write_text(json.dumps({"schema_version": 1, "project_id": self.a, "restrict": {}}))
        f = self.overrides_path(self.a)
        for link in (f.symlink_to, f.hardlink_to):
            link(target)
            p = self.apply()
            self.assertEqual(p.returncode, 2, p.stderr)
            f.unlink()
        f.symlink_to(self.w.tmp / "dangling")  # a broken link is not "no overrides"
        self.assertEqual(self.apply().returncode, 2)
        self.assertFalse(self.show()["configured"])

    def test_nothing_in_the_repository_or_the_environment_is_read(self):
        doc = json.dumps({"schema_version": 1, "project_id": self.a, "restrict": {"limits": {"max_attempts": 1}}})
        for name in (f"overrides-{self.a}.json", "greenlight.json", "policy.json", ".greenlight.json"):
            (self.w.root / "a" / name).write_text(doc)
        self.apply(check=True, cwd=self.w.root / "a", MAX_ATTEMPTS="1", TASK_TIMEOUT_S="60", GREENLIGHT_POLICY=str(self.w.root / "a"))
        self.assertEqual(self.record()["limits"]["max_attempts"], 3)

    def test_invalid_overrides_write_nothing(self):
        before = self.w.snapshot()
        for text in ("{", "[]", '{"schema_version": 1}'):
            self.overrides_path(self.a).write_text(text)
            self.refused(self.apply(), "overrides")
        for restrict in ({"merge": {"mode": "shadow"}}, {"limits": {"max_attempts": 4}}, {"credentials": {"worker": "ref:x"}}):
            self.overrides(self.a, **restrict)
            self.refused(self.apply())
        self.assertEqual(self.w.snapshot(), before)


class Revisions(Base):
    def test_history_keeps_every_revision_with_its_inputs(self):
        self.apply(check=True)
        self.w.run("doctor", "--project", "alpha", check=True)
        self.overrides(self.a, limits={"max_attempts": 1})
        self.apply(check=True)
        h = json.loads(self.w.run("config", "history", "--project", "alpha", check=True).stdout)
        self.assertEqual([x["revision"] for x in h], [2, 4])
        self.assertEqual([x["overrides"] for x in h], [None, {"schema_version": 1, "project_id": self.a, "restrict": {"limits": {"max_attempts": 1}}}])
        self.assertEqual(len({x["effective_config_hash"] for x in h}), 2)
        self.assertTrue(all(x["actor"] and x["recorded_at"] for x in h))

    def test_a_less_restrictive_revision_is_refused(self):
        tight = {"capabilities": ["pr-open"], "limits": {"max_attempts": 1, "task_timeout_s": 60}, "add_required_checks": [a_check("lint")]}
        self.overrides(self.a, **tight)
        self.apply(check=True)
        before = self.dump(self.a)
        for change, word in (({"capabilities": ["pr-open", "branch-push"]}, "capabilities"), ({"limits": {"max_attempts": 2, "task_timeout_s": 60}}, "max_attempts"),
                             ({"limits": {"max_attempts": 1, "task_timeout_s": 61}}, "task_timeout_s"), ({"add_required_checks": []}, "required_checks"),
                             ({"add_required_checks": [a_check("lint", app="x")]}, "required_checks")):
            with self.subTest(word):
                self.overrides(self.a, **{**tight, **change})
                self.refused(self.apply(), word, "human approval")
        self.overrides_path(self.a).unlink()  # losing the file is not a way to drop the restrictions
        self.refused(self.apply(), "human approval")
        self.assertEqual(self.dump(self.a), before)

    def test_property_no_sequence_of_operations_ever_loosens_a_project(self):
        """Random applies and doctor results on two projects, judged only by comparing stored records."""
        rnd = random.Random(16)
        ids_ = {"alpha": self.a, "beta": self.register("b", "beta")}
        s = registry.Store(self.db, V)
        self.addCleanup(s.close)
        profiles = [policy.read(V, ROOT / "policy", n, 1) for n in ("cli", "web-react", "generic")]
        caps = profiles[0]["global"]["capabilities"]
        done = {"apply": 0, "unchanged": 0, "refused": 0}
        for _ in range(400):
            ref, other = rnd.sample(sorted(ids_), 2)
            before, neighbour = s.get(ref), s.get(other)
            if rnd.random() < .1:
                s.record_doctor(before, [])
                continue
            restrict = {"capabilities": rnd.sample(caps, rnd.randint(2, len(caps)))} if rnd.random() < .5 else {}
            restrict["limits"] = {"max_attempts": rnd.randint(1, 3), "task_timeout_s": rnd.choice([600, 1800, 3600, 3600, 7200])}
            restrict["add_required_checks"] = [a_check(n, app=rnd.choice("aaab")) for n in rnd.sample(["x", "y"], rnd.randint(0, 2))]
            profile = rnd.choice(profiles)
            if rnd.random() < .5:  # half of the time, a small step from the current state (sometimes the wrong way)
                now, profile = before, profiles[0]
                restrict = {"capabilities": [c for c in now["policy"]["capabilities"] or caps[:3] if c in caps[:3] and rnd.random() < .97],
                            "limits": {**{k: now["limits"][k] for k in ("max_attempts", "task_timeout_s")},
                                       "task_timeout_s": now["limits"]["task_timeout_s"] - rnd.randint(-5, 20)},
                            "add_required_checks": now["policy"]["required_checks"]}
            overrides = policy.parse(V, "overrides", json.dumps({"schema_version": 1, "project_id": ids_[ref], "restrict": restrict}).encode())
            try:
                done[s.apply_config(ref, profile, overrides)[0]] += 1
            except (policy.PolicyError, registry.RegistryError):
                done["refused"] += 1
                self.assertEqual(s.get(ref), before)
            now = s.get(ref)
            self.assertEqual(s.get(other), neighbour)
            if before["config"]["effective_config_hash"]:
                self.assertLessEqual(set(now["policy"]["capabilities"]), set(before["policy"]["capabilities"]))
                self.assertTrue(all(c in now["policy"]["required_checks"] for c in before["policy"]["required_checks"]))
                self.assertTrue(all(now["limits"][k] <= before["limits"][k] for k in before["limits"]))
            self.assertEqual((now["lifecycle"], now["merge"], now["config"]["approved_hash"], now["credentials"], now["agents"]),
                             ("REGISTERED", {"mode": "human-only"}, None, {"worker": None, "gate": None}, before["agents"]))
        self.assertGreater(done["apply"], 40, done)
        self.assertGreater(done["refused"], 50, done)

    def test_racing_applies_leave_one_revision(self):
        cmd = [str(self.w.cli), "config", "apply", "--project", "alpha", "--profile", "cli@1", "--json"]
        ps = [subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=self.w.env()) for _ in range(6)]
        outs = [(p.communicate(timeout=60), p.returncode) for p in ps]
        self.assertTrue(all(rc == 0 for _, rc in outs), outs)
        self.assertEqual(sorted(json.loads(o[0])["action"] for o, _ in outs), ["applied"] + ["unchanged"] * 5)
        self.assertEqual(self.record()["revision"], 2)

    def test_the_current_configuration_is_read_inside_the_transaction(self):
        """A tighter revision committed while another apply waits must still be seen by it."""
        loose = policy.read(V, ROOT / "policy", "cli", 1)
        tight = {"schema_version": 1, "project_id": self.a, "restrict": {"limits": {"max_attempts": 1}}}
        first = registry.Store(self.db, V)
        self.addCleanup(first.close)
        result = []

        def second():
            s = registry.Store(self.db, V)  # before the other transaction starts: opening also waits for it
            opened.set()
            try:
                go.wait(10)
                result.append(s.apply_config("alpha", loose, None))
            except registry.RegistryError as e:
                result.append(e)
            finally:
                s.close()
        opened, go = threading.Event(), threading.Event()
        t = threading.Thread(target=second)
        t.start()
        self.assertTrue(opened.wait(10))
        with first.tx():
            action, rec, inputs = registry.next_config(first.db, V, "alpha", loose, tight)
            first._write_config(rec, inputs)
            go.set()
            t.join(0.5)
            self.assertEqual(result, [])
        t.join(30)
        self.assertIsInstance(result[0], registry.RegistryError)
        self.assertIn("less restrictive", str(result[0]))  # it saw the new revision, not a stale one
        self.assertEqual(self.record()["limits"]["max_attempts"], 1)


class Lifecycle(Base):
    """AC8."""

    def test_apply_keeps_a_blocked_project_blocked(self):
        self.w.git("remote", "set-url", "origin", "https://github.com/synthetic/else.git", cwd=self.w.root / "a")
        self.assertEqual(self.doctor()[0], 1)
        reasons = self.record()["blocked_reasons"]
        self.w.git("remote", "set-url", "origin", "https://github.com/synthetic/fixture-a.git", cwd=self.w.root / "a")
        self.apply(check=True)
        rec = self.record()
        self.assertEqual((rec["lifecycle"], rec["blocked_reasons"]), ("BLOCKED", reasons))
        self.assertEqual(self.doctor()[0], 1)
        self.assertEqual(self.record()["lifecycle"], "BLOCKED")

    def test_policy_fields_change_only_through_apply(self):
        self.apply(check=True)
        s = registry.Store(self.db, V)
        self.addCleanup(s.close)
        h = "sha256:" + "a" * 64
        changes = {
            "approved": lambda r: r["config"].update(approved_hash=h), "hash": lambda r: r["config"].update(effective_config_hash=h),
            "profile": lambda r: r["config"]["profile"].update(name="mobile"), "policy": lambda r: r["policy"].update(policy_hash=h),
            "caps": lambda r: r["policy"].update(capabilities=["playwright"]), "checks": lambda r: r["policy"].update(required_checks=[a_check("x")]),
            "limits": lambda r: r["limits"].update(max_attempts=1), "float": lambda r: r["limits"].update(max_attempts=3.0), "budget": lambda r: r["limits"].update(budget={}),
            "merge": lambda r: r["merge"].update(mode="shadow"), "credentials": lambda r: r["credentials"].update(worker="ref:x"),
            "agents": lambda r: r["agents"].update(reviewer="claude"), "base": lambda r: r.update(base_branch="x"),
        }
        before = self.dump(self.a)
        for name, mutate in changes.items():
            with self.subTest(name), self.assertRaises(registry.ImmutableField):
                s.update("alpha", mutate, "test")
        self.assertEqual(self.dump(self.a), before)

    def test_register_accepts_only_an_unconfigured_record(self):
        s = registry.Store(self.db, V)
        self.addCleanup(s.close)
        rec = {**self.record(), "project_id": "prj_01jfsynthfxtre0000000000ab", "alias": "forged", "checkout_root": "/x",
               "repo": {**self.record()["repo"], "node_id": "R_f", "name": "f", "canonical_remote": "github.com/synthetic/f"}}
        rec["policy"] = {**rec["policy"], "capabilities": ["branch-push"]}
        with self.assertRaises(registry.RegistryError):
            s.register(rec)
        self.assertEqual(len(s.list()), 1)

    def test_a_doctor_result_never_lands_on_a_newer_configuration(self):
        """doctor checked revision N; a configuration applied meanwhile was not checked."""
        self.apply(check=True)
        s = registry.Store(self.db, V)
        self.addCleanup(s.close)
        old = s.get("alpha")
        self.overrides(self.a, limits={"max_attempts": 1})
        self.apply(check=True)
        with self.assertRaises(registry.RegistryError):
            s.record_doctor(old, [])
        self.assertEqual(self.record()["onboarding"]["doctor"]["status"], "unknown")
        old = s.get("alpha")
        self.overrides(self.a, limits={"max_attempts": 1}, add_required_checks=[])  # other inputs, same hashes
        self.assertEqual(json.loads(self.apply(check=True).stdout)["effective_config_hash"], old["config"]["effective_config_hash"])
        with self.assertRaises(registry.RegistryError):
            s.record_doctor(old, ["late"])
        self.assertEqual(self.record()["lifecycle"], "REGISTERED")


class Drift(Base):
    """AC5, AC7: the policy in force is not the one recorded."""

    def setUp(self):
        super().setUp()
        self.copy = self.w.own_checkout()

    def edit(self, rel, change):
        f = self.copy / "policy" / rel
        doc = json.loads(f.read_text())
        change(doc)
        f.write_text(json.dumps(doc))

    def assert_blocked(self, *words):
        rc, out = self.doctor()
        self.assertEqual((rc, out["lifecycle"]), (1, "BLOCKED"), out)
        for w in words:
            self.assertIn(w, " ".join(out["reasons"]))
        self.assertEqual(self.record()["blocked_reasons"], out["reasons"])

    def test_no_drift(self):
        self.apply(check=True)
        self.assertEqual(self.doctor()[0], 0)
        self.assertEqual(self.record()["lifecycle"], "REGISTERED")

    def test_formatting_is_not_drift(self):
        self.apply(check=True)
        self.edit("global.json", lambda d: d["capabilities"].reverse())
        self.assertEqual(self.doctor()[0], 0)

    def test_profile_edited_without_a_new_version(self):
        self.apply(check=True)
        self.edit("profiles/cli.v1.json", lambda d: d["restrict"].update(capabilities=["pr-open"]))
        self.refused(self.apply(), "version")
        self.assert_blocked("profile")

    def test_global_policy_edited_without_a_new_version(self):
        self.apply(check=True)
        self.edit("global.json", lambda d: d["limits"].update(max_attempts=2))
        self.refused(self.apply(), "version")
        self.refused(self.apply("alpha", "cli@1", "--plan"), "version")
        self.assert_blocked("global")

    def test_an_edited_document_is_refused_for_every_other_project_too(self):
        self.apply(check=True)
        self.register("b", "beta")
        self.edit("global.json", lambda d: d["limits"].update(max_attempts=2))
        self.refused(self.apply("beta", "mobile@1"), "version")

    def test_every_document_ever_applied_is_remembered_not_only_the_latest(self):
        self.apply(check=True)
        for x, alias in (("b", "beta"), ("c", "gamma")):
            self.register(x, alias)
        self.apply("beta", "mobile@1", check=True)
        self.edit("profiles/cli.v1.json", lambda d: d["restrict"].update(capabilities=["pr-open"]))
        self.refused(self.apply("gamma"), "cli", "version")

    def test_missing_or_invalid_policy_blocks(self):
        for i, damage in enumerate((lambda: (self.copy / "policy" / "profiles" / "cli.v1.json").unlink(),
                                    lambda: (self.copy / "policy" / "global.json").write_text("{"))):
            alias = f"extra-{i}"
            self.register(f"x{i}", alias)
            self.apply(alias, "cli@1" if i == 0 else "mobile@1", check=True)
            damage()
            rc, out = self.doctor(alias)
            self.assertEqual((rc, out["lifecycle"]), (1, "BLOCKED"))

    def test_a_new_global_version_is_drift_until_applied(self):
        self.apply(check=True)
        self.register("b", "beta")
        self.apply("beta", "cli@1", check=True)
        self.edit("global.json", lambda d: (d.update(version=2), d["limits"].update(max_attempts=2)))
        self.assertEqual(json.loads(self.apply(check=True).stdout)["action"], "applied")
        self.assertEqual(self.record()["limits"]["max_attempts"], 2)
        self.assertEqual(self.doctor()[0], 0)
        rc, out = self.doctor("beta")
        self.assertEqual((rc, out["lifecycle"]), (1, "BLOCKED"))
        self.assertIn("version 1", " ".join(out["reasons"]))

    def test_a_looser_new_version_does_not_loosen_a_project(self):
        self.edit("global.json", lambda d: d["limits"].update(max_attempts=2))
        self.apply(check=True)
        self.edit("global.json", lambda d: (d.update(version=2), d["limits"].update(max_attempts=3)))
        self.refused(self.apply(), "max_attempts", "human approval")
        self.overrides(self.a, limits={"max_attempts": 2})
        self.apply(check=True)

    def test_rollback_of_the_global_version_is_refused_even_for_a_new_project(self):
        self.edit("global.json", lambda d: d.update(version=2))
        self.apply(check=True)
        self.edit("global.json", lambda d: d.update(version=1))
        self.register("b", "beta")
        self.refused(self.apply("beta"), "version 2")
        self.refused(self.apply("beta", "cli@1", "--plan"), "version 2")
        self.assert_blocked("global")

    def test_an_unconfigured_project_has_no_policy_drift(self):
        (self.copy / "policy" / "global.json").write_text("{")
        self.assertEqual(self.doctor()[0], 0)


class Tampering(Base):
    """AC5: rows changed behind the CLI are never returned."""

    def setUp(self):
        super().setUp()
        self.overrides(self.a, limits={"max_attempts": 1})
        self.apply(check=True)

    def forge(self, change):
        """Rewrite record and history together, consistently, as a P1-only check would accept."""
        rec = self.record()
        change(rec)
        text = registry.strictjson.dumps(rec)
        self.tamper(("UPDATE projects SET record_json = ?", (text,)),
                 ("UPDATE project_revisions SET record_json = ? WHERE revision = ?", (text, rec["revision"])))

    def assert_inconsistent(self):
        for args in (["projects", "show", "alpha"], ["projects", "list"], ["config", "show", "--project", "alpha"],
                     ["config", "history", "--project", "alpha"], ["doctor", "--project", "alpha"],
                     ["config", "apply", "--project", "alpha", "--profile", "cli@1"], ["config", "apply", "--project", "alpha", "--profile", "cli@1", "--plan"]):
            with self.subTest(args):
                self.refused(self.w.run(*args), "inconsistent")

    def test_policy_fields_of_the_record(self):
        original = self.record()
        for change in (lambda r: r["limits"].update(max_attempts=3), lambda r: r["limits"].update(max_attempts=1.0), lambda r: r["policy"].update(capabilities=["playwright"]),
                       lambda r: r["config"].update(approved_hash="sha256:" + "a" * 64), lambda r: r["config"].update(approved_hash=r["config"]["effective_config_hash"]),
                       lambda r: r["merge"].update(mode="shadow"), lambda r: r["credentials"].update(worker="ref:x"),
                       lambda r: r["config"].update(effective_config_hash=None), lambda r: r["policy"].update(policy_hash="sha256:" + "b" * 64),
                       lambda r: r.update(base_branch="evil"), lambda r: r["limits"].update(budget={}), lambda r: r["agents"].update(reviewer="claude")):
            self.forge(change)
            self.refused(self.w.run("projects", "show", "alpha"), "inconsistent")
            text = registry.strictjson.dumps(original)
            self.tamper(("UPDATE projects SET record_json = ?", (text,)), ("UPDATE project_revisions SET record_json = ? WHERE revision = 2", (text,)))
            self.record()

    def test_record_forged_back_to_unconfigured(self):
        self.forge(lambda r: r.update(policy.unconfigured()))
        self.assert_inconsistent()

    def test_unconfigured_project_with_forged_capabilities(self):
        self.tamper("DELETE FROM config_revisions")
        self.assert_inconsistent()

    def test_stored_inputs(self):
        with contextlib.closing(sqlite3.connect(self.db)) as c:
            inputs = json.loads(c.execute("SELECT inputs_json FROM config_revisions").fetchone()[0])
        looser = json.loads(json.dumps(inputs))
        looser["overrides"]["restrict"]["limits"]["max_attempts"] = 3
        wider = json.loads(json.dumps(inputs))
        wider["overrides"]["restrict"]["limits"]["max_attempts"] = 99
        for bad in (json.dumps(looser), json.dumps(wider), "{", "null", "{}", json.dumps({**inputs, "extra": 1}), json.dumps({**inputs, "profile": None})):
            with self.subTest(bad[:40]):
                self.tamper(("UPDATE config_revisions SET inputs_json = ?", (bad,)))
                self.assert_inconsistent()

    def test_configuration_newer_than_the_record(self):
        self.sql("PRAGMA foreign_keys = OFF", "INSERT INTO config_revisions SELECT project_id, 9, inputs_json FROM config_revisions")
        self.assert_inconsistent()

    def test_an_older_history_entry(self):
        self.overrides(self.a, limits={"max_attempts": 1, "task_timeout_s": 60})
        self.apply(check=True)
        self.tamper("UPDATE config_revisions SET inputs_json = (SELECT inputs_json FROM config_revisions WHERE revision = 3) WHERE revision = 2")
        self.refused(self.w.run("config", "history", "--project", "alpha"), "inconsistent")

    def test_history_with_a_missing_entry_is_refused(self):
        self.overrides(self.a, limits={"max_attempts": 1, "task_timeout_s": 60})
        self.apply(check=True)
        self.tamper("DELETE FROM config_revisions WHERE revision = 2")
        self.refused(self.w.run("config", "history", "--project", "alpha"), "inconsistent", "2")

    def test_history_is_append_only(self):
        for s in ("UPDATE config_revisions SET inputs_json = '{}'", "DELETE FROM config_revisions",
                  "INSERT OR REPLACE INTO config_revisions SELECT project_id, revision, '{}' FROM config_revisions",
                  "INSERT OR REPLACE INTO config_revisions (rowid, project_id, revision, inputs_json) SELECT rowid, project_id, 9, inputs_json FROM config_revisions",
                  "INSERT OR REPLACE INTO project_revisions (rowid, project_id, revision, record_json, actor, reason, recorded_at) "
                  "SELECT rowid, project_id, 9, record_json, actor, reason, recorded_at FROM project_revisions",
                  "INSERT OR REPLACE INTO project_revisions SELECT project_id, revision, '{}', actor, reason, recorded_at FROM project_revisions"):
            with self.assertRaises(sqlite3.IntegrityError):
                self.sql(s)


class Isolation(Base):
    """AC9: one project's configuration never touches another's."""

    def setUp(self):
        super().setUp()
        self.copy = self.w.own_checkout()
        self.b = self.register("b", "beta")

    def test_every_operation_on_a_leaves_b_byte_identical(self):
        self.overrides(self.b, limits={"max_attempts": 2})
        self.apply("beta", "mobile@1", check=True)
        before = self.dump(self.b)
        self.overrides(self.a, capabilities=[], limits={"max_attempts": 1}, add_required_checks=[a_check("only-a")])
        self.apply(check=True)
        self.overrides(self.a, capabilities=[], limits={"max_attempts": 1, "task_timeout_s": 60}, add_required_checks=[a_check("only-a")])
        self.apply(check=True)
        self.overrides(self.a, merge={"mode": "auto"})
        self.refused(self.apply())
        (self.copy / "policy" / "profiles" / "cli.v1.json").unlink()  # drift of A's profile only
        self.assertEqual(self.doctor()[1]["lifecycle"], "BLOCKED")
        self.assertEqual(self.dump(self.b), before)
        self.assertEqual(self.doctor("beta")[0], 0)
        rec = self.record("beta")
        self.assertEqual((rec["limits"]["max_attempts"], rec["policy"]["required_checks"]), (2, []))
        self.assertIn("ios-simulator", rec["policy"]["capabilities"])

    def test_the_same_configuration_has_a_different_hash_per_project(self):
        a, b = (json.loads(self.apply(x, "cli@1", check=True).stdout) for x in ("alpha", "beta"))
        self.assertEqual(a["policy_hash"], b["policy_hash"])
        self.assertNotEqual(a["effective_config_hash"], b["effective_config_hash"])

    def test_a_configuration_copied_from_another_project_is_inconsistent(self):
        self.overrides(self.b, limits={"max_attempts": 1})
        for x in ("alpha", "beta"):
            self.apply(x, "cli@1", check=True)
        self.tamper(("UPDATE config_revisions SET inputs_json = (SELECT inputs_json FROM config_revisions WHERE project_id = ?) WHERE project_id = ?", (self.b, self.a)))
        self.refused(self.w.run("projects", "show", "alpha"), "inconsistent")
        self.record("beta")

    def test_history_never_shows_another_projects_record(self):
        for x in ("alpha", "beta"):
            self.apply(x, "cli@1", check=True)
        self.w.run("doctor", "--project", "beta", check=True)  # revision 2 is now only history
        self.tamper(("UPDATE project_revisions SET record_json = (SELECT record_json FROM project_revisions WHERE project_id = ? AND revision = 2) "
                     "WHERE project_id = ? AND revision = 2", (self.a, self.b)))
        self.refused(self.w.run("config", "history", "--project", "beta"), "inconsistent")

    def test_a_malformed_row_of_a_neighbour_is_a_refusal_not_a_crash(self):
        self.apply("beta", "cli@1", check=True)
        with contextlib.closing(sqlite3.connect(self.db)) as c:
            zero = json.loads(c.execute("SELECT inputs_json FROM config_revisions").fetchone()[0])
        zero["global"]["version"] = 0  # would otherwise hide the version already used from the rollback check
        for bad in ("{", "null", "{}", '{"global": 1, "profile": 1}', json.dumps(zero)):
            self.tamper(("UPDATE config_revisions SET inputs_json = ?", (bad,)))
            for more in ([], ["--plan"]):
                self.refused(self.apply("alpha", "cli@1", *more), "inconsistent")

    def test_overrides_without_a_file_are_not_taken_from_a_neighbour(self):
        self.overrides(self.b, limits={"max_attempts": 1})
        self.apply(check=True)
        self.assertEqual(self.record()["limits"]["max_attempts"], 3)
        self.assertIsNone(self.show()["overrides"])


if __name__ == "__main__":
    unittest.main()
