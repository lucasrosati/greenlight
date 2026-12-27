# Review by somebody who did not write it (C3)

After the checks of a commit passed, a model that did not write it reads the change, and says whether something has to be settled before a merge. The rules are in the spec: [Review](spec/v1.md#122-review), and why they are so in [ADR-0013](adr/0013-a-reviewer-has-no-tools-and-its-answer-is-an-opinion.md).

**It is in shadow mode, and nothing uses it yet.** It is a part of the core (`review.py`, `opinions.py`) that no command calls. No host has a reviewer (`providers.reviewers()`), and none is started before workers and reviewers have identities of their own (#47). #41, #44, #77 and #79 stand before the first real run too.
It was built and tested with a simulated reviewer. No model has been asked anything by it.

## Who reviews

- **The provider that the approved configuration names** as `agents.reviewer`: Codex by default, when Claude Code implements. If this host has none for it, there is no review. No other one takes its place.
- **Never one that implemented a part of this work.** The policy refuses a configuration where both are the same, and the attempts of the run are looked at too.
- It is given the [skills](skills.md) that the configuration pins for the role `reviewer` at the stage `REVIEWING`, and no other text on how to work.

## What it can do

**Answer, and nothing else.** It has no tools, so it cannot read, edit, run or decide anything. This is how:

| | Claude Code | Codex |
|---|---|---|
| Started as | `claude -p --output-format json --restricted --strict-mcp-config --tools "" --permission-mode dontAsk --permission-prompts none --no-session-persistence --json-schema <form>`, and `--max-budget-usd` with a budget | `codex exec --json --sandbox read-only --ephemeral --ignore-user-config --ignore-rules --skip-git-repo-check --disable <each feature that gives it a tool> --output-schema <file> -` |
| Its answer | `structured_output` of the result | the text of its last `agent_message` |
| It did something else | a denied permission in the result | any item in what it prints that is not a message, a thought, a list of what to do or an error |

- It runs in an **empty directory** that is deleted afterwards. The worktree, the repository and a copy of either are not there. If it leaves something in it, its answer is no pass.
- The environment is exactly the one that the host set for the reviewer.
- The session has the supervisor, the limits and the lease of every other one ([providers.md](providers.md#limits-of-a-session)).

These options were read in the help of Codex 0.179.0 and Claude Code 2.1.358, and in their documentation. **They were not tried with a real session.** Whoever sets up the first host has to do that. A version of Codex that does not know one of the features ends with an error, and that is no answer.

## What it is given

One text on its standard input, and nothing else. The core makes it, and the same facts give the same bytes:

1. the skills;
2. what is asked, and the form of the answer;
3. the ticket: its title and body. Whoever asks for the review brings them, and they are refused if their digest is not the one that was approved;
4. what the verification says of each criterion;
5. the change between the base commit and the head, with 20 lines around each part. git makes it in a repository of the core, so nothing that a worker wrote in its `.git` or in `.gitattributes` hides a part of it.

- **Each line of the ticket and of the change is behind a mark** (`| `), so none of them can end its part or pass for an instruction of Greenlight. A character that is not shown is written out as `\u{202e}`.
- **A change is never cut, and nothing in it is passed over.** Nobody is asked, and a person has to look, if all of it together is more than 1 MiB, if the files that are different have more than 8 MiB before and after, if git needs more than a minute to compare them, or if a part of it cannot be shown: a file with a byte 0 in it, such as a picture, or a submodule.
- What is not in the change is not there: the reviewer does not see a file that nobody changed.

## The answer

```json
{"schema_version": 1, "receipt": "<from the last line of the question>", "verdict": "FAIL", "findings": [
  {"severity": "high", "title": "…", "file": "src/list.ts", "line": 12, "scenario": "…", "recommendation": "…"}]}
```

| Field | What it is |
|---|---|
| `receipt` | 16 characters that only the last line of the question has. They are the beginning of the digest of all that comes before it, and that names the manifest. So an answer with them is to exactly this question, and by somebody who was given the end of it |
| `verdict` | `PASS`: nothing has to be settled before a merge. `FAIL`: something has to be. `UNKNOWN`: it cannot tell |
| `findings` | up to 50, also with `PASS` |
| `severity` | `critical` and `high` have to be settled before a merge, `medium` and `low` do not |
| `file`, `line` | a file of either commit, or `null`; a line only with a file. Whether the line is the right one is not looked at |
| `title`, `scenario`, `recommendation` | one line of up to 200 characters, and twice up to 2000 |

It is closed: a key more or less, another word or a longer text, and it is no answer. Nothing is corrected or guessed at.

### What counts

| | Status |
|---|---|
| `PASS` without anything to settle, within all limits, and all that it depends on is still the same | `pass` |
| `FAIL` with something to settle, within all limits | `fail` |
| everything else: no answer, one that is cut off, in another form, without the right receipt or about a file that is not there; one that contradicts itself; `UNKNOWN`; a session that was ended, or ended with an error; more used than allowed, or a budget and no word of what was used; a tool that was used | `inconclusive`, which is `UNKNOWN` |

**That something is wrong is not lost.** If anything in an answer says so, a verdict `FAIL` or a finding that has to be settled, a person looks, also if the answer counts for nothing for one of the reasons above. It is not asked again. It is heard in everything that the session printed, also in an earlier message, in one of a session that failed, and in what came before the limit for what may be printed. What was found is kept then too, if it is in the form and has the receipt: everything once, what has to be settled first, and 50 findings at most.

## After the verification, and never in its place

- A review begins only if `resume` says `review`: a verification of exactly this commit passed, and its manifest and evidence hold now. That one is reviewed, which need not be the last one that was made. That is looked at again right before the session, after it, and in the transaction that writes down a pass.
- **It reads the verification and changes nothing in it.** No verdict changes a result, a criterion or a checkpoint of it. A verification that did not pass is not reviewed, so no opinion can stand in for it.
- If the verification does not hold any more, neither does the review.

## The manifest

What the answer depends on, written down before the reviewer starts. The same facts give the same bytes.

| Field | |
|---|---|
| `kind`, `schema_version` | `review-manifest`, `1` |
| `project_id`, `run_id`, `attempt`, `ticket` (`issue`, `spec_hash`, `approval`), `project_approval` | whose work it is, and who approved it |
| `base_sha`, `head_sha`, `fingerprint` | the commits, and the digest of the worktree |
| `verification` | its number, the hash of its manifest, and its checkpoint |
| `configuration` | the hashes of the configuration, the policy and the skills, and the revision |
| `skills` | the hash of the manifest of the skills that it is given, and of their text |
| `reviewer` | the provider, and digests of its program, its environment and its arguments |
| `rules` | the version of what is asked and how an answer is read |

The ledger also has the digest and the size of the text that was given, and of the change in it (`asked`). Neither text is kept: both can be made again from what the manifest names.

It is internal to the core. `schemas/v1` has no contract for it, and did not change.

## What is recorded

| Where | What |
|---|---|
| `reviews`, `review_ends` | the manifest, what was asked, what it may use; then the status, the reason, what it said, how many findings of each severity, its usage and how the session ended. Both are only added to |
| the evidence of the run, as [for a verification](verification.md#evidence) | one file of the kind `review`: whose it is, the verdict and **the findings, with their text**. Only this user can read it, and it is compared by its SHA-256 whenever somebody goes by it |
| the [Journal](journal.md) | `gate.decision.review/1` and `usage.observed.review/1`: numbers, known words and hashes |
| the checkpoint `REVIEWED` | only for a pass, in the transaction in which that is recorded: all, or nothing. `gates` says `pass` for the verification and the review. `authorizes_transition` is `false` |
| the phase `REVIEWING` | that a review began, or that there is one of exactly this. Not with what result |

**The findings are the first text of a provider that Greenlight keeps**, by the decision in ADR-0013. It is bounded, in the form above, and nowhere else. A reviewer is asked not to quote a secret, and can do it all the same: so whoever shows a finding somewhere else has to decide about that first.
Its raw answer, its thoughts and the text that it was given are not kept. The supervisor writes the answer into a private file for the core, which deletes it when the end is recorded.

## What comes next

| | Phase | `next` |
|---|---|---|
| no review of this work yet | `VERIFYING` | `review` |
| it passed, and holds | `REVIEWING` | `person`: there is no step after it yet |
| something has to be settled | `REVIEWING` | `person` |
| it gave no answer, and nothing in it says that something is wrong | `REVIEWING` | `review` again, up to `limits.max_attempts` times for this change, and then `person` |
| the change is too large or cannot be shown | `REVIEWING` | `person` |
| the budget is used up, or is of something that the provider does not report | as it is | `person` |
| it does not hold any more: its evidence, the reviewer, the skills or the rules are not what they were | `VERIFYING` | `review`, as often in all as said above |
| the verification does not hold any more | `IMPLEMENTED` | `verify` |
| the work was changed | `IMPLEMENTING` | `implement` |

**A failure is of the work, and not of the reviewer.** It stays one for this commit under this approval, also for another program, another environment or no reviewer at all, and in another run that brings the same commit, whatever that one began with. Another commit is another question.

## Budget

`limits.budget` of the provider that reviews counts for its reviews: each one, all in this run, and all under this approval of the ticket. A review takes no attempt away from the implementation. If the change could not be given to anybody, nothing was used. Once a session is written down, what is not known counts for all that it was allowed, also if it never came to begin, as [for an attempt](providers.md#limits-of-a-session).

## Interruptions

The supervisor sees the end of the session and writes it down, also if Greenlight is gone. Whoever goes on reads that: **what said that something is wrong is recorded as that.** A pass is not: nobody looked whether everything was still the same, so it is asked again. So a failure is not lost with whoever asked. It would take a disk that cannot be written, or a supervisor that is killed too.
Until it is proved, or confirmed by a person, that nothing is left of the session, the repository stays taken, its directory is not deleted, and a run is not closed while a review has no end.

## For the Eval Engine (phase D)

| | |
|---|---|
| A finished review | `review.of(db, run_id)`: the manifest, what was asked, the status, the counts and the usage. `manifest_hash` names all inputs at once |
| What it found | `review.findings(store, run, r)`, only if the evidence is what it was |
| The same question again, for another model or skill | `opinions.asked()` makes the text, and `opinions.judge()` reads an answer. Neither starts anything, so a set of changes with known faults can be asked through them. `opinions.RULES` and the hash of the skills name the version |
| Its own gate | `gates.eval`. It changes neither the verification nor the review |

## For the Control Center (C4)

Built in #89: [dashboard.md](dashboard.md#reviews) has a table of reviews, their place in the timeline, and what they used.

- `review.of()` has all that a table needs without a text: status, reason, counts, usage. `None` for its `end` is a review that is going on, or that nobody ended.
- **The text of a finding is shown of synthetic projects only** ([ADR-0014](adr/0014-what-the-dashboard-may-show-of-github-of-evidence-and-of-a-model.md)). For a real one it needs #57 and an authorization of the owner for that project. It is a text and never HTML, and it comes only from `review.findings()`.

## Limits

- **It is an opinion.** A pass says that this model found nothing in what it was shown. It proves nothing, and a person decides.
- A change can try to talk the reviewer into something. The mark keeps texts apart, and does not keep a model from believing one. What it could reach that way is a pass that a person looks at, on a commit whose checks passed.
- It sees the change and not the whole repository, so it can miss what breaks somewhere else.
- That it has no tools is what the options of the provider say, and for Codex also what it prints. That the core enforces it needs #47.
- Two providers can have the same blind spot, and the one that wrote the work can be the better one at finding its faults.
- The approvals are asked for once, right before the only session of a review. What #78 says of the checkpoint `VERIFIED` does not hold here: `REVIEWED` keeps the commit of the ledger of its own review.
- What shows each criterion comes from the claim, as in a verification (#79).
- Making the change takes a copy of both commits, with the limits of [the copy of a verification](verification.md#limits).
