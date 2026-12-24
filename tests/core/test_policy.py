"""Policy layering and hashes, without a database (P2, AC1-AC5): restrict-only, canonical, fail-closed."""
import copy
import hashlib
import json
import pathlib
import random
import tempfile
import unittest

from greenlight_core import policy, schema
from support import ROOT

V = schema.Validator.from_dir(ROOT / "schemas" / "v1")
POLICY = ROOT / "policy"
PID = "prj_01jfsynthfxtre0000000000ab"
PID2 = "prj_01jfsynthfxtre0000000000cd"
PROFILES = ("web-react", "backend-api", "ai-agent", "cli", "mobile", "generic")
CAPS = V.schemas["project"]["properties"]["policy"]["properties"]["capabilities"]["items"]["enum"]


def a_check(name, path=".github/workflows/ci.yml", app="github-actions"):
    return {"name": name, "source": {"app_slug": app, "workflow_path": path, "workflow_from": "base"}}


def global_doc(**kw):
    return {"schema_version": 1, "version": 1, "capabilities": ["branch-push", "pr-open", "verify-local"],
            "required_checks": [a_check("lint")], "agents": {"implementer": "claude", "reviewer": "codex"},
            "limits": {"max_concurrent_implementations": 1, "max_attempts": 3, "task_timeout_s": 3600},
            "merge": {"mode": "human-only"}, **kw}


def profile_doc(**restrict):
    return {"schema_version": 1, "name": "cli", "version": 1, "restrict": restrict}


def overrides_doc(pid=PID, **restrict):
    return {"schema_version": 1, "project_id": pid, "restrict": restrict}


def raw(doc):
    return json.dumps(doc).encode()


def resolve(g=None, p=None, o=None, pid=PID, base="main"):
    inputs = {"global": policy.parse(V, "global", raw(g or global_doc())),
              "profile": policy.parse(V, "profile", raw(p or profile_doc())),
              "overrides": None if o is None else policy.parse(V, "overrides", raw(o))}
    return policy.resolve(V, inputs, pid, base)


class Layers(unittest.TestCase):
    def refused(self, *words, **kw):
        with self.assertRaises(policy.PolicyError) as c:
            resolve(**kw)
        for w in words:
            self.assertIn(w, str(c.exception))

    def test_no_restriction_inherits_everything(self):
        e = resolve()
        self.assertEqual(e.doc["capabilities"], ["branch-push", "pr-open", "verify-local"])
        self.assertEqual(e.doc["limits"], global_doc()["limits"])
        self.assertEqual(e.doc["required_checks"], [a_check("lint")])
        self.assertEqual(e.doc["merge"], {"mode": "human-only"})
        self.assertEqual(e.doc["agents"], {"implementer": "claude", "reviewer": "codex"})

    def test_each_layer_can_tighten(self):
        e = resolve(p=profile_doc(capabilities=["branch-push", "pr-open"], limits={"max_attempts": 2}),
                    o=overrides_doc(capabilities=["branch-push"], limits={"max_attempts": 1, "task_timeout_s": 60},
                                    add_required_checks=[a_check("test")]))
        self.assertEqual(e.doc["capabilities"], ["branch-push"])
        self.assertEqual(e.doc["limits"], {"max_concurrent_implementations": 1, "max_attempts": 1, "task_timeout_s": 60})
        self.assertEqual([c["name"] for c in e.doc["required_checks"]], ["lint", "test"])

    def test_an_empty_list_of_capabilities_is_the_tightest_not_unlimited(self):
        self.assertEqual(resolve(o=overrides_doc(capabilities=[])).doc["capabilities"], [])

    def test_equal_limits_are_allowed(self):
        e = resolve(o=overrides_doc(limits={"max_attempts": 3, "task_timeout_s": 3600}))
        self.assertEqual(e.doc["limits"], global_doc()["limits"])

    def test_capability_outside_the_layer_above_is_refused(self):
        self.refused("capabilities", "playwright", o=overrides_doc(capabilities=["playwright"]))
        self.refused("capabilities", p=profile_doc(capabilities=["playwright"]))
        # allowed by the global policy, but the profile between them removed it
        self.refused("verify-local", p=profile_doc(capabilities=["pr-open"]), o=overrides_doc(capabilities=["verify-local"]))

    def test_limits_cannot_grow(self):
        self.refused("max_attempts", p=profile_doc(limits={"max_attempts": 2}), o=overrides_doc(limits={"max_attempts": 3}))
        self.refused("task_timeout_s", o=overrides_doc(limits={"task_timeout_s": 3601}))
        self.refused("task_timeout_s", p=profile_doc(limits={"task_timeout_s": 3601}))

    def test_a_budget_can_only_get_tighter(self):
        """#45: for each provider, scope and measure on its own. Nothing said is no limit, so what the layer above said has to be said again, or left out as a whole."""
        above = {"claude": {"attempt": {"cents": 100}, "ticket": {"cents": 300, "tokens": 1000}}}
        given = lambda b: {"p": profile_doc(limits={"budget": above}), "o": overrides_doc(limits={"budget": b})}  # noqa: E731
        self.assertNotIn("budget", resolve().doc["limits"])
        self.assertEqual(resolve(p=profile_doc(limits={"budget": above}), o=overrides_doc(limits={"max_attempts": 1})).doc["limits"]["budget"], above)
        tighter = {"claude": {"attempt": {"cents": 99, "tokens": 5}, "ticket": {"cents": 300, "tokens": 1000}, "run": {"tokens": 7}}, "codex": {"run": {"tokens": 1}}}
        e = resolve(**given(tighter))
        self.assertEqual(e.doc["limits"]["budget"], tighter)
        self.assertEqual(policy.record_fields(e)["limits"]["budget"], tighter)
        self.assertNotEqual(e.config_hash, resolve(**given(above)).config_hash)
        for what, b in (("attempt.cents grows from 100 to 101", {"claude": {**above["claude"], "attempt": {"cents": 101}}}), ("ticket.tokens grows from 1000 to no limit", {"claude": {**above["claude"], "ticket": {"cents": 1}}}),
                        ("attempt.cents", {"claude": {"ticket": above["claude"]["ticket"]}}), ("ticket.cents", {"codex": above["claude"]}), ("claude.ticket.cents", {})):
            with self.subTest(what):
                self.refused("limits.budget.claude", what, **given(b))
                self.assertTrue(policy.relaxations(resolve(**given(above)).doc, {**resolve().doc, "limits": {**resolve().doc["limits"], "budget": b}}))
        self.assertEqual(policy.relaxations(resolve().doc, e.doc), [])
        self.assertEqual(len(policy.relaxations(e.doc, resolve().doc)), 6)

    def test_a_check_cannot_be_redefined(self):
        for other in (a_check("lint", path=".github/workflows/other.yml"), a_check("lint", app="someone-else")):
            self.refused("lint", "source", o=overrides_doc(add_required_checks=[other]))
        self.refused("lint", "source", g=global_doc(required_checks=[a_check("lint"), a_check("lint", app="x")]))

    def test_a_check_name_cannot_forge_lines_in_a_message(self):
        name = "lint\nrefused: nothing\x1b[2J"
        tight = resolve(o=overrides_doc(add_required_checks=[a_check(name)])).doc
        with self.assertRaises(policy.PolicyError) as c:
            resolve(o=overrides_doc(add_required_checks=[a_check(name), a_check(name, app="x")]))
        for text in (str(c.exception), *policy.relaxations(tight, resolve().doc)):
            self.assertTrue(text.isprintable(), repr(text))

    def test_adding_the_same_check_again_changes_nothing(self):
        self.assertEqual(resolve(o=overrides_doc(add_required_checks=[a_check("lint")])).doc["required_checks"], [a_check("lint")])

    def test_checks_are_in_canonical_order_whichever_layer_added_them(self):
        e = resolve(o=overrides_doc(add_required_checks=[a_check("build")]))
        self.assertEqual([c["name"] for c in e.doc["required_checks"]], ["build", "lint"])

    def test_overrides_of_another_project_are_refused(self):
        self.refused("project_id", o=overrides_doc(pid=PID2))

    def test_implementer_cannot_review_itself(self):
        self.refused("reviewer", g=global_doc(agents={"implementer": "claude", "reviewer": "claude"}))

    def test_property_every_accepted_layering_is_monotonic(self):
        """Oracle independent of the implementation: accepted iff every layer is within the one above."""
        rnd = random.Random(20261221)
        names = ["lint", "test", "build"]
        seen = {True: 0, False: 0}

        def layer():
            r = {}
            if rnd.random() < .6:
                r["capabilities"] = rnd.sample(CAPS[:4], rnd.randint(0, 3))
            if rnd.random() < .5:
                r["limits"] = {k: v for k, v in (("max_attempts", rnd.randint(1, 3)),
                                                 ("task_timeout_s", rnd.choice([60, 600, 3600, 7200]))) if rnd.random() < .7}
            if rnd.random() < .5:
                r["add_required_checks"] = [a_check(n, app=rnd.choice(["a", "a", "a", "b"])) for n in rnd.sample(names, rnd.randint(0, 2))]
            return r

        for _ in range(3000):
            g = global_doc(capabilities=rnd.sample(CAPS[:4], rnd.randint(2, 4)), required_checks=[a_check("lint", app="a")])
            g["limits"]["max_attempts"] = rnd.randint(2, 3)
            layers = [layer(), layer()]
            caps, attempts, timeout = set(g["capabilities"]), g["limits"]["max_attempts"], 3600
            checks, ok = {"lint": "a"}, True
            for r in layers:
                new = set(r.get("capabilities", caps))
                ok &= new <= caps
                caps = new
                a, t = r.get("limits", {}).get("max_attempts", attempts), r.get("limits", {}).get("task_timeout_s", timeout)
                ok &= a <= attempts and t <= timeout
                attempts, timeout = a, t
                for c in r.get("add_required_checks", []):
                    ok &= checks.setdefault(c["name"], c["source"]["app_slug"]) == c["source"]["app_slug"]
            seen[ok] += 1
            try:
                e = resolve(g=g, p=profile_doc(**layers[0]), o=overrides_doc(**layers[1])).doc
            except policy.PolicyError:
                self.assertFalse(ok, (g, layers))
                continue
            self.assertTrue(ok, (g, layers))
            self.assertEqual((set(e["capabilities"]), e["limits"]["max_attempts"], e["limits"]["task_timeout_s"],
                              {c["name"]: c["source"]["app_slug"] for c in e["required_checks"]}), (caps, attempts, timeout, checks))
        self.assertGreater(min(seen.values()), 300, seen)

    def test_projects_share_no_mutable_state(self):
        inputs = {"global": policy.parse(V, "global", raw(global_doc())),
                  "profile": policy.parse(V, "profile", raw(profile_doc())), "overrides": None}
        before = copy.deepcopy(inputs)
        first = policy.resolve(V, inputs, PID, "main")
        fields = policy.record_fields(first)
        fields["policy"]["capabilities"].append("x")
        fields["limits"]["max_attempts"] = 42
        self.assertEqual(first.config_hash, policy.digest(first.doc))
        for d in (first.doc, fields):
            (d.get("policy") or d)["capabilities"].append("tampered")
            d["limits"]["max_attempts"] = 99
            d["merge"]["mode"] = "auto"
        second = policy.resolve(V, inputs, PID2, "main")
        self.assertEqual(inputs, before)
        self.assertEqual(second.doc["limits"]["max_attempts"], 3)
        self.assertNotIn("tampered", second.doc["capabilities"])
        policy.unconfigured()["policy"]["capabilities"].append("x")
        self.assertEqual(policy.unconfigured()["policy"]["capabilities"], [])


class Documents(unittest.TestCase):
    """AC2, AC4: closed formats; nothing can express autonomy, a merge or a credential."""

    def refused(self, kind, doc):
        data = doc if isinstance(doc, bytes) else raw(doc)
        with self.assertRaises(policy.PolicyError, msg=data):
            policy.parse(V, kind, data)

    def test_keys_a_layer_can_never_set(self):
        for key, value in {
            "merge": {"mode": "shadow"}, "credentials": {"worker": "ref:x"}, "autonomy": True, "agents": {"reviewer": "claude"},
            "required_checks": [], "remove_required_checks": ["lint"], "budget": {}, "approved_hash": "sha256:" + "a" * 64,
            "lifecycle": "READY",
        }.items():
            with self.subTest(key):
                self.refused("overrides", overrides_doc(**{key: value}))
                self.refused("profile", profile_doc(**{key: value}))
        for key in ("max_concurrent_implementations", "budget", "max_corrections"):
            self.refused("overrides", overrides_doc(limits={key: 1}))
        for bad in ({"claude": {"run": {"cents": 0}}}, {"claude": {"run": {"cents": 1.5}}}, {"claude": {"run": {"cents": 1.0}}}, {"claude": {"run": {"cents": None}}}, {"claude": {"run": {"usd": 1}}}, {"claude": {"day": {"cents": 1}}},
                    {"claude": {"run": 1}}, {"claude": 1}, {"other": {"run": {"cents": 1}}}, {"claude": {"run": {"cents": True}}}, {"claude": {"run": {"tokens": 2 ** 53}}}, None):
            with self.subTest(bad):
                self.refused("overrides", overrides_doc(limits={"budget": bad}))
        self.refused("global", global_doc(limits={**global_doc()["limits"], "budget": {}}))
        self.refused("overrides", {**overrides_doc(), "approved": True})

    def test_the_global_policy_itself_cannot_enable_autonomy(self):
        for bad in ({"merge": {"mode": "auto"}}, {"merge": {"mode": "shadow"}}, {"autonomy": True},
                    {"credentials": {"worker": "ref:x"}}, {"capabilities": ["merge"]},
                    {"limits": {"max_concurrent_implementations": 2, "max_attempts": 3, "task_timeout_s": 3600}},
                    {"limits": {"max_concurrent_implementations": 1, "max_attempts": 4, "task_timeout_s": 3600}}):
            with self.subTest(bad):
                self.refused("global", global_doc(**bad))

    def test_wrong_types(self):
        for limits in ({"max_attempts": True}, {"max_attempts": 1.0}, {"max_attempts": None}, {"max_attempts": "1"},
                       {"max_attempts": 0}, {"max_attempts": -1}, {"task_timeout_s": 59}, {"task_timeout_s": 60.0}, None, []):
            with self.subTest(limits):
                self.refused("overrides", overrides_doc(limits=limits))
        for caps in (None, "pr-open", ["pr-open", "pr-open"], [None], ["merge"], {"pr-open": True}):
            with self.subTest(caps):
                self.refused("overrides", overrides_doc(capabilities=caps))
        for checks in (None, [{"name": "x"}], [{**a_check("x"), "optional": True}], [a_check("")], [a_check("x", path="ci.yml")],
                       [{"name": "x", "source": {**a_check("x")["source"], "workflow_from": "head"}}]):
            with self.subTest(checks):
                self.refused("overrides", overrides_doc(add_required_checks=checks))
        for version in (True, 1.0, 2, "1", None):
            with self.subTest(version):
                self.refused("overrides", {**overrides_doc(), "schema_version": version})
                self.refused("global", global_doc(schema_version=version))

    def test_not_strict_json(self):
        good = json.dumps(overrides_doc(limits={"max_attempts": 1}))
        for bad in (b"", b"[]", b"null", b"\xff", b"{", good.replace('"max_attempts": 1', '"max_attempts": 1, "max_attempts": 3').encode(),
                    good.replace(": 1}", ": NaN}").encode(), good.encode("utf-16")):
            with self.subTest(bad):
                self.refused("overrides", bad)

    def test_missing_fields(self):
        for kind, doc in (("global", global_doc()), ("profile", profile_doc()), ("overrides", overrides_doc())):
            for key in doc:
                with self.subTest(f"{kind}.{key}"):
                    self.refused(kind, {k: v for k, v in doc.items() if k != key})


class Hashes(unittest.TestCase):
    """AC3."""

    def test_canonical_form_is_the_one_in_the_spec(self):
        doc = {"b": [1, "é"], "a": None}
        self.assertEqual(policy.digest(doc), "sha256:" + hashlib.sha256('{"a":null,"b":[1,"é"]}'.encode()).hexdigest())

    def test_order_does_not_matter(self):
        caps = ["verify-local", "branch-push", "pr-open"]
        checks = [a_check("test"), a_check("build")]
        one = resolve(o=overrides_doc(capabilities=caps, add_required_checks=checks))
        g = dict(reversed(global_doc(capabilities=caps).items()))
        two = resolve(g=g, o=dict(reversed(overrides_doc(add_required_checks=checks[::-1], capabilities=caps[::-1]).items())))
        self.assertEqual((one.policy_hash, one.config_hash), (two.policy_hash, two.config_hash))

    def test_every_effective_change_changes_the_hash(self):
        variants = [resolve(), resolve(pid=PID2), resolve(base="release"),
                    resolve(o=overrides_doc(capabilities=["pr-open"])), resolve(o=overrides_doc(capabilities=[])),
                    resolve(o=overrides_doc(limits={"max_attempts": 2})), resolve(o=overrides_doc(limits={"task_timeout_s": 60})),
                    resolve(o=overrides_doc(add_required_checks=[a_check("test")])),
                    resolve(o=overrides_doc(add_required_checks=[a_check("test", app="x")])),
                    resolve(g=global_doc(version=2)), resolve(p={**profile_doc(), "version": 2}),
                    resolve(p={**profile_doc(), "name": "generic"}),
                    resolve(g=global_doc(agents={"implementer": "codex", "reviewer": "claude"}))]
        self.assertEqual(len({v.config_hash for v in variants}), len(variants))
        self.assertEqual(len({v.policy_hash for v in variants}), 5)  # only the last four touch the policy

    def test_a_policy_change_without_an_effective_change_still_changes_both_hashes(self):
        o = overrides_doc(limits={"max_attempts": 2})
        one, two = resolve(o=o), resolve(o=o, p=profile_doc(limits={"max_attempts": 2}))
        self.assertEqual(one.doc["limits"], two.doc["limits"])
        self.assertNotEqual(one.policy_hash, two.policy_hash)
        self.assertNotEqual(one.config_hash, two.config_hash)

    def test_hash_covers_the_whole_effective_document_and_the_record_shows_it(self):
        e = resolve(o=overrides_doc(limits={"max_attempts": 2}))
        self.assertEqual(e.config_hash, policy.digest(e.doc))
        self.assertEqual(e.doc["policy_hash"], e.policy_hash)
        f = policy.record_fields(e)
        self.assertEqual(f["config"], {"profile": {"name": "cli", "version": 1}, "approved_hash": None, "effective_config_hash": e.config_hash})
        self.assertEqual(f["policy"], {"policy_hash": e.policy_hash, "capabilities": e.doc["capabilities"], "required_checks": e.doc["required_checks"]})
        self.assertEqual((f["limits"], f["merge"], f["agents"]), (e.doc["limits"], e.doc["merge"], e.doc["agents"]))
        self.assertEqual(f["credentials"], {"worker": None, "gate": None})


class Relaxations(unittest.TestCase):
    """Between two revisions of one project (AC6)."""

    def test_each_dimension(self):
        tight = resolve(o=overrides_doc(capabilities=["pr-open"], limits={"max_attempts": 1, "task_timeout_s": 60},
                                        add_required_checks=[a_check("test")])).doc
        self.assertEqual(policy.relaxations(tight, tight), [])
        self.assertEqual(policy.relaxations(resolve().doc, tight), [])
        words = " ".join(policy.relaxations(tight, resolve().doc))
        for w in ("capabilities", "max_attempts", "task_timeout_s", "required_checks"):
            self.assertIn(w, words)
        for key, value in (("agents", {"implementer": "codex", "reviewer": "claude"}), ("merge", {"mode": "shadow"}),
                           ("limits", {**tight["limits"], "max_concurrent_implementations": 2}),
                           ("required_checks", [a_check("lint"), a_check("test", app="x")])):
            with self.subTest(key):
                self.assertTrue(policy.relaxations(tight, {**tight, key: value}))


class Shipped(unittest.TestCase):
    """The files in policy/: every profile resolves, and a released version never changes."""

    GOLDEN = json.loads((ROOT / "tests" / "core" / "policy-golden.json").read_text())

    def test_every_contract_profile_is_shipped_and_within_the_global_policy(self):
        names = V.schemas["project"]["properties"]["config"]["properties"]["profile"]["properties"]["name"]["enum"]
        self.assertEqual(sorted(names), sorted(PROFILES))
        for name in PROFILES:
            with self.subTest(name):
                inputs = policy.read(V, POLICY, name, 1)
                e = policy.resolve(V, {**inputs, "overrides": None}, PID, "main")
                self.assertEqual(e.doc["merge"], {"mode": "human-only"})

    def test_generic_cannot_claim_a_verification(self):
        inputs = policy.read(V, POLICY, "generic", 1)
        self.assertEqual(policy.resolve(V, {**inputs, "overrides": None}, PID, "main").doc["capabilities"], ["branch-push", "pr-open"])

    def test_released_documents_never_change(self):
        """A change needs a new version (and a new line in policy-golden.json), never an edit."""
        now = {"global.json@" + str(policy.read(V, POLICY, "cli", 1)["global"]["version"]): policy.digest(policy.read(V, POLICY, "cli", 1)["global"])}
        for f in sorted((POLICY / "profiles").iterdir()):
            now[f.name] = policy.digest(policy.parse(V, "profile", f.read_bytes()))
        for name, digest in now.items():
            self.assertEqual(self.GOLDEN.get(name), digest, name)

    def test_resolution_is_pinned(self):
        """Stored configurations are recomputed on every read: resolution must not drift between releases."""
        g = {"global": policy.parse(V, "global", raw(global_doc())), "profile": policy.parse(V, "profile", raw(profile_doc())), "overrides": None}
        e = policy.resolve(V, g, PID, "main")
        self.assertEqual([e.policy_hash, e.config_hash], self.GOLDEN["resolution"])

    def test_missing_mislabelled_or_broken_files_are_refused(self):
        with tempfile.TemporaryDirectory() as t:
            t = pathlib.Path(t)
            (t / "profiles").mkdir()
            with self.assertRaises(policy.PolicyError):
                policy.read(V, t, "cli", 1)
            (t / "global.json").write_bytes(raw(global_doc()))
            with self.assertRaises(policy.PolicyError):
                policy.read(V, t, "cli", 1)
            f = t / "profiles" / "cli.v1.json"
            for bad in (raw({**profile_doc(), "version": 2}), raw({**profile_doc(), "name": "mobile"}), b"{"):
                f.write_bytes(bad)
                with self.assertRaises(policy.PolicyError):
                    policy.read(V, t, "cli", 1)
            f.write_bytes(raw(profile_doc()))
            self.assertEqual(policy.read(V, t, "cli", 1)["profile"], profile_doc())
            for name in ("../cli", "cli/../cli", "CLI"):
                with self.assertRaisesRegex(policy.PolicyError, "unknown profile"):
                    policy.read(V, t, name, 1)


if __name__ == "__main__":
    unittest.main()
