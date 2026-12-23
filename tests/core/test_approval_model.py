"""The rules of ADR-0007 against synthetic evidence: a real Greenlight project, throwaway keys, two local repositories.

approval_model.py is not part of Greenlight; these cases are what B1 has to answer in the same way. There is no real key,
approver, branch or GitHub here, and at the end of every case the project is as unapproved as before.
"""
import copy
import json
import pathlib
import re
import shutil
import subprocess
import tempfile
import unittest

import approval_model as model
from greenlight_core import strictjson
from support import ROOT
from test_integrity import VALIDATOR
from test_onboarding import APPLY, HALFWAY, Base, Faults, forked

SPEC = {"version": 1, "revision": 3}
SPEC_TEXT = (ROOT / "docs/spec/v1.md").read_text(encoding="utf-8")
ALICE, BOB, WORKER = 1001, 1002, 9001  # GitHub user ids, all made up
PROTECTED = {"rules": ["pull_request", "non_fast_forward", "deletion"], "bypass": []}


class Case(Base):
    keys = None

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.keys = pathlib.Path(tempfile.mkdtemp(prefix="greenlight-core-"))
        cls.addClassCleanup(shutil.rmtree, cls.keys)
        for who in (ALICE, BOB, WORKER):
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "synthetic", "-f", cls.keys / str(who)], check=True)

    def setUp(self):
        super().setUp()
        self.known = {}
        self.allowed = {who: [" ".join((self.keys / f"{who}.pub").read_text().split()[:2])] for who in (ALICE, BOB)}
        self.h = self.hash()
        self.do(h=self.h)
        self.assertTrue(self.verified())
        self.commit("bootstrap")
        self.approvals = self.w.tmp / "approvals"  # what a clone of the approvals repository would be
        self.approvals.mkdir()
        self.w.git("init", "-q", str(self.approvals))
        (self.approvals / "README").write_text("synthetic\n")
        self.commit("start", self.approvals)
        self.evidence = {"allowed": self.allowed, "protection": PROTECTED, "spec": SPEC}

    # ---------------------------------------------------------------- the two repositories
    def commit(self, message, repo=None):
        repo = repo or self.repo
        self.w.git("add", "-A", ".", cwd=repo)
        self.w.git("commit", "-q", "--allow-empty", "-m", message, cwd=repo)
        return self.head(repo)

    def head(self, repo=None):
        return self.w.git("rev-parse", "HEAD", cwd=repo or self.repo)

    def facts(self):
        """The project, as Greenlight prints it today. Asked once for each state of the Registry."""
        state = tuple(p.read_bytes() for p in self.w.db_files())
        if state not in self.known:
            self.known[state] = json.dumps([self.record(), json.loads(self.w.run("config", "history", "--project", "alpha", check=True).stdout), self.status()])
        return json.loads(self.known[state])

    def draft(self, sequence=1, previous=None, approver=ALICE, **changes):
        out = model.draft(*self.facts(), self.head(), SPEC, sequence, previous, approver, "2026-12-23T12:00:00Z")
        return {**out, **changes}

    def revocation(self, sequence, previous, approver=ALICE):
        return {"kind": "project-revocation", "format": 1, "project_id": self.a, "sequence": sequence, "previous": previous, "approver": approver,
                "signed_at": "2026-12-23T13:00:00Z", "reason": "synthetic"}

    def sign(self, data, key=ALICE, namespace=model.NAMESPACE):
        return subprocess.run(["ssh-keygen", "-q", "-Y", "sign", "-f", self.keys / str(key), "-n", namespace], input=data, capture_output=True, check=True).stdout

    def publish(self, record, key=None, data=None, signature=None, name=None, project=None):
        """What merging one entry leaves on the branch of the approvals."""
        d = self.approvals / "projects" / (project or self.a)
        d.mkdir(parents=True, exist_ok=True)
        data = model.canonical(record) if data is None else data
        name = name or f"{record['sequence']:06d}.json"
        (d / name).write_bytes(data)
        (d / f"{name}.sig").write_bytes(self.sign(data, key or record["approver"]) if signature is None else signature)
        self.commit("entry", self.approvals)
        return model.record_hash(record)

    def verified(self):
        """`init --verify`, for real: passes, finds a difference, or cannot tell."""
        return {0: True, 1: False, 2: None}[self.w.run("init", "--project", "alpha", "--verify").returncode]

    def answer(self, in_use=None, project=None, **changes):
        now = changes.pop("verified_now", True)  # the tests about it ask Greenlight
        rec, history, status = self.facts()
        rec = {**rec, **(project or {})}
        rec = {**rec, "config": {**rec["config"], "approved_hash": in_use}}
        args = {"repo": self.approvals, "head": self.head(self.approvals), "work": (self.repo, self.head()), "verified_now": now, "taking_work": in_use is not None,
                **self.evidence, **changes}
        return model.answer(rec, history, status, **args)

    def assertAnswer(self, kind, words, *args, **kw):
        got = self.answer(*args, **kw)
        self.assertEqual(got[0], kind, got)
        self.assertIn(words, got[1])

    def approved(self):
        self.assertTrue(self.verified())
        h = self.publish(self.draft())
        self.assertEqual(self.answer(h), ("usable", h))
        return h


class Record(Case):
    def test_it_is_made_of_what_greenlight_already_stores(self):
        record = self.draft()
        self.assertEqual(set(record), model.FIELDS["project-approval"])
        rec, history, status = self.facts()
        self.assertEqual(record["bootstrap"]["operation_id"], status["operations"][-1]["operation_id"])
        self.assertEqual(record["config"]["revision"], history[-1]["revision"])
        self.assertEqual({p: record["artifacts"][p] for p in model.ARTIFACTS}, {p: model.bootstrap.sha256((self.repo / p).read_bytes()) for p in model.ARTIFACTS})
        text = model.canonical(record).decode()
        for private in (rec["checkout_root"], str(self.w.home), "actor", rec["alias"], "PRIVATE KEY"):
            self.assertNotIn(private, text)

    def test_the_hash_is_of_the_whole_record_and_fits_the_contract(self):
        record = self.draft()
        h = model.record_hash(record)
        self.assertNotEqual(h, record["config"]["effective_config_hash"])
        rec = self.record()
        VALIDATOR.check("project", {**rec, "config": {**rec["config"], "approved_hash": h}})
        seen = {h}
        for path in (("approver",), ("signed_at",), ("project_id",), ("base_branch",), ("repository", "node_id"), ("repository", "canonical_remote"), ("bootstrap", "operation_id"),
                     ("bootstrap", "plan_hash"), ("config", "revision"), ("config", "effective_config_hash"), ("config", "policy_hash"), ("artifacts", "commit"),
                     ("artifacts", "AGENTS.md"), ("artifacts", "CLAUDE.md"), ("spec", "revision"), ("sequence",), ("previous",)):
            other = copy.deepcopy(record)
            at = other
            for p in path[:-1]:
                at = at[p]
            at[path[-1]] = "x"
            seen.add(model.record_hash(other))
        self.assertEqual(len(seen), 18)

    def test_one_signature_is_of_exactly_these_bytes_and_this_purpose(self):
        record = self.draft()
        data = model.canonical(record)
        for what, bad in {"another namespace, such as a ticket's": {"signature": self.sign(data, namespace="greenlight-ticket")}, "a git signature": {"signature": self.sign(data, namespace="git")},
                          "other bytes": {"signature": self.sign(data + b" ")}, "the key of a worker": {"key": WORKER}, "the key of another approver": {"key": BOB},
                          "no signature": {"signature": b""}}.items():
            with self.subTest(what):
                self.publish(record, **bad)
                self.assertAnswer("unusable", "not signed by an approver")
        self.publish({**record, "approver": WORKER})
        self.assertAnswer("unusable", "not signed by an approver")

    def test_only_the_canonical_form_is_a_record(self):
        record = self.draft()
        for data in (json.dumps(record, indent=2).encode(), model.canonical(record) + b"\n", model.canonical({**record, "note": "x"}),
                     model.canonical({k: v for k, v in record.items() if k != "spec"}), model.canonical({**record, "format": 2}), model.canonical({**record, "kind": "ticket-approval"}),
                     model.canonical({**record, "config": {**record["config"], "more": 1}}), b'{"kind":1,"kind":2}', b"\xff", b"[]"):
            with self.subTest(data[-40:]):
                self.publish(record, data=data)
                self.assertAnswer("unusable", "not a canonical record")

    def test_it_is_about_one_project(self):
        """The same signed bytes in the place of another project, and an approval that names another one."""
        record = self.draft()
        other = "prj_" + "0" * 26
        self.publish(record, project=other)
        self.assertAnswer("unusable", "there is no approval")
        self.publish({**record, "project_id": other})
        self.assertAnswer("unusable", "does not follow")

    def test_its_name_is_its_number(self):
        self.publish(self.draft(), name="1.json")
        self.assertAnswer("unusable", "does not follow")

    def test_what_is_approved_is_in_the_commit_and_not_only_in_the_checkout(self):
        """Signed before the files of the bootstrap were merged, and with others in their place."""
        self.w.git("rm", "-q", "--cached", "CLAUDE.md", cwd=self.repo)
        self.w.git("commit", "-q", "-m", "without it", cwd=self.repo)
        self.publish(self.draft())
        self.assertAnswer("unusable", "git show failed")
        self.write({"CLAUDE.md": "@AGENTS.md\nand more\n"})
        self.commit("another content")
        self.publish(self.draft())
        self.assertAnswer("ended", "CLAUDE.md is not the approved one")


class NotAffected(Case):
    """Commits that change nothing that was approved need no new approval."""

    def test_the_work_goes_on(self):
        h = self.approved()
        self.write({"main.go": "package main\n// work\n", "docs/x.md": "x"})
        self.commit("a ticket")
        self.assertEqual(self.answer(h, verified_now=self.verified()), ("usable", h))
        with open(self.repo / "go.mod", "a") as f:
            f.write("// a dependency, and no other command\n")
        self.commit("a dependency")
        self.assertEqual(self.answer(h, verified_now=self.verified()), ("usable", h))
        self.doctor()  # a new revision of the record
        self.assertEqual(self.answer(h, verified_now=self.verified()), ("usable", h))

    def test_what_a_merged_branch_did_and_undid_on_its_own(self):
        """The base branch never had it."""
        h = self.approved()
        self.w.git("checkout", "-q", "-b", "ticket", cwd=self.repo)
        original = (self.repo / "AGENTS.md").read_text()
        self.write({"AGENTS.md": "try\n"})
        self.commit("try")
        self.write({"AGENTS.md": original, "x.go": "package main\n"})
        self.commit("undo")
        self.w.git("checkout", "-q", "main", cwd=self.repo)
        self.w.git("merge", "-q", "--no-ff", "-m", "merge", "ticket", cwd=self.repo)
        self.assertEqual(self.answer(h), ("usable", h))

    def test_other_entries_and_other_projects(self):
        h = self.approved()
        other = "prj_" + "0" * 26
        self.publish({**self.draft(), "project_id": other}, project=other)
        self.assertEqual(self.answer(h), ("usable", h))
        self.publish({**self.revocation(2, "x"), "project_id": other}, project=other)
        self.assertEqual(self.answer(h), ("usable", h))


class Ends(Case):
    """Each of these ends an approval, and putting things back does not bring it back."""

    def test_an_artifact_that_changed_and_changed_back(self):
        h = self.approved()
        original = (self.repo / "AGENTS.md").read_text()
        self.write({"AGENTS.md": original + "\na note outside of the block\n"})
        self.assertEqual(self.verified(), True)  # Greenlight is satisfied with it
        self.commit("edit")
        self.assertAnswer("ended", "artifact changed", h)
        self.write({"AGENTS.md": original})
        self.commit("back")
        self.assertEqual(self.verified(), True)
        self.assertAnswer("ended", "artifact changed", h)

    def test_an_edit_that_is_not_committed_is_not_in_the_work(self):
        h = self.approved()
        self.write({"AGENTS.md": (self.repo / "AGENTS.md").read_text() + "\nlocal\n"})
        self.assertEqual(self.answer(h), ("usable", h))  # the work starts from the commit

    def test_a_rollback_and_the_same_plan_again(self):
        self.apply(check=True)
        self.undo(self.h)
        h1 = self.hash()
        self.do(h=h1)
        h = self.approved()
        before = self.record()
        self.undo(h1)
        self.assertAnswer("ended", "bootstrap operation", h)
        self.do(h=h1)
        self.assertTrue(self.verified())
        after = self.record()
        self.assertEqual((before["config"], before["onboarding"]["plan_hash"]), (after["config"], after["onboarding"]["plan_hash"]))
        self.assertAnswer("ended", "bootstrap operation", h)

    def test_another_plan_that_was_applied_and_undone(self):
        """The approved operation is the one in force again, with the same files. The history says what happened meanwhile."""
        h = self.approved()
        self.write({"Makefile": "lint:\n"})
        second = self.hash()
        self.do(h=second)
        self.assertAnswer("ended", "bootstrap operation", h)
        self.undo(second)
        (self.repo / "Makefile").unlink()
        self.assertTrue(self.verified())
        self.assertEqual(self.onboarding(), ("verified", self.h))
        self.assertAnswer("ended", "bootstrap operation", h)

    def test_another_configuration_and_one_with_the_same_hash_later(self):
        h = self.approved()
        history = self.facts()[1]
        self.overrides(self.a, limits={"max_attempts": 1})
        self.apply(check=True)
        self.assertAnswer("ended", "configuration", h)
        rec, _, status = self.facts()
        rec["config"] = {**self.record()["config"], "effective_config_hash": history[-1]["effective_config_hash"], "approved_hash": h}
        again = [*history, {**history[-1], "revision": history[-1]["revision"] + 5}]  # the same content, once loosening exists
        got = model.answer(rec, again, status, repo=self.approvals, head=self.head(self.approvals), work=(self.repo, self.head()), verified_now=True, **self.evidence)
        self.assertEqual(got, ("ended", "the configuration is not the approved one"))

    def test_another_repository_spec_or_history(self):
        h = self.approved()
        repo = self.record()["repo"]
        self.assertAnswer("ended", "repository", h, project={"repo": {**repo, "node_id": "R_other"}})
        self.assertAnswer("ended", "base branch", h, project={"base_branch": "develop"})
        self.assertAnswer("ended", "spec", h, spec={**SPEC, "revision": 4})
        self.w.git("commit", "-q", "--amend", "-m", "rewritten", cwd=self.repo)
        self.assertAnswer("ended", "not in the history", h)

    def test_revoked(self):
        h = self.approved()
        self.publish(self.revocation(2, h, approver=BOB))  # by any approver
        self.assertAnswer("ended", "revoked", h)
        new = self.publish(self.draft(3, model.record_hash(self.revocation(2, h, approver=BOB))))
        self.assertAnswer("ended", "newer approval", h)  # the old one does not come back with it
        self.assertEqual(self.answer(new), ("usable", new))

    def test_replaced(self):
        h = self.approved()
        new = self.publish(self.draft(2, h, approver=BOB))
        self.assertAnswer("ended", "newer approval", h)
        self.assertEqual(self.answer(), ("usable", new))  # an operator can take it into use

    def test_an_approver_who_is_one_no_more(self):
        h = self.approved()
        self.assertAnswer("ended", "not signed by an approver", h, allowed={BOB: self.allowed[BOB]})
        self.assertAnswer("ended", "seen it end", h, ended={h})  # and coming back does not undo what this host recorded


class Unusable(Case):
    """Nothing here is said about the approval itself: it cannot be used while it is so."""

    def test_the_protection_of_the_branch_has_to_be_proved(self):
        h = self.approved()
        for protection in (None, {"rules": [], "bypass": []}, *({**PROTECTED, "rules": [r for r in PROTECTED["rules"] if r != gone]} for gone in PROTECTED["rules"]),
                           {**PROTECTED, "bypass": ["someone"]}, {**PROTECTED, "bypass": None}):
            with self.subTest(protection):
                self.assertAnswer("unusable", "not proved to be protected", h, protection=protection)

    def test_what_was_not_asked_or_not_found_out(self):
        h = self.approved()
        self.assertAnswer("unusable", "not asked now", h, head=None)
        self.assertAnswer("unusable", "commit to work from", h, work=None)
        self.assertAnswer("unusable", "git cat-file failed", h, repo=self.w.tmp)
        for now in (None, False):
            self.assertAnswer("unusable", "not verified now", h, verified_now=now)
        (self.repo / "go.mod").chmod(0)
        self.assertIsNone(self.verified())
        (self.repo / "go.mod").chmod(0o644)
        self.assertEqual(self.answer(h), ("usable", h))

    def test_the_project_itself(self):
        h = self.approved()
        self.assertAnswer("unusable", "provisional", h, project={"repo": {**self.record()["repo"], "provisional": True}})
        self.assertAnswer("unusable", "BLOCKED", h, project={"lifecycle": "BLOCKED", "blocked_reasons": ["x"]})
        self.assertAnswer("unusable", "BLOCKED", h, project={"blocked_reasons": ["x"]})
        self.assertAnswer("unusable", "BLOCKED", h, project={"lifecycle": "BLOCKED"})

    def test_an_unfinished_operation(self):
        """A rollback of the approved operation, killed half way."""
        h = self.approved()
        forked(self.w, ["init", "--project", "alpha", "--rollback", "--plan-hash", self.h], lambda argv: Faults.with_faults(Faults.kill, HALFWAY, argv))
        self.assertIsNotNone(self.status()["pending"])
        self.assertAnswer("ended", "bootstrap operation", h)  # there is no way back from it, only to its end

    def test_another_plan_that_was_never_finished(self):
        """Killed and undone: what was approved is still what is applied."""
        h = self.approved()
        self.write({"Makefile": "lint:\n"})
        second = self.hash()
        forked(self.w, ["init", "--project", "alpha", *APPLY, second], lambda argv: Faults.with_faults(Faults.kill, 8, argv))
        self.assertIsNotNone(self.status()["pending"])
        self.assertAnswer("unusable", "not verified now", h, verified_now=True)  # whatever else says so
        self.undo(second)
        (self.repo / "Makefile").unlink()
        self.assertTrue(self.verified())
        self.assertEqual(self.answer(h), ("usable", h))

    def test_no_approval_is_in_use_until_an_operator_takes_it(self):
        h = self.publish(self.draft())
        self.assertEqual(self.answer(), ("usable", h))
        self.assertAnswer("unusable", "no approval is in use", taking_work=True)

    def test_a_ledger_that_is_not_whole(self):
        h = self.approved()
        second = self.publish(self.draft(2, h))
        seen = {"sequence": 2, "hash": second}
        self.assertEqual(self.answer(second, seen=seen), ("usable", second))
        d = self.approvals / "projects" / self.a
        full = self.head(self.approvals)

        def damaged(what, words, change):
            with self.subTest(what):
                change()
                self.commit(what, self.approvals)
                self.assertAnswer("unusable", words, second, seen=seen)
                self.w.git("reset", "-q", "--hard", full, cwd=self.approvals)
        damaged("the last entry gone", "has seen", lambda: [(d / n).unlink() for n in ("000002.json", "000002.json.sig")])
        damaged("the first gone", "does not follow", lambda: [(d / n).unlink() for n in ("000001.json", "000001.json.sig")])
        damaged("the first rewritten", "does not follow", lambda: self.publish(self.draft(1, None, signed_at="2026-12-24T00:00:00Z")))
        damaged("another second", "has seen", lambda: self.publish(self.draft(2, h, signed_at="2026-12-24T00:00:00Z")))
        damaged("a second from nowhere", "does not follow", lambda: self.publish(self.draft(2, "sha256:" + "0" * 64)))
        damaged("a file with no meaning", "not entries", lambda: (d / "note.txt").write_text("x"))
        damaged("a signature missing", "not entries", lambda: (d / "000001.json.sig").unlink())
        damaged("an entry nobody signed, after a good one", "not signed", lambda: self.publish(self.draft(3, second), signature=b""))
        self.assertEqual(self.answer(second, seen=seen), ("usable", second))


class AtTheSameTime(Case):
    def test_two_approvals_from_the_same_state_cannot_both_be_merged(self):
        """They want the same name in the ledger: git, and so the pull request, stops the second."""
        h = self.approved()
        start = self.head(self.approvals)
        self.w.git("checkout", "-q", "-b", "alice", cwd=self.approvals)
        self.publish(self.draft(2, h, approver=ALICE))
        self.w.git("checkout", "-q", "-b", "bob", start, cwd=self.approvals)
        bob = self.publish(self.draft(2, h, approver=BOB))
        self.w.git("checkout", "-q", "main", cwd=self.approvals)
        self.w.git("merge", "-q", "--no-ff", "-m", "bob", "bob", cwd=self.approvals)
        p = subprocess.run(["git", "-C", self.approvals, "merge", "-q", "--no-ff", "-m", "alice", "alice"], capture_output=True, env=self.w.env())
        self.assertNotEqual(p.returncode, 0)
        self.w.git("merge", "--abort", cwd=self.approvals)
        self.assertEqual(self.answer(bob), ("usable", bob))

    def test_a_revocation_that_races_with_an_approval(self):
        h = self.approved()
        start = self.head(self.approvals)
        self.w.git("checkout", "-q", "-b", "revoke", cwd=self.approvals)
        self.publish(self.revocation(2, h))
        self.w.git("checkout", "-q", "-b", "renew", start, cwd=self.approvals)
        self.publish(self.draft(2, h))
        self.w.git("checkout", "-q", "main", cwd=self.approvals)
        self.w.git("merge", "-q", "--no-ff", "-m", "revoke", "revoke", cwd=self.approvals)
        self.assertNotEqual(subprocess.run(["git", "-C", self.approvals, "merge", "-q", "renew"], capture_output=True, env=self.w.env()).returncode, 0)
        self.w.git("merge", "--abort", cwd=self.approvals)
        self.assertAnswer("ended", "revoked", h)

    def test_what_changed_while_it_was_being_signed(self):
        """The record names what the operator saw: it is over before it is used."""
        record = self.draft()
        self.overrides(self.a, limits={"max_attempts": 1})
        self.apply(check=True)
        self.publish(record)
        self.assertAnswer("ended", "configuration")

    def test_an_answer_is_only_about_the_moment_it_was_asked(self):
        h = self.approved()
        old = self.head(self.approvals)
        revoked = self.publish(self.revocation(2, h))
        self.assertEqual(self.answer(h, head=old), ("usable", h))  # what an evaluation before the merge saw
        self.assertAnswer("ended", "revoked", h)  # the check before the next external effect
        self.assertAnswer("unusable", "has seen", h, head=old, seen={"sequence": 2, "hash": revoked})  # and nobody can show the old state again


class Document(unittest.TestCase):
    """The spec and the program that checks its rules say the same."""

    def test_the_fields_of_the_record(self):
        text = SPEC_TEXT[SPEC_TEXT.index("**The record** is a closed object"):SPEC_TEXT.index("It has no local path")]
        rows = [line.split("|")[1:3] for line in text.splitlines() if line.startswith("| `")]
        named = {name for cell, _ in rows for name in re.findall(r"`(\w+)`", cell)}
        self.assertEqual(named, model.FIELDS["project-approval"])
        content = {re.findall(r"`(\w+)`", cell)[0]: said for cell, said in rows if len(re.findall(r"`(\w+)`", cell)) == 1}
        for field, inner in model.NESTED.items():
            for name in inner:
                self.assertIn(f"`{name}`", content[field], field)
        self.assertIn("A `project-revocation` has the fields of the first row and `project_id`, `approver`, `signed_at` and a `reason`", SPEC_TEXT)

    def test_the_revision_and_the_words_it_depends_on(self):
        self.assertIn(f"| Revision | {SPEC['revision']} (", SPEC_TEXT)
        self.assertIn(f"namespace {model.NAMESPACE}", SPEC_TEXT)
        flat = " ".join(SPEC_TEXT.split())
        for rule in ("**Only the last entry counts.**", "is the SHA-256 of the canonical record of the approval in use on this host, or `null`",
                     "to require a pull request and to refuse forced pushes and deletion, with nobody who can bypass it", "None implies another",
                     "Any of these ends an approval **for good**", "never in the configuration, the environment, the files or the process of a worker"):
            self.assertIn(rule, flat)


class NotImplemented(Case):
    """Nothing of this is in Greenlight."""

    def test_the_core_knows_nothing_of_it(self):
        for f in (ROOT / "core").rglob("*.py"):
            text = f.read_text(encoding="utf-8")
            for word in ("approval_model", model.NAMESPACE, "project-approval", "ssh-keygen"):
                self.assertNotIn(word, text, f.name)

    def test_a_usable_approval_changes_nothing_here(self):
        self.approved()
        rec = self.record()
        self.assertEqual((rec["lifecycle"], rec["config"]["approved_hash"], self.status()["approved"]), ("REGISTERED", None, False))
        self.assertEqual((rec["merge"], rec["credentials"]), ({"mode": "human-only"}, {"worker": None, "gate": None}))
        self.assertEqual(strictjson.loads(model.canonical(self.draft()).decode())["kind"], "project-approval")  # of a project: no ticket and no merge in it


del Base

if __name__ == "__main__":
    unittest.main()
