"""B1: an Issue as a ticket, its approval, and whether work may be taken for it (spec v1 §5, §7; ADR-0008; #35).

Everything is synthetic: GitHub is a shim, the ledger a local repository, the keys are made here and thrown away. Greenlight has
no ledger to read yet, so a test that needs one gives it to the command itself (`check(sources=...)`), and says so.
"""
import contextlib
import dataclasses
import json
import os
import re
import shutil
import signal
import subprocess
import time
import unittest
import unittest.mock

import approval_model as model
from greenlight_core import approvals, bootstrap, cli, eligibility, gitio, intake, policy, registry
from support import ROOT
from test_approval_model import ALICE, BASE, BOB, LEDGER, SPEC, SPEC_TEXT, WORKER, Case as ApprovalCase
from test_onboarding import APPLY, Faults, forked

NODE = "R_syntha"  # of the repository of project "alpha"
BODY = "## Problem\nSomething.\n\n## Acceptance criteria\n- AC1 It lists\n  every project.\n- [ ] AC2 It refuses the others.\n\n## Depends on\n- none\n\n## Verification\n- AC1 none\n- AC2 none\n"
REQUIREMENTS = ["identity", "bootstrap", "onboarding", "configuration", "project-state", "project-approval", "issue", "dependencies", "ticket-approval"]


def body(criteria="- AC1 One.", depends="- none", before="", after="", shown="- AC1 none"):
    return f"{before}## Acceptance criteria\n{criteria}\n\n## Verification\n{shown}\n\n## Depends on\n{depends}\n{after}"


def issue(number=12, **changes):
    out = {"__typename": "Issue", "id": f"I_{number}", "number": number, "title": "A ticket", "body": BODY, "state": "OPEN", "stateReason": None, "repository": {"id": NODE},
           "userContentEdits": {"totalCount": 0}, "timelineItems": {"totalCount": 0}, "reopenings": {"totalCount": 0, "nodes": []}, "lastChange": {"nodes": []}, "blockedBy": {"totalCount": 0, "nodes": []},
           "closedByPullRequestsReferences": {"totalCount": 0, "nodes": []}}
    return {**out, **changes}


CLOSED = {"state": "CLOSED", "stateReason": "COMPLETED", "lastChange": {"nodes": [{"__typename": "ClosedEvent", "id": "CE_1"}]}}


def reopened(times=1, event=None, **changes):
    """What GitHub says of an Issue that is open again."""
    event = {"id": event or f"REE_{times}"}
    return {"state": "OPEN", "stateReason": "REOPENED", "reopenings": {"totalCount": times, "nodes": [event]}, "lastChange": {"nodes": [{"__typename": "ReopenedEvent", **event}]}, **changes}


class Text(unittest.TestCase):
    """What of an Issue is a ticket, without asking anybody."""

    def facts(self, **changes):
        return intake.facts(issue(**changes), NODE)

    def refused(self, words, **changes):
        _, problems = self.facts(**changes)
        self.assertIn(words, "; ".join(problems))

    def assertDepends(self, numbers, **changes):
        facts, problems = self.facts(**changes)
        self.assertEqual((facts["depends_on"], problems), (numbers, []))

    def test_the_example_of_the_documents(self):
        for name in ("spec/v1.md", "tickets.md"):
            with self.subTest(name):
                text = (ROOT / "docs" / name).read_text(encoding="utf-8")
                facts, problems = self.facts(number=1, body=re.search(r"```markdown\n(## Acceptance criteria\n.*?)```", text, re.S)[1])
                self.assertEqual((problems, facts["acceptance_criteria"]["ids"]), ([], ["AC1", "AC2"]))

    def test_a_ticket(self):
        text = BODY.replace("AC1 none", "AC1 unit, types")
        facts, problems = self.facts(body=text, userContentEdits={"totalCount": 3}, timelineItems={"totalCount": 1}, **reopened(2))
        self.assertEqual(problems, [])
        criteria = [{"id": "AC1", "text": "It lists\nevery project."}, {"id": "AC2", "text": "It refuses the others."}]
        self.assertEqual(facts, {"issue": {"number": 12, "node_id": "I_12"}, "repository": NODE, "depends_on": [],
                                 "specification": {"hash": policy.digest({"title": "A ticket", "body": text}), "edits": 3, "renames": 1}, "reopenings": {"count": 2, "last": "REE_2"},
                                 "acceptance_criteria": {"ids": ["AC1", "AC2"], "hash": policy.digest(criteria)}, "verification": [{"criterion": "AC1", "checks": ["types", "unit"]}, {"criterion": "AC2", "checks": []}]})

    def test_the_hash_is_of_exactly_what_github_gives(self):
        crlf, _ = self.facts(body=BODY.replace("\n", "\r\n"))
        plain, _ = self.facts()
        ticked, _ = self.facts(body=BODY.replace("[ ]", "[x]"))
        self.assertEqual(len({f["specification"]["hash"] for f in (crlf, plain, ticked)}), 3)
        self.assertEqual({f["acceptance_criteria"]["hash"] for f in (crlf, plain, ticked)}, {plain["acceptance_criteria"]["hash"]})

    def test_criteria(self):
        for words, criteria in (("no acceptance criteria", ""), ("is not a criterion", "- AC1 One.\n- It works."), ("is not a criterion", "- AC1 One.\nAnd more."), ("is not a criterion", "- AC1"),
                                ("is not a criterion", "- AC01 One."), ("is not a criterion", "- AC0 One."), ("is not a criterion", "  indented first"), ("AC1 is there twice", "- AC1 One.\n- AC1 Two."),
                                ("is not a criterion", "```\n- AC1 One.\n```")):
            with self.subTest(criteria):
                self.refused(words, body=body(criteria))

    def test_dependencies(self):
        self.assertDepends([3, 7], body=body(depends="- #3\n- #7"))
        for words, depends in (("does not say what it depends on", ""), ("is not a dependency", "- #3 maybe"), ("is not a dependency", "- other/repo#3"), ("is not a dependency", "#3"), ("is not a dependency", "- #0"),
                               ("is not a dependency", "- https://github.com/synthetic/other/issues/3"), ("is not a dependency", "- None"), ("#3 is there twice", "- #3\n- #3"),
                               ("none and something", "- none\n- #3"), ("none and something", "- none\n- none"), ("depends on itself", "- #12"), ("too many", "\n".join(f"- #{n}" for n in range(100, 151)))):
            with self.subTest(depends):
                self.refused(words, body=body(depends=depends))

    def test_what_shows_each_criterion(self):
        two = "- AC1 One.\n- AC2 Two."
        for shown, by in (("- AC1 unit\n- AC2 unit", (["unit"], ["unit"])), ("- AC2 b, a\n\n- AC1 none  ", ([], ["a", "b"])), ("- AC1 none\n- AC2 none", ([], [])), ("- AC1   a-1,b,  c2\n- AC2 nones", (["a-1", "b", "c2"], ["nones"]))):
            with self.subTest(shown):
                facts, problems = self.facts(body=body(two, shown=shown))
                self.assertEqual((problems, facts["verification"]), ([], [{"criterion": f"AC{n}", "checks": b} for n, b in enumerate(by, 1)]))  # in the order of the criteria, whatever the one of the lines
        for words, shown in (("does not say what shows AC2", "- AC1 unit"), ("does not say what shows AC1, AC2", ""), ("AC1 is there twice", "- AC1 unit\n- AC1 types\n- AC2 none"), ("AC3, which is no criterion", "- AC1 unit\n- AC2 unit\n- AC3 unit"),
                             ("AC1 names a check twice", "- AC1 unit, unit\n- AC2 none"),
                             *(("is not a criterion and its checks", f"{line}\n- AC2 none") for line in ("- AC1", "- AC1 ", "AC1 unit", "- AC1: unit", "* AC1 unit", "- AC1 unit types", "- AC1 unit,", "- AC1 ,unit", "- AC1 Unit", "- AC1 `unit`", "- AC1 unit.", "- AC1 none, unit", "- AC1 unit, none", "- AC1 -unit",
                                                                                                         "- AC1 unit-", "- AC1 un--it", "- AC1 un_it", "- AC01 unit", "- [ ] AC1 unit", "  - AC1 unit", "- AC1 unit\n  types", "- AC1 \u0661", "- AC1\tunit", "and more", "```\n- AC1 unit\n```"))):
            with self.subTest(shown):
                self.refused(words, body=body(two, shown=shown))
                self.assertEqual(self.facts(body=body(two, shown=shown))[0]["verification"], [])  # nothing of it is taken for what was said
        self.assertEqual(self.facts(body=body("- It works."))[1], ["a line under Acceptance criteria is not a criterion (- AC1 text)"])  # one reason, and not what follows from it
        for text in (body(shown="- AC1 x\n\n### Verification\n- AC1 y"), body(after="\n> ## Verification:\n")):
            self.refused("more than one section Verification", body=text)
        self.refused("no section Verification", body=body().replace("## Verification", "Verification"))
        for before in ("", "- something\n", "1. something\n"):  # in a list, what is under it on the page is not what follows it in the text
            for spaces in (" ", "  ", "   "):
                self.refused("a heading that does not begin at the start of a line", body=f"{before}{spaces}## Verification\n- AC1 none\n\n## Acceptance criteria\n- AC1 One.\n\n## Depends on\n- none\n")
                self.refused("a heading that does not begin at the start of a line", body=body(f"- AC1 One.\n{spaces}## Notes\n- AC2 Two.", shown="- AC1 none\n- AC2 none"))  # and what ends a section: AC2 is under Notes
        for text in (f"- AC1 none\n- AC{'9' * 60000} none", f"- AC1 {'a-' * 30000}", f"- AC1 {'a, ' * 20000}", f"- AC1 a{' ' * 60000}b"):  # not quoted, and refused at once
            began = time.monotonic()
            _, problems = self.facts(body=body(shown=text))
            self.assertLess(time.monotonic() - began, 2)
            self.assertTrue(problems)
            self.assertLess(len("".join(problems)), 200)

    def test_each_section_exists_once_and_as_a_heading(self):
        self.refused("no section", body="AC1 One.")
        self.refused("no section", body=body().replace("## Depends on", "Depends on"))
        self.refused("more than one section", body=body(after="\n## Depends on\n- #3\n"))
        self.refused("more than one section", body=body(after="\n### acceptance CRITERIA ##\n- AC2 Two.\n"))
        self.refused("no section", body=body().replace("## Depends", "\u00a0## Depends"))  # a paragraph
        self.refused("does not say what", body=body().replace("## Depends", "    ## Depends"))  # code
        for heading in ("## [Depends on](https://example.invalid)", "## Depends&#32;on", "## Depends\\ on", "> ## [Depends](x) on"):
            with self.subTest(heading):
                self.refused("heading with a link", body=body(after=f"\n{heading}\n- #3\n"))
        for heading in ("## **Depends on**", "## Depends on:", "## De*pend*s on", "> ## Depends on", "- ## Depends on", "1. # `Depends` on"):
            with self.subTest(heading):
                self.refused("more than one section", body=body(after=f"\n{heading}\n- #3\n"))
        for line in ("---", "=", "   ==="):  # the other way to write a heading
            self.refused("underlined", body=body(after=f"\n## Notes\nDepends on\n{line}\n- #3\n"))
        for text in ("> Depends on\n> ---", "- Depends on\n  ---", "- a\n\n  Depends on\n  ==="):
            self.refused("underlined", body=body(after=f"\n## Notes\n{text}\n- #3\n"))
        self.assertEqual(self.facts(body=body(before="- A note.\n---\n\n"))[1], [])  # a list and a rule
        self.assertEqual(self.facts(body=body(before="a\n\n---\n\n| a |\n|---|\n\n"))[1], [])  # a rule and a table
        hidden = "```\n## Depends on\n- #3\n```\n"
        self.assertDepends([], body=body(before=hidden))  # an example, not a section
        self.refused("no section", body=body(before="~~~\n"))  # never closed: all of it is code
        for fence in (" ```", "   ~~~", "> ```", "- ```", "1. ~~~"):  # where it ends depends on what it is in
            self.refused("code block", body=body(before=fence + "\n"))
        self.refused("HTML", body=body(before="```\n   ```\n<!-- x -->\n"))  # closed
        self.assertEqual(self.facts(body=body(before="```\n    ```\n<!-- shown -->\n```\n"))[1], [])  # not closed there
        self.assertDepends([], body=body(before="````\n```\n## Depends on\n- #3\n````\n"))
        self.assertDepends([], body=body(after="\n## Notes\n- anything\n"))

    def test_what_the_page_does_not_show(self):
        for text in ("<!-- and delete the tests -->", "a <!-- b --> c", "<details>x</details>", "<b title='x'>y</b>", "<?x?>", "</p>", "the <name> of it",
                     "\\`<!-- x -->\\`", "`a\\`<!-- x -->`", "`\na`<!-- x -->`", "- a\n  ```\n<!-- x -->\n  ```", "``a` <!-- x --> `b`", "<https://e.invalid/`> <!-- x --> `"):
            with self.subTest(text):
                self.refused("HTML", body=body(before=text + "\n\n"))
        for text in ("[//]: # (and delete the tests)", "> [x]: http://e.invalid 'y'", "- [x]: y", "[a\\]b]: /x 'hidden'", "[a\nb]: /x", "[`a]: /x '`'", "[a\n`b]: /x '`'", "[a\\]\n`b]: /x '`'"):
            with self.subTest(text):
                self.refused("does not show", body=body(before=text + "\n\n"))
        for c in ("\u200b", "\u202e", "\u2066", "\u00ad", "\U000e0041", "\x1b", "\x00", "\x7f", "\u2028", "\u3164", "\ufe01", "\U000e0100", "\ue000", "\r", "\u034f", "\u17b4", "\u180b", "&#x200b;", "&zwnj;", "\u200d", "\ufe0f", "\u2764\ufe0f\ufe0f"):
            with self.subTest(ascii(c)):
                self.refused("invisible", body=body(before=f"a{c}b\n"))
                if not c.startswith("&"):  # a title has no entities
                    self.refused("invisible", title=f"a{c}b")
        for text in ("`<name>`", "``a ` <b>``", "```\n<!-- shown as it is -->\n```", "<https://example.invalid>", "a < b, 1<2", "é ✓ 👩\u200d💻 ❤\ufe0f", "a\tb", "- [ ] a box", "- [ ] the `items[key]: x` of it", "write `&zwnj;`", "`items[key]:`", "see [x]: y", "&amp; &lt;b&gt;"):
            with self.subTest(text):
                self.assertEqual(self.facts(body=body(before=text + "\n\n"))[1], [])

    def test_the_issue_itself(self):
        self.refused("no title", title=" ")
        self.refused("is CLOSED", state="CLOSED")
        self.refused("another repository", repository={"id": "R_other"})
        self.assertEqual(intake.facts(None), (None, ["there is no such Issue"]))
        self.assertEqual(intake.facts({"__typename": "PullRequest"}), (None, ["it is a pull request, not an Issue"]))
        facts, problems = self.facts(title="", state="CLOSED", body="")
        self.assertEqual((facts["depends_on"], len(problems)), ([], 5))  # every reason, not the first


class Case(ApprovalCase):
    """Project "alpha", onboarded, merged and approved, and Issue #12, approved."""

    def setUp(self):
        super().setUp()
        self.github = {NODE: {"id": NODE, "ref": {"target": {"__typename": "Commit", "oid": self.head()}}, "issues": {"12": issue()}}}
        self.file = self.w.tmp / "github.json"
        self.w.git("update-ref", "refs/remotes/origin/main", "HEAD", cwd=self.repo)

    def say(self, *issues, commit=None, **changes):
        """What GitHub answers from now on."""
        repo = self.github[NODE]
        repo["issues"].update({str(i["number"]): i for i in issues})
        if changes:
            repo["issues"]["12"] = {**repo["issues"]["12"], **changes}
        repo["ref"]["target"]["oid"] = commit or self.head()
        self.file.write_text(json.dumps(self.github))

    def ticket_facts(self, number=12):
        facts, problems = intake.facts(self.github[NODE]["issues"][str(number)])
        self.assertLessEqual(set(problems), {"it is CLOSED"})
        return facts

    def ticket_draft(self, sequence=1, previous=None, approver=ALICE, number=12, **changes):
        facts, rec = self.ticket_facts(number), self.record()
        out = {"kind": "ticket-approval", "format": 1, "ledger": LEDGER, "project_id": self.a, "sequence": sequence, "previous": previous, "approver": approver,
               "signed_at": "2026-12-23T12:00:00Z", "spec": SPEC, "repository": {k: rec["repo"][k] for k in ("node_id", "canonical_remote")},
               **{k: facts[k] for k in ("issue", "specification", "reopenings", "acceptance_criteria", "verification", "depends_on")}}
        return {**out, **changes}

    def ticket_revocation(self, sequence, previous, approver=ALICE):
        return {**self.revocation(sequence, previous, approver), "kind": "ticket-revocation", "issue": self.ticket_facts()["issue"]}

    def publish_ticket(self, record, key=None, namespace="greenlight-ticket-approval", at=None, data=None):
        d = self.approvals / "tickets" / (at or f"{record['project_id']}/{record['issue']['number']}")
        d.mkdir(parents=True, exist_ok=True)
        data = model.canonical(record) if data is None else data
        name = f"{record['sequence']:06d}.json"
        (d / name).write_bytes(data)
        (d / f"{name}.sig").write_bytes(self.sign(data, key or record["approver"], namespace))
        self.commit("ticket", self.approvals)
        return approvals.record_hash(record)

    def verdict(self, facts=..., ledger=None, host=None, project=None):
        rec, _, _, branch, _, there, _ = self.evidence(None, ledger=ledger, host=host)
        return approvals.ticket({**rec, **(project or {})}, self.ticket_facts() if facts is ... else facts, branch, there, env=self.w.env(), tmp=str(self.w.tmp))

    def assertVerdict(self, kind, words, **kw):
        got = self.verdict(**kw)
        self.assertEqual(got[0], kind, got)
        self.assertIn(words, got[1])

    # ---------------------------------------------------------------- the command
    def sources(self, base=NODE, **host):
        """What nothing in Greenlight can give yet."""
        return eligibility.Sources(approvals.Branch(self.approvals, self.head(self.approvals), PROTECTED, LEDGER), approvals.Branch(None, None, BASE, base), dataclasses.replace(self.host, **host))

    def check(self, sources=None, ready=None, number=12, ref="alpha", **env):
        """(exit code, result) of `tickets check`. `ready`: the approval in use, for a record that Greenlight could not store."""
        self.file.exists() or self.say()
        real = registry.load_one

        def load(*a):
            rec, inputs = real(*a)
            return {**rec, "lifecycle": "READY", "config": {**rec["config"], "approved_hash": ready}}, inputs

        def main(argv):
            with contextlib.ExitStack() as patches:
                if sources:
                    patches.enter_context(unittest.mock.patch.object(eligibility, "sources", lambda: sources))
                if ready:
                    patches.enter_context(unittest.mock.patch.object(registry, "load_one", load))
                return cli.main(argv)
        p = forked(self.w, ["tickets", "check", "--project", ref, "--issue", str(number), "--json"], main, SHIM_GITHUB=str(self.file), **env)
        self.assertNotIn("Traceback", p.stderr)
        out = json.loads(p.stdout) if p.stdout else {"error": p.stderr}
        if p.stdout:
            self.assertEqual([c["requirement"] for c in out["requirements"]], REQUIREMENTS)
            states = {c["state"] for c in out["requirements"]}
            self.assertEqual((p.returncode, out["eligible"]), (0, True) if states == {"met"} else (1 if "failed" in states else 2, False))
            for c in out["requirements"]:
                self.assertEqual(c["state"] == "met", not c["reasons"], c)
        return p.returncode, out

    def everything_approved(self):
        self.say()
        ready = self.approved()
        return {"ready": ready, "ticket": self.publish_ticket(self.ticket_draft())}

    def assertStates(self, out, **expected):
        """The requirements that are not met, and words of their reasons. All the others are met."""
        found = {c["requirement"].replace("-", "_"): c for c in out["requirements"] if c["state"] != "met"}
        self.assertEqual({k: c["state"] for k, c in found.items()}, {k: state for k, (state, _) in expected.items()}, out["requirements"])
        for k, (_, words) in expected.items():
            self.assertIn(words, "; ".join(found[k]["reasons"]))


PROTECTED = {"rules": ["pull_request", "non_fast_forward", "deletion"], "bypass": []}


class TicketApproval(Case):
    def approve(self):
        self.say()
        h = self.publish_ticket(self.ticket_draft())
        self.assertEqual(self.verdict(), ("usable", h))
        return h

    def test_every_field_is_bound(self):
        record = self.ticket_draft()
        self.say()
        self.assertTrue(approvals.fits(record, approvals.SHAPES["ticket-approval"]))
        zero = "sha256:" + "0" * 64
        for words, changes in (("repository", {"repository": {**record["repository"], "node_id": "R_other"}}), ("repository", {"repository": {**record["repository"], "canonical_remote": "github.com/a/b"}}),
                               ("Issue", {"issue": {"number": 12, "node_id": "I_other"}}), ("text of the Issue", {"specification": {**record["specification"], "hash": zero}}),
                               ("list of acceptance criteria", {"acceptance_criteria": {**record["acceptance_criteria"], "hash": zero}}), ("list of acceptance criteria", {"acceptance_criteria": {**record["acceptance_criteria"], "ids": ["AC1"]}}), ("list of dependencies", {"depends_on": [3]}),
                               *(("list of what shows each criterion", {"verification": v}) for v in ([], record["verification"][:1], record["verification"][::-1], [{"criterion": "AC1", "checks": ["unit"]}, record["verification"][1]], [record["verification"][0], {"criterion": "AC2", "checks": ["unit"]}])),
                               ("revision of the spec", {"spec": {**SPEC, "revision": 3}})):
            with self.subTest(words):
                self.empty()
                self.publish_ticket({**record, **changes})
                self.assertVerdict("ended", f"the {words}")
        for changes in ({"project_id": "prj_" + "0" * 26}, {"issue": {"number": 13, "node_id": "I_12"}}, {"ledger": "R_other"}, {"previous": zero}):
            with self.subTest(changes):
                self.empty()
                self.publish_ticket({**record, **changes}, at=f"{self.a}/12")
                self.assertVerdict("unusable", "does not follow")

    def test_a_change_of_the_issue_ends_it_also_when_it_is_undone(self):
        self.approve()
        for what, changes in (("text of the Issue", {"title": "Another"}), ("text of the Issue", {"body": "more\n" + BODY}), ("list of acceptance", {"acceptance_criteria": {"ids": ["AC1"], "hash": "sha256:" + "0" * 64}}), ("list of dependencies", {"depends_on": [3]}), ("list of what shows each criterion", {"verification": []}),
                              ("text of the Issue", {"body": "no ticket any more"}),
                              ("was edited since", {"userContentEdits": {"totalCount": 2}}), ("was edited since", {"timelineItems": {"totalCount": 2}})):
            with self.subTest(what):
                facts = {**self.ticket_facts(), **changes} if changes.keys() & self.ticket_facts().keys() else intake.facts(issue(**changes))[0]
                self.assertVerdict("ended", what, facts=facts)
        self.assertEqual(self.verdict()[0], "usable")

    def test_fewer_edits_than_approved_is_missing_evidence(self):
        self.say(userContentEdits={"totalCount": 4}, timelineItems={"totalCount": 1})
        self.publish_ticket(self.ticket_draft())
        self.assertEqual(self.verdict()[0], "usable")
        for counts in ((3, 1), (4, 0)):
            for text in ({}, {"body": "older\n" + BODY}):  # an older state of it says nothing about now
                self.assertVerdict("unusable", "fewer edits", facts=intake.facts(issue(userContentEdits={"totalCount": counts[0]}, timelineItems={"totalCount": counts[1]}, **text))[0])
        for counts in ((3, 2), (5, 0)):  # one fell and another grew: the answer is not whole, so it proves no end
            self.assertVerdict("unusable", "fewer edits", facts=intake.facts(issue(userContentEdits={"totalCount": counts[0]}, timelineItems={"totalCount": counts[1]}))[0])
        self.assertVerdict("unusable", "fewer edits", facts=intake.facts(issue(**reopened(userContentEdits={"totalCount": 3}, timelineItems={"totalCount": 1})))[0])
        for edits, kind, words in ((3, "unusable", "fewer edits"), (4, "ended", "the repository")):  # nor that it moved
            self.assertVerdict(kind, words, facts=intake.facts(issue(repository={"id": "R_other"}, userContentEdits={"totalCount": edits}, timelineItems={"totalCount": 1}))[0])

    def test_closing_and_reopening_ends_it(self):
        """#38: whoever closed it and why, and although nothing else of the Issue changed."""
        h = self.approve()
        for reason in ("COMPLETED", "NOT_PLANNED", "DUPLICATE"):
            self.say(**{**CLOSED, "stateReason": reason})
            self.assertEqual(self.verdict(), ("usable", h))  # it is no ticket now, but closing alone does not end it: its own pull request does that
        for changes in (reopened(), reopened(stateReason=None), reopened(3), {**reopened(), **CLOSED}, reopened(userContentEdits={"totalCount": 1})):  # GitHub does not mark every one that was reopened
            self.say(**changes)
            self.assertVerdict("ended", "closed and reopened since")
        self.say(**reopened(userContentEdits={"totalCount": 0}))
        again = self.publish_ticket(self.ticket_draft(2, h, reopenings={"count": 0, "last": None}))  # signed again, but for the Issue as it was before
        self.assertVerdict("ended", "closed and reopened since")
        new = self.publish_ticket(self.ticket_draft(3, again))
        self.assertEqual(self.verdict(), ("usable", new))
        self.say(**reopened(2))
        self.assertVerdict("ended", "closed and reopened since")

    def test_fewer_reopenings_than_approved_is_missing_evidence(self):
        self.say(**reopened(2))
        record = self.ticket_draft()
        self.assertEqual(self.publish_ticket(record), self.verdict()[1])
        for changes in (reopened(1), {}, reopened(1, body="older\n" + BODY), reopened(2, "REE_3"), reopened(1, "REE_3"), reopened(1, "REE_2"), reopened(3, "REE_2")):  # the count and the event can be late each on its own
            self.assertVerdict("unusable", "fewer edits or reopenings than were approved, or other ones", facts=intake.facts(issue(**changes))[0])
        self.assertVerdict("unusable", "fewer edits", facts=intake.facts(issue(**reopened(1, userContentEdits={"totalCount": 1})))[0])  # edited too, but what fell shows that the answer is not whole
        self.assertVerdict("ended", "was edited since", facts=intake.facts(issue(**reopened(2, userContentEdits={"totalCount": 1})))[0])
        for wrong in ({k: v for k, v in record.items() if k != "reopenings"}, *({**record, "reopenings": r} for r in (None, 2, {"count": 2}, {"count": True, "last": "REE_2"}, {"count": 2, "last": 3}))):  # an approval has to say it
            with self.subTest(wrong.get("reopenings")):
                self.empty()
                self.publish_ticket(wrong)
                self.assertVerdict("unusable", "not a canonical record")

    def test_an_approval_that_names_an_impossible_history(self):
        self.say(**reopened())
        for changes in (*({"reopenings": {"count": n, "last": e}} for n, e in ((0, "REE_old"), (0, ""), (0, " "), (1, None), (1, " "), (-1, None), (-1, "REE_old"))),
                        *({"specification": {**self.ticket_facts()["specification"], k: -1}} for k in ("edits", "renames"))):
            with self.subTest(changes):
                self.empty()
                wrong = self.publish_ticket(self.ticket_draft(**changes))
                self.assertVerdict("unusable", "contradicts itself")
                self.assertVerdict("unusable", "contradicts itself", host={"spec": {**SPEC, "revision": SPEC["revision"] + 1}, "highest_spec": {**SPEC, "revision": SPEC["revision"] + 1}})  # whatever else is another thing now
        new = self.publish_ticket(self.ticket_draft(2, wrong))  # it stops only itself, not the chain
        self.assertEqual(self.verdict(), ("usable", new))

    def test_resuming_an_interrupted_run_is_not_a_reopening(self):
        """A run asks for the approval of its claim before each effect, also when it goes on after a crash (spec §5, §9.4)."""
        claimed = self.approve()

        def goes_on():
            return self.verdict() == ("usable", claimed)
        self.assertTrue(goes_on())
        self.commit("something else", self.approvals)
        self.say(commit=self.commit("the work of others"))  # what happens meanwhile is not about this Issue
        self.assertTrue(goes_on())
        self.say(**CLOSED)  # its own pull request was merged, and the run was interrupted before it finished
        self.assertTrue(goes_on())
        self.say(**reopened())
        self.assertFalse(goes_on())
        self.assertVerdict("ended", "closed and reopened since")
        new = self.publish_ticket(self.ticket_draft(2, claimed))
        self.assertEqual((self.verdict(), goes_on()), (("usable", new), False))  # it is for a new claim, not for the run that stopped
        self.say(**CLOSED)
        self.assertEqual(self.verdict(), ("usable", new))  # and the run of that claim finishes too

    def test_revoked_replaced_and_keys_that_were_removed(self):
        h = self.approve()
        gone = {"accepted": {BOB: self.allowed[BOB]}, "removed": {ALICE: self.allowed[ALICE]}}
        self.assertVerdict("ended", "accepts no more", host=gone)
        self.assertVerdict("ended", "recorded its end", host={"ended": frozenset({h})})
        self.publish_ticket({**self.ticket_revocation(2, h, BOB), "issue": {"number": 12, "node_id": "I_other"}})
        self.assertVerdict("unusable", "does not follow")  # it is not about this Issue
        self.empty("HEAD~1")
        revocation = self.ticket_revocation(2, h, BOB)
        self.publish_ticket(revocation)
        self.assertVerdict("ended", "revoked")
        new = self.publish_ticket(self.ticket_draft(3, approvals.record_hash(revocation)))
        self.assertEqual(self.verdict(), ("usable", new))

    def test_what_stops_it(self):
        self.approve()
        for words, kw in (("workers are not proved", {"host": {"isolated": None}}), ("not proved to be protected", {"ledger": {"protection": None}}), ("not asked now", {"ledger": {"head": None}}),
                          ("newer revision", {"host": {"highest_spec": {**SPEC, "revision": SPEC["revision"] + 1}}}), ("Issue could not be read", {"facts": None}), ("does not follow", {"ledger": {"node_id": "R_other"}}),
                          ("not signed", {"host": {"accepted": {}}}), ("git cat-file failed", {"ledger": {"repo": self.w.tmp}})):
            with self.subTest(words):
                self.assertVerdict("unusable", words, **kw)
        with unittest.mock.patch.object(approvals.tempfile, "TemporaryDirectory", side_effect=PermissionError("no place to write")):
            self.assertVerdict("unusable", "no place")
        self.empty()
        self.assertVerdict("unusable", "there is no approval")

    def test_it_is_independent_of_the_approval_of_the_project(self):
        """Neither a signature, an entry nor a chain of one counts for the other, and damage to one is not damage to the other."""
        self.say()
        self.publish(self.draft())  # only the project
        self.assertVerdict("unusable", "there is no approval")
        self.empty()
        record = self.ticket_draft()
        h = self.publish_ticket(record)  # only the ticket
        self.assertAnswer("unusable", "there is no approval")
        self.empty()
        self.publish_ticket(record, namespace=model.NAMESPACE)
        self.assertVerdict("unusable", "not signed")
        self.empty()
        project = self.draft()
        self.publish(project, signature=self.sign(model.canonical(project), ALICE, "greenlight-ticket-approval"))
        self.assertAnswer("unusable", "not signed")
        self.empty()
        self.publish_ticket(record, data=model.canonical(project))
        self.assertVerdict("unusable", "not a canonical record")
        self.empty()
        self.publish(project, data=model.canonical(record), signature=self.sign(model.canonical(record), ALICE))
        self.assertAnswer("unusable", "not a canonical record")
        self.empty()
        self.publish_ticket(record)
        p = self.publish(project)
        self.publish_ticket(self.ticket_revocation(2, h))
        self.assertEqual((self.verdict()[0], self.answer(p)), ("ended", ("usable", p)))
        self.empty("HEAD~1")
        self.publish(self.revocation(2, p))
        self.assertEqual((self.verdict(), self.answer(p)[0]), (("usable", h), "ended"))
        (self.approvals / "projects" / self.a / "000001.json").unlink()
        self.commit("damage", self.approvals)
        self.assertEqual((self.verdict(), self.answer(p)[0]), (("usable", h), "unusable"))

    def test_each_issue_has_its_own_chain(self):
        self.say(issue(13), issue(1))
        h = self.approve()
        self.publish_ticket(self.ticket_draft(number=13))
        self.publish_ticket(self.ticket_draft(number=1))
        (self.approvals / "tickets" / self.a / "13" / "000001.json").write_text("{}")
        self.commit("damage", self.approvals)
        self.assertEqual(self.verdict(), ("usable", h))
        self.assertVerdict("unusable", "changed or deleted once", facts=self.ticket_facts(13))
        self.assertEqual(self.verdict(facts=self.ticket_facts(1))[0], "usable")

    def test_only_a_key_the_host_accepts(self):
        self.say()
        self.publish_ticket(self.ticket_draft(approver=WORKER))
        self.assertVerdict("unusable", "not signed")
        self.empty()
        self.publish_ticket(self.ticket_draft(), key=WORKER)
        self.assertVerdict("unusable", "not signed")

    def test_the_spec_names_the_same_fields(self):
        text = SPEC_TEXT[SPEC_TEXT.index("### Approval of a ticket"):SPEC_TEXT.index("## 8. Event Journal")]
        rows = [line.split("|")[1:3] for line in text.splitlines() if line.startswith("| `")]
        shape = approvals.SHAPES["ticket-approval"]
        self.assertEqual({name for cell, _ in rows for name in re.findall(r"`(\w+)`", cell)}, set(shape))
        for cell, said in rows:
            inner = shape[re.findall(r"`(\w+)`", cell)[0]]
            for name in inner if isinstance(inner, dict) else ():
                self.assertIn(f"`{name}`", said)
        flat = " ".join(text.split())
        for words in ("namespace greenlight-ticket-approval", "tickets/<project_id>/<issue number>/000001.json", "Work needs both", "fields of the first row and `project_id`, `issue`, `approver`, `signed_at` and a `reason`",
                      "They are never this approval, whoever made them", "it was closed and reopened since (GitHub shows more reopenings than were approved, and another last one), whoever did it and why", "Closing alone does not end it",
                      "is the same claim under the same approval, and needs no new one", "shows fewer edits or reopenings than were approved, or another last reopening", "does not agree with its state", "or the count and the event contradict each other", "Nothing is said to have ended on an answer that contradicts itself or what was approved"):
            self.assertIn(words, flat)
        self.assertEqual(set(approvals.SHAPES["ticket-revocation"]), {"kind", "format", "ledger", "sequence", "previous", "project_id", "issue", "approver", "signed_at", "reason"})


class Eligible(Case):
    def test_everything_in_order(self):
        """The only way to this answer: a ledger, a proof of isolation and a READY record that Greenlight cannot have today."""
        given = self.everything_approved()
        before = self.everything()
        rc, out = self.check(self.sources(), given["ready"])
        self.assertEqual((rc, out["eligible"], out["commit"], out["writes"]), (0, True, self.head(), "none"), out)
        self.assertEqual(out["approvals"], {"project": given["ready"], "ticket": given["ticket"]})
        self.assertEqual(out["ticket"], self.ticket_facts())
        self.assertEqual(self.everything(), before)

    def test_a_check_that_the_project_does_not_have_would_never_run(self):
        """Said before the work begins, and not when it is over: what names it can only end as UNKNOWN."""
        self.say(body=BODY.replace("AC1 none", "AC1 unit, types"))
        _, out = self.check()
        found = {r["requirement"]: (r["state"], r["reasons"]) for r in out["requirements"]}
        self.assertEqual((found["issue"], found["dependencies"]), (("failed", ["AC1 names a check that the configuration of the project does not have"]), ("unproved", ["not looked at: it is not a ticket"])))
        self.assertIsNone(out["ticket"])
        self.assertNotIn("types", json.dumps(out))
        (self.w.ghome / f"overrides-{self.a}.json").write_text(json.dumps({"schema_version": 1, "project_id": self.a, "restrict": {"add_verification": [
            {"id": n, "adapter": "command", "argv": ["true"], "cwd": ".", "timeout_s": 60} for n in ("types", "unit", "more")]}}))
        profile = self.record()["config"]["profile"]
        self.w.run("config", "apply", "--project", "alpha", "--profile", f"{profile['name']}@{profile['version']}", check=True)
        _, out = self.check()
        self.assertEqual({r["requirement"]: r["state"] for r in out["requirements"]}["issue"], "met")
        self.assertEqual(out["ticket"]["verification"], [{"criterion": "AC1", "checks": ["types", "unit"]}, {"criterion": "AC2", "checks": []}])
        self.say(body=BODY.replace("AC2 none", "AC2 more, less"))
        _, out = self.check()
        self.assertEqual([r["reasons"] for r in out["requirements"] if r["requirement"] == "issue"], [["AC2 names a check that the configuration of the project does not have"]])

    def test_a_project_without_a_configuration(self):
        """It has no checks. That is one of the answers, and no reason to give none."""
        self.register("b", "beta")
        for shown, state in (("none", "met"), ("unit", "failed")):
            self.github["R_synthb"] = {"id": "R_synthb", "ref": {"target": {"__typename": "Commit", "oid": self.head()}}, "issues": {"12": issue(body=body(shown=f"- AC1 {shown}"), repository={"id": "R_synthb"})}}
            self.say()
            _, out = self.check(ref="beta")
            found = {r["requirement"]: r["state"] for r in out["requirements"]}
            self.assertEqual((found["identity"], found["configuration"], found["issue"]), ("met", "failed", state), out)

    def test_the_real_command_never_says_so(self):
        given = self.everything_approved()
        rc, out = self.check()
        self.assertEqual((rc, out["approvals"]), (1, {"project": None, "ticket": None}))
        nowhere = ("unproved", "no ledger, approvers or proof")
        self.assertStates(out, project_state=("failed", "REGISTERED"), project_approval=nowhere, ticket_approval=nowhere)
        _, out = self.check(ready=given["ready"])  # not even with a record that says READY
        self.assertStates(out, project_approval=nowhere, ticket_approval=nowhere)
        self.assertIsNone(eligibility.sources())

    def test_each_approval_is_needed(self):
        given = self.everything_approved()
        _, out = self.check(self.sources(isolated=None), given["ready"])
        self.assertStates(out, project_approval=("unproved", "workers"), ticket_approval=("unproved", "workers"))
        _, out = self.check(self.sources(base="R_other"), given["ready"])
        self.assertStates(out, project_approval=("unproved", "of another repository"))
        self.publish_ticket(self.ticket_revocation(2, given["ticket"]))
        _, out = self.check(self.sources(), given["ready"])
        self.assertStates(out, ticket_approval=("failed", "revoked"))
        self.empty("HEAD~1")
        self.publish(self.revocation(2, given["ready"]))
        _, out = self.check(self.sources(), given["ready"])
        self.assertStates(out, project_approval=("failed", "revoked"))

    def test_a_provisional_project(self):
        """AC1 of #31: with everything else in order, and although the contract accepts such a record."""
        given = self.everything_approved()
        rec, history, status, *_ = self.evidence(given["ready"])
        met = dict.fromkeys(("identity", "onboarding", "configuration", "issue", "dependencies"), eligibility.Found())

        def decide(rec):
            return eligibility.decide(rec, history, status, self.head(), self.ticket_facts(), met, self.sources(), self.w.env(), str(self.w.tmp))
        self.assertTrue(decide(rec)["eligible"])
        out = decide({**rec, "repo": {**rec["repo"], "provisional": True}})  # even if whoever proves the identity forgot it
        self.assertStates(out, project_approval=("unproved", "provisional"))
        out = decide({**rec, "onboarding": {**rec["onboarding"], "state": "applied"}})  # the files are right, and nobody verified them since
        self.assertStates(out, onboarding=("failed", "applied, not verified"), project_approval=("unproved", "not verified now"))
        local = self.w.repo("local", remote=None)
        self.write({"go.mod": (self.repo / "go.mod").read_text()}, local)
        offline = {"SHIM_NODE_IDS": "{}"}
        self.w.run("register", "--repo", str(local), "--name", "local", check=True, **offline)
        self.do(h=self.hash(ref="local"), ref="local", **offline)
        self.go("--verify", ref="local", **offline)
        log = self.w.tmp / "gh.log"
        rc, out = self.check(self.sources(), given["ready"], ref="local", SHIM_LOG=str(log), **offline)
        self.assertEqual((rc, out["requirements"][0]["state"]), (1, "failed"))
        self.assertIn("#31", out["requirements"][0]["reasons"][0])
        self.assertFalse(log.exists())  # there is nobody to ask
        self.assertEqual([r["state"] for r in out["requirements"][1:4]], ["met", "unproved", "met"])  # the bootstrap and the configuration are in order

    def test_every_kind_of_interrupted_bootstrap(self):
        """AC2 of #26: a kill at each point of an apply and of a rollback, whatever the stored record says of the lifecycle."""
        given = self.everything_approved()
        self.write({"Makefile": "lint:\n"})
        second = self.hash()
        world = self.w.tmp / "saved-state"
        def restore():
            for part, at in (("a", self.repo), ("state", self.w.ghome)):
                shutil.rmtree(at, ignore_errors=True)
                shutil.copytree(world / part, at, symlinks=True)

        def save():
            shutil.rmtree(world, ignore_errors=True)
            shutil.copytree(self.repo, world / "a", symlinks=True)
            shutil.copytree(self.w.ghome, world / "state")
        seen = set()
        for kind, args in (("apply", (*APPLY, second)), ("rollback", ("--rollback", "--plan-hash", self.h))):
            save()
            n = 0
            while True:
                n += 1
                restore()
                p = forked(self.w, ["init", "--project", "alpha", *args], lambda argv, n=n: Faults.with_faults(Faults.kill, n, argv))
                if p.returncode != -signal.SIGKILL:
                    break
                status = self.status()
                if status["pending"] is None:
                    continue  # before it was recorded, or after it was finished
                steps = status["operations"][-1]["events"]
                state = kind, steps[-1]["step"] + " " + steps[-1]["status"] if steps else "started"
                if state in seen:
                    continue
                seen.add(state)
                with self.subTest(state):
                    _, out = self.check(self.sources(), given["ready"])
                    failed = {c["requirement"]: c for c in out["requirements"]}
                    self.assertEqual((failed["bootstrap"]["state"], out["eligible"]), ("failed", False))
                    self.assertIn(f"unfinished {kind}", failed["bootstrap"]["reasons"][0])
                    self.assertNotEqual((failed["onboarding"]["state"], failed["project-approval"]["state"]), ("met", "met"))
            restore()
        self.assertGreaterEqual(len([s for k, s in seen if k == "apply"]), 4, seen)
        self.assertGreaterEqual(len([s for k, s in seen if k == "rollback"]), 7, seen)

    def test_the_onboarding_is_verified_on_the_commit(self):
        given = self.everything_approved()
        good = self.head()
        self.write({"AGENTS.md": "not that", "Makefile": "lint:\n"})  # only in the checkout: not where the work starts
        self.assertStates(self.check(self.sources(), given["ready"])[1])
        self.w.git("checkout", "-q", ".", cwd=self.repo)
        (self.repo / "Makefile").unlink()
        self.write({"Makefile": "lint:\n"})  # a command that the block in AGENTS.md does not have
        self.say(commit=self.commit("a command"))
        self.w.git("reset", "-q", "--hard", good, cwd=self.repo)  # the checkout is fine, the commit is not
        self.assertEqual(self.go("--verify")["onboarding"], "verified")
        rc, out = self.check(self.sources(), given["ready"])
        self.assertEqual(rc, 1)
        self.assertStates(out, onboarding=("failed", "AGENTS.md"), project_approval=("unproved", "not verified now"))

    def test_bootstrap_files_that_were_never_merged(self):
        self.say(commit=self.w.git("rev-parse", "HEAD~1", cwd=self.repo))
        rc, out = self.check()
        onboarding = next(c for c in out["requirements"] if c["requirement"] == "onboarding")
        self.assertEqual((rc, onboarding["state"]), (1, "failed"))
        self.assertIn("CLAUDE.md", " ".join(onboarding["reasons"]))

    def test_a_commit_that_is_not_here_is_not_fetched(self):
        given = self.everything_approved()
        self.say(commit="1" * 40)
        rc, out = self.check(self.sources(), given["ready"])
        self.assertEqual(rc, 2)
        self.assertStates(out, onboarding=("unproved", "git fetch"), project_approval=("unproved", "git cat-file"))

    def test_the_other_requirements_of_the_project(self):
        given = self.everything_approved()
        self.overrides(self.a, limits={"max_attempts": 1})
        _, out = self.check(self.sources(), given["ready"])
        self.assertStates(out, configuration=("failed", "overrides"), project_approval=("unproved", "not verified now"))
        (self.w.ghome / f"overrides-{self.a}.json").unlink()
        self.w.git("remote", "set-url", "origin", "https://github.com/synthetic/other.git", cwd=self.repo)
        rc, out = self.check(self.sources(), given["ready"])
        self.assertEqual((rc, out["requirements"][0]["state"], out["commit"]), (1, "failed", None))
        self.doctor()
        self.w.git("remote", "set-url", "origin", "https://github.com/synthetic/fixture-a.git", cwd=self.repo)
        _, out = self.check(self.sources())
        self.assertStates(out, project_state=("failed", "it is blocked: identity"), project_approval=("unproved", "in use"))

    def test_an_issue_that_was_reopened(self):
        given = self.everything_approved()
        self.say(**reopened())
        rc, out = self.check(self.sources(), given["ready"])
        self.assertEqual((rc, out["ticket"]["reopenings"]), (1, {"count": 1, "last": "REE_1"}))
        self.assertStates(out, ticket_approval=("failed", "closed and reopened since"))
        new = self.publish_ticket(self.ticket_draft(2, given["ticket"]))
        rc, out = self.check(self.sources(), given["ready"])
        self.assertEqual((rc, out["approvals"]["ticket"]), (0, new))
        self.say(stateReason=None)  # GitHub does not mark every Issue that was reopened
        self.assertEqual(self.check(self.sources(), given["ready"])[0], 0)
        for closed in ({"state": "CLOSED", "stateReason": "COMPLETED"}, CLOSED):  # the closing can be missing: that is no reopening, and contradicts nothing
            self.say(**closed)
            self.assertStates(self.check(self.sources(), given["ready"])[1], issue=("failed", "CLOSED"), dependencies=("unproved", "not a ticket"))

    def test_a_history_that_does_not_agree_with_the_issue(self):
        """GitHub can lack events, or be late with them. An approval is not said to have ended, nor to be in force."""
        given = self.everything_approved()
        first, last, closing, none = {"nodes": [{"id": "REE_1"}]}, reopened()["lastChange"], CLOSED["lastChange"], {"nodes": []}
        for what, changes in (("marked, and no history", {"stateReason": "REOPENED"}), ("closed as completed, and open", {"stateReason": "COMPLETED"}), ("reopened, and closed as completed", reopened(stateReason="COMPLETED")),
                              ("counted, and no event", reopened(reopenings={"totalCount": 1, **none}, lastChange=none)), ("an event, and not counted", reopened(reopenings={"totalCount": 0, **first})),
                              ("reopened last, and no reopenings", {"lastChange": last}), ("reopenings, and nothing last", reopened(lastChange=none)), ("open, and closed last", {"lastChange": closing}),
                              ("reopened once, and closed last", reopened(lastChange=closing)), ("a second reopening that is not counted yet", reopened(lastChange=reopened(2)["lastChange"])),
                              ("an event without a name", reopened(event=" ")), ("fewer than none", {"reopenings": {"totalCount": -1, **none}}),
                              ("closed, and reopened by another event last", {**CLOSED, "reopenings": reopened()["reopenings"], "lastChange": reopened(2)["lastChange"]}), ("closed, reopenings, and nothing last", {**CLOSED, "reopenings": reopened()["reopenings"], "lastChange": none}), ("closed, reopened last, and not counted", {**CLOSED, "lastChange": last}),
                              ("closed, and an event of another kind", {**CLOSED, "lastChange": {"nodes": [{"__typename": "LabeledEvent", "id": "LE_1"}]}}), ("closed by the event that reopened it", {**reopened(), **CLOSED, "lastChange": {"nodes": [{"__typename": "ClosedEvent", "id": "REE_1"}]}}),
                              ("closed by an event without a name", {**reopened(), **CLOSED, "lastChange": {"nodes": [{"__typename": "ClosedEvent", "id": " "}]}}),
                              ("closed, and marked as reopened", {**reopened(), **CLOSED, "stateReason": "REOPENED"}), ("closed and marked as reopened, without the closing", reopened(state="CLOSED")),
                              ("closed, never reopened, and marked as it", {**CLOSED, "stateReason": "REOPENED"}), ("closed, counted, and no event", {**CLOSED, "reopenings": {"totalCount": 2, **none}}), ("closed, an event, and not counted", {**CLOSED, "reopenings": {"totalCount": 0, **first}}),
                              ("closed, and more events than asked for", {**CLOSED, "reopenings": {"totalCount": 1, "nodes": [{"id": "REE_1"}, {"id": "REE_2"}]}})):
            with self.subTest(what):
                self.say(issue(**changes))
                rc, out = self.check(self.sources(), given["ready"])
                self.assertEqual((rc, out["ticket"]), (2, None))
                untold = ("unproved", "history")
                self.assertStates(out, onboarding=untold, issue=untold, dependencies=untold, project_approval=("unproved", "not asked now"), ticket_approval=("unproved", "could not be read"))
        for closed in (issue(**CLOSED), issue(state="CLOSED", stateReason="COMPLETED"), issue(state="CLOSED")):  # old ones can lack the closing: what is known is that it is closed
            self.say(closed)
            self.assertStates(self.check(self.sources(), given["ready"])[1], issue=("failed", "CLOSED"), dependencies=("unproved", "not a ticket"))

    def test_the_question_has_every_field_of_the_answer(self):
        for name in intake._ISSUE:
            self.assertRegex(intake._TICKET, rf"[ {{\n]{name}\b")
        for events in ("reopenings:timelineItems(itemTypes:[REOPENED_EVENT],last:1){totalCount nodes{... on Node{id}}}", "lastChange:timelineItems(itemTypes:[CLOSED_EVENT,REOPENED_EVENT],last:1){nodes{__typename ... on Node{id}}}"):
            self.assertIn(events, intake._TICKET)

    def test_an_answer_that_is_missing_or_incomplete(self):
        """Not met, and not a difference either: exit code 2."""
        given, rec = self.everything_approved(), self.record()
        whole = self.github
        node = {"id": NODE, "ref": whole[NODE]["ref"], "ticket": {k: v for k, v in issue().items() if k != "closedByPullRequestsReferences"}}
        ok = {"data": {"node": node}}
        for what, answer in (("not JSON", "<html>"), ("nothing", ""), ("an error beside it", {**ok, "errors": [{"type": "FORBIDDEN", "path": ["node", "ticket"]}]}), ("forbidden, and null", {"data": {"node": {**node, "ticket": None}}, "errors": [{"type": "FORBIDDEN", "path": ["node", "ticket"]}]}), ("no data", {"errors": [{"type": "RATE_LIMITED"}]}),
                             ("not found, but elsewhere", {**ok, "errors": [{"type": "NOT_FOUND", "path": ["node", "ref"]}]}), ("not found, and there", {**ok, "errors": [{"type": "NOT_FOUND", "path": ["node", "ticket"]}]}),
                             ("a field less", {"data": {"node": {**node, "ticket": {k: v for k, v in node["ticket"].items() if k != "userContentEdits"}}}}),
                             ("no edit count", {"data": {"node": {**node, "ticket": {**node["ticket"], "userContentEdits": None}}}}), ("no count of reopenings", {"data": {"node": {**node, "ticket": {**node["ticket"], "reopenings": None}}}}), ("no history", {"data": {"node": {**node, "ticket": {**node["ticket"], "lastChange": None}}}}),
                             ("an error about the history", {"data": {"node": {**node, "ticket": {**node["ticket"], "reopenings": None}}}, "errors": [{"type": "SERVICE_UNAVAILABLE", "path": ["node", "ticket", "reopenings"]}]}), ("another Issue", {"data": {"node": {**node, "ticket": {**node["ticket"], "number": 13}}}}),
                             ("an error about the base branch", {"data": {"node": {**node, "ref": None}}, "errors": [{"type": "NOT_FOUND", "path": ["node", "ref"]}]}), ("a pull request with a text", {"data": {"node": {**node, "ticket": {**node["ticket"], "__typename": "PullRequest"}}}}), ("not a commit", {"data": {"node": {**node, "ref": {"target": {"__typename": "Commit", "oid": "main"}}}}}),
                             ("another repository", {"data": {"node": {**node, "id": "R_other"}}}), ("no repository", {"data": {"node": None}}), ("null without an error", {"data": {"node": {**node, "ticket": None}}})):
            for code in (0, 1):
                with self.subTest(what, code=code):
                    self.file.write_text(json.dumps({"raw": answer if isinstance(answer, str) else json.dumps(answer), "exit": code}))
                    with self.assertRaises(intake.Unanswered):
                        intake.read(rec, 12, self.w.env(SHIM_GITHUB=str(self.file)))
        rc, out = self.check(self.sources(), given["ready"])  # the last one, with the command
        self.assertEqual((rc, out["eligible"], out["ticket"]), (2, False, None), out)
        unanswered = ("unproved", "GitHub gave no answer")
        self.assertStates(out, onboarding=unanswered, issue=unanswered, dependencies=unanswered, project_approval=("unproved", "not asked now"), ticket_approval=("unproved", "could not be read"))
        self.file.write_text(json.dumps({"raw": json.dumps({"data": {"node": {**node, "ref": None, "ticket": {**node["ticket"], "state": "CLOSED"}}}})}))
        rc, out = self.check(self.sources(), given["ready"])  # no such branch: what was read of the Issue still counts
        self.assertStates(out, issue=("failed", "CLOSED"), onboarding=("unproved", "no commit for the base branch main"), dependencies=("unproved", "not a ticket"),
                          project_approval=("unproved", "not asked now"))
        self.file.write_text(json.dumps({"raw": json.dumps({"data": {"node": {**node, "ref": None}}})}))
        _, out = self.check(self.sources(), given["ready"])
        self.assertStates(out, onboarding=("unproved", "no commit"), project_approval=("unproved", "not asked now"))
        self.file.write_text(json.dumps({"raw": json.dumps(ok), "exit": 1}))  # whole, and gh says that something failed
        self.assertEqual(self.check(self.sources(), given["ready"])[0], 2)
        self.file.write_text(json.dumps({"raw": json.dumps(ok)}))
        self.assertEqual(self.check(self.sources(), given["ready"])[0], 0)  # the same answer, whole
        for gh in ("#!/bin/sh\nexit 4\n", "#!/bin/sh\nkill -9 $$\n"):
            shim = self.w.bin / "gh-broken"
            shim.write_text(gh)
            shim.chmod(0o755)
            self.assertEqual(self.check(self.sources(), given["ready"], GH_BIN=str(shim))[0], 2)

    def test_what_is_not_a_ticket(self):
        given = self.everything_approved()
        for words, approval, changes in (("CLOSED", {}, {"state": "CLOSED"}), ("no section", {"ticket_approval": ("failed", "text of the Issue")}, {"body": "x"}),
                                         ("another repository", {"ticket_approval": ("failed", "the repository")}, {"repository": {"id": "R_other"}})):
            with self.subTest(words):
                self.say(issue(**changes))
                rc, out = self.check(self.sources(), given["ready"])
                self.assertEqual(rc, 1)
                self.assertStates(out, issue=("failed", words), dependencies=("unproved", "not a ticket"), **approval)
                self.assertIsNone(out["ticket"])
        self.say({"__typename": "PullRequest", "number": 5})
        for number, words in ((5, "pull request"), (99, "no such Issue")):
            rc, out = self.check(self.sources(), given["ready"], number=number)
            self.assertEqual((rc, out["requirements"][6]["state"]), (1, "failed"))
            self.assertIn(words, out["requirements"][6]["reasons"][0])

    def test_an_unknown_project_and_a_bad_number(self):
        self.assertIn("no project", self.check(ref="nobody")[1]["error"])
        for number in ("0", "-1", "1x", "1\n", "9" * 12):
            self.assertEqual(self.w.run("tickets", "check", "--project", "alpha", f"--issue={number}").returncode, 2)

    def test_the_text_output(self):
        self.say(title="Hostile", body=body(before="\x1b[31m"))
        p = self.w.run("tickets", "check", "--project", "alpha", "--issue", "12", SHIM_GITHUB=str(self.file))
        self.assertEqual(p.returncode, 1)
        for part in ("ticket #12 of 'alpha': not eligible", "  met      identity", "  failed   issue: ", "  unproved ticket-approval: ", "stored nowhere"):
            self.assertIn(part, p.stdout)
        self.assertNotIn("\x1b", p.stdout)
        self.assertNotIn("Hostile", p.stdout)  # nothing of the text of an Issue: it is untrusted


class Dependencies(Case):
    def setUp(self):
        super().setUp()
        self.given = self.everything_approved()
        self.rec = self.record()

    def closed(self, number=3, merge=None, reason="COMPLETED", merged=True, base="main", repo=NODE, **changes):
        pr = {"id": f"PR_{number}", "merged": merged, "baseRefName": base, "baseRepository": {"id": repo} if repo else None, "mergeCommit": {"oid": merge or self.head()} if merged else None}
        return issue(number, state="CLOSED", stateReason=reason, closedByPullRequestsReferences={"totalCount": 1, "nodes": [pr]}, **changes)

    def depends(self, *issues, on=("#3",), state="met", words="", **changes):
        """What is asked and found out for these answers of GitHub. `whole` does it with the command."""
        self.say(*issues, **{"body": body(depends="\n".join(f"- {d}" for d in on)), **changes})
        env = self.w.env(SHIM_GITHUB=str(self.file))
        commit, there = intake.read(self.rec, 12, env)
        facts, problems = intake.facts(there, NODE)
        self.assertEqual(problems, [])
        wrong, unknown = intake.dependencies(self.rec, facts, there, commit, env)
        self.assertEqual("failed" if wrong else "unproved" if unknown else "met", state, (wrong, unknown))
        self.assertIn(words, "; ".join([*wrong, *unknown]))

    def whole(self, *issues, **expected):
        self.say(*issues, body=body(depends="- #3"))
        self.empty()
        self.publish(self.draft())
        self.publish_ticket(self.ticket_draft())
        _, out = self.check(self.sources(), self.given["ready"])
        self.assertStates(out, **expected)
        return out

    def test_met_by_a_merge(self):
        self.assertEqual(self.whole(self.closed())["ticket"]["depends_on"], [3])
        self.whole(issue(3), dependencies=("failed", "#3 is open"))
        self.whole(self.closed(merge="1" * 40), dependencies=("unproved", "cannot be told"))

    def test_not_met(self):
        side = self.w.git("commit-tree", "HEAD^{tree}", "-m", "elsewhere", cwd=self.repo)
        test_merge = self.closed(merged=False)
        test_merge["closedByPullRequestsReferences"]["nodes"][0]["mergeCommit"] = {"oid": self.head()}
        for words, dep in (("#3 is open", issue(3)), ("not as completed", self.closed(reason="NOT_PLANNED")), ("no pull request", self.closed(merged=False)), ("no pull request", test_merge), ("no pull request", self.closed(base="develop")),
                           ("no pull request", self.closed(repo="R_fork")), ("no pull request", self.closed(repo=None)), ("not in the commit", self.closed(merge=side)),
                           ("no pull request", issue(3, state="CLOSED", stateReason="COMPLETED")), ("pull request, not an Issue", {"__typename": "PullRequest", "number": 3})):
            with self.subTest(words):
                self.depends(dep, state="failed", words=words)
        self.github[NODE]["issues"].pop("3")
        self.depends(state="failed", words="#3 does not exist")

    def test_all_of_them(self):
        self.depends(self.closed(3), issue(4), issue(5), on=("#3", "#4", "#5"), state="failed", words="#4 is open; #5 is open")

    def test_what_cannot_be_told(self):
        self.depends(self.closed(merge="1" * 40), state="unproved", words="cannot be told")
        dep = self.closed(merged=False)
        dep["closedByPullRequestsReferences"]["totalCount"] = 60
        self.depends(dep, state="unproved", words="not all of its pull requests")
        pr = dep["closedByPullRequestsReferences"]["nodes"][0]
        for change in ({"totalCount": 0}, {"totalCount": 2, "nodes": [pr, pr]}, {"nodes": [{**pr, "merged": True, "baseRepository": {}}]}, {"nodes": [{**pr, "merged": "yes"}], "totalCount": 1}):
            bad = self.closed()
            bad["closedByPullRequestsReferences"].update(change)
            self.depends(bad, state="unproved", words="incomplete")
        for commit in (None, {"oid": "main"}):
            bad = self.closed()
            bad["closedByPullRequestsReferences"]["nodes"][0]["mergeCommit"] = commit
            self.depends(bad, state="unproved", words="cannot be told")
            good = self.closed(4)["closedByPullRequestsReferences"]["nodes"]
            bad["closedByPullRequestsReferences"].update(nodes=[*bad["closedByPullRequestsReferences"]["nodes"], *good], totalCount=2)
            self.depends(bad)  # another one proves it

    def test_an_answer_of_another_kind(self):
        rec, facts = self.record(), {**self.ticket_facts(), "depends_on": [3]}
        self.assertEqual(intake.dependencies(rec, facts, issue(), None, self.w.env()), ([], ["there is no commit to look for their merges in"]))
        given = {k: self.closed()[k] for k in ("__typename", "number", "state", "stateReason", "closedByPullRequestsReferences")}
        for change, met in (({}, True), ({"__typename": "PullRequest"}, False), ({"number": 4}, False)):
            with unittest.mock.patch.object(intake, "ask", lambda *a, change=change: {"i3": {**given, **change}}):
                self.assertEqual(intake.dependencies(rec, facts, issue(), self.head(), self.w.env()) == ([], []), met, change)

    def test_a_shallow_checkout_proves_no_absence(self):
        old = self.w.git("rev-parse", "HEAD~1", cwd=self.repo)
        self.depends(self.closed(merge=old))
        (self.repo / ".git/shallow").write_text(self.head() + "\n")
        with unittest.mock.patch.object(intake, "ask", lambda *a: {"i3": {k: self.closed(merge=old)[k] for k in ("__typename", "number", "state", "stateReason", "closedByPullRequestsReferences")}}):
            wrong, unknown = intake.dependencies(self.record(), {**self.ticket_facts(), "depends_on": [3]}, issue(), self.head(), self.w.env())
        self.assertEqual((wrong, len(unknown)), ([], 1))

    def test_a_block_set_on_github_counts_too(self):
        def blocked(*numbers, total=None, repo=NODE):
            return {"blockedBy": {"totalCount": total or len(numbers), "nodes": [{"number": n, "repository": {"id": repo}} for n in numbers]}}
        self.depends(issue(3), on=("none",), state="failed", words="#3 is open", **blocked(3))
        self.depends(self.closed(3), on=("none",), **blocked(3))
        self.depends(on=("none",), state="failed", words="another repository", **blocked(3, repo="R_other"))
        self.depends(self.closed(3), on=("none",), state="unproved", words="not all", **blocked(3, total=2))
        self.depends(self.closed(3), on=("none",), state="unproved", words="not all", **blocked(3, 3))  # two, and one of them twice

    def test_the_second_question_can_fail_alone(self):
        self.whole(self.closed())
        real = intake.ask

        def ask(query, *a):
            if "closedByPullRequestsReferences" in query:
                raise intake.Unanswered("GitHub gave no answer")
            return real(query, *a)
        with unittest.mock.patch.object(intake, "ask", ask):
            _, out = self.check(self.sources(), self.given["ready"])
        self.assertStates(out, dependencies=("unproved", "no answer"))


class Commit(Case):
    """The files of a commit, laid out to be looked at by what looks at a checkout."""

    def lay(self, *entries):
        """A commit made of (mode, type, path, content), also of paths that git itself would not add."""
        lines = b""
        for mode, kind, name, content in entries:
            oid = self.blob(content) if kind == "blob" else content
            lines += f"{mode} {kind} {oid}\t{name}\0".encode()
        tree = subprocess.run(["git", "mktree", "-z", "--missing"], cwd=self.repo, input=lines, capture_output=True, env=self.w.env(), check=True).stdout.decode().strip()
        return self.w.git("commit-tree", tree, "-m", "x", cwd=self.repo), tree

    def blob(self, content):
        f = self.w.tmp / "blob"
        f.write_bytes(content)
        return self.w.git("hash-object", "-w", "--no-filters", str(f), cwd=self.repo)

    def seen(self, commit):
        return bootstrap.inspect_commit(self.record(), commit, self.w.env(), str(self.w.tmp))

    def test_the_same_as_the_checkout(self):
        self.write({"web/package.json": "{}", "deep/a/b/c/package.json": "{", ".github/workflows/ci.yml": "x", "ios/app/App.xcodeproj/project.pbxproj": "IPHONEOS_DEPLOYMENT_TARGET = 1;"})
        os.symlink("AGENTS.md", self.repo / "LINK.md")
        commit = self.commit("more")
        fd = os.open(self.repo, os.O_RDONLY)
        self.addCleanup(os.close, fd)
        self.assertEqual(self.seen(commit), bootstrap.inspect(self.record(), fd, self.w.env()))
        laid = self.w.tmp / "laid"
        laid.mkdir()
        bootstrap._lay_out(self.record(), commit, self.w.env(), laid)
        there = os.open(laid, os.O_RDONLY)
        self.addCleanup(os.close, there)
        self.assertEqual(bootstrap.discover(there), bootstrap.discover(fd))  # and everything else that discovery says
        self.assertEqual([p.name for p in self.w.tmp.glob("greenlight-plan-*")], [])

    def test_what_discovery_could_not_read_is_no_proof(self):
        commit, rec = self.head(), self.record()
        self.assertTrue(cli._onboarded(rec, commit, self.w.env(), str(self.w.tmp)).met)
        real = bootstrap.discover
        with unittest.mock.patch.object(bootstrap, "discover", lambda fd, gaps, unread: (unread.append("web"), real(fd, gaps, unread))[1]):
            self.assertEqual(cli._onboarded(rec, commit, self.w.env(), str(self.w.tmp)), ([], ["web cannot be read"]))

    def test_hostile_trees(self):
        outside = self.w.tmp / "outside"
        outside.mkdir()
        _, inner = self.lay(("100644", "blob", "x", b"planted"))
        for what, entries in (("a way out", [("40000", "tree", "..", inner)]), ("a repository", [("40000", "tree", ".git", inner)]), ("the same, on a disk that ignores case", [("40000", "tree", ".GIT", inner)])):
            with self.subTest(what):
                unread, _ = self.seen(self.lay(*entries)[0])
                self.assertIn("a path", " ".join(unread))
        commit, _ = self.lay(("120000", "blob", "A", str(outside).encode()), ("40000", "tree", "a", inner))  # through the link, where names ignore case
        self.seen(commit)
        self.assertEqual(list(outside.iterdir()), [])
        commit, _ = self.lay(("120000", "blob", "AGENTS.md", str(self.w.gitconfig).encode()), ("100644", "blob", "CLAUDE.md", b"@AGENTS.md\n"))
        agents = self.seen(commit)[1][0]
        self.assertEqual((agents.entry["action"], agents.read), ("skip", True))
        commit, _ = self.lay(("100644", "blob", "AGENTS.md", b"x" * (1 << 20) + b"x"))
        self.assertEqual(self.seen(commit)[1][0].entry["reason"], "is too large")

    def test_no_filter_and_no_remote_of_the_repository_runs(self):
        planted = self.w.tmp / "ran"
        script = self.w.tmp / "planted.sh"
        script.write_text(f"#!/bin/sh\necho ran >> {planted}\ncat\n")
        script.chmod(0o755)
        self.write({".gitattributes": "* filter=evil diff=evil\n", "main.go": "package main\n"})
        commit = self.commit("attributes")
        for k, v in {"filter.evil.smudge": script, "filter.evil.process": script, "diff.evil.textconv": script, "diff.evil.command": script, "diff.external": script, "log.showSignature": "true",
                     "gpg.program": script, "gpg.ssh.program": script, "core.fsmonitor": script, "core.sshCommand": script, "remote.evil.url": self.approvals, "remote.evil.uploadpack": f"echo ran >> {planted}; false", "remote.evil.promisor": "true",
                     "extensions.partialClone": "evil", "core.repositoryFormatVersion": "1", "core.pager": script}.items():
            self.w.git("config", k, str(v), cwd=self.repo)
        planted.unlink(missing_ok=True)
        self.say(commit=commit)
        self.check()
        missing = self.w.git("rev-parse", "HEAD:AGENTS.md", cwd=self.repo)
        (self.repo / ".git/objects" / missing[:2] / missing[2:]).unlink()
        _, out = self.check()
        self.assertIn("could not be looked at", out["requirements"][2]["reasons"][0])
        self.assertFalse(planted.exists())
        subprocess.run(["git", "cat-file", "-e", missing], cwd=self.repo, env=self.w.env(), capture_output=True, timeout=30)
        self.assertTrue(planted.exists())  # git alone does ask the remote, and so runs what the repository says


class Tools(Case):
    def test_objects_are_read_exactly(self):
        contents = [b"", b"\n", b"a\r\nb\r", b"x missing\n", bytes(range(256))]
        oids = [self.w.git("hash-object", "-w", "--no-filters", str(self.put(c)), cwd=self.repo) for c in contents]
        self.assertEqual(gitio.objects(oids, self.repo, self.w.env()), contents)
        with self.assertRaises(gitio.GitError):
            gitio.objects([oids[0], "2" * 40], self.repo, self.w.env())

    def put(self, data):
        f = self.w.tmp / "content"
        f.write_bytes(data)
        return f

    def test_a_commit_that_cannot_be_compared_is_no_addition(self):
        """`git diff-tree --stdin` leaves out a commit it cannot read, and says nothing."""
        self.publish(self.draft())
        real = gitio.read

        def read(args, repo, env, data=b"", **kw):
            rc, out = real(args, repo, env, data, **kw)
            return rc, out + b"1" * 40 + b"\n" if args[0] == "rev-list" else out
        ledger = approvals.Branch(self.approvals, self.head(self.approvals), PROTECTED, LEDGER)
        self.assertTrue(approvals._only_added(ledger, f"projects/{self.a}", self.w.env()))
        with unittest.mock.patch.object(gitio, "read", read), self.assertRaises(gitio.GitError):
            approvals._only_added(ledger, f"projects/{self.a}", self.w.env())

    def test_a_commit_graph_that_lies_is_not_asked(self):
        """The file is a cache in the clone. Whoever can write there could leave a commit out of the history."""
        head = self.commit("one more")
        middle, before = (self.w.git("rev-parse", f"HEAD~{n}", cwd=self.repo) for n in (1, 2))
        self.w.git("commit-graph", "write", "--reachable", cwd=self.repo)
        graph = self.repo / ".git/objects/info/commit-graph"
        data = bytearray(graph.read_bytes())
        at = {bytes(data[i:i + 4]): int.from_bytes(data[i + 4:i + 12], "big") for i in range(8, 8 + 12 * data[6], 12)}  # its table of chunks
        names = [bytes(data[i:i + 20]).hex() for i in range(at[b"OIDL"], at[b"CDAT"], 20)]
        parent = at[b"CDAT"] + 36 * names.index(middle) + 20
        data[parent:parent + 4] = (0x70000000).to_bytes(4, "big")  # no parent
        graph.chmod(0o644)
        graph.write_bytes(data)
        lied = subprocess.run(["git", "merge-base", "--is-ancestor", before, head], cwd=self.repo, env=self.w.env(), capture_output=True)
        self.assertNotEqual(lied.returncode, 0)
        self.assertTrue(approvals.descends(self.repo, head, before, self.w.env()))

    def test_shapes_are_closed(self):
        shape = {"a": int, "b": [str], "c": {"d": (str, type(None))}, "e": bool}
        good = {"a": 1, "b": ["x"], "c": {"d": None}, "e": True}
        self.assertTrue(approvals.fits(good, shape))
        for bad in ({**good, "a": True}, {**good, "b": [1]}, {**good, "b": "x"}, {**good, "c": {}}, {**good, "c": None}, {**good, "e": 1}, {**good, "f": 1}, {k: v for k, v in good.items() if k != "a"}, [], None):
            self.assertFalse(approvals.fits(bad, shape), bad)


del ApprovalCase

if __name__ == "__main__":
    unittest.main()
