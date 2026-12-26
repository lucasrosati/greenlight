# Verification of a commit (C2)

Whether the commit that a run made does what its ticket asks for. Commands, reports and files decide it, and no opinion of a model does. The rules are in the spec: [Verification](spec/v1.md#121-verification), and why they are so in [ADR-0011](adr/0011-verification-is-of-a-commit-and-by-approved-commands.md).

**It is in shadow mode, and nothing uses it yet.** It is a part of the core (`checks.py`, `verification.py`) that no command calls. No host has anything to run a check with ([`runner()`](#what-a-host-has-to-have), until #47), and no ticket can be approved yet ([tickets.md](tickets.md)).
So on a real host nothing can be started, and nothing can be `VERIFIED`. It was built and tested with synthetic projects.

## What can run

Only what the [configuration](policy.md) of the project names, in a profile or in the overrides, under `add_verification`, with up to 32 in each:

```json
{"schema_version": 1, "project_id": "prj_…", "restrict": {"add_verification": [
  {"id": "unit", "adapter": "tests", "argv": ["npm", "test", "--", "--reporter=junit", "--outputFile={evidence}/report.xml"], "cwd": ".", "timeout_s": 600},
  {"id": "types", "adapter": "command", "argv": ["npm", "run", "typecheck"], "cwd": ".", "timeout_s": 300}
]}}
```

| Field | What it is |
|---|---|
| `id` | small letters, digits and `-`. The same one with another content in another layer is a conflict. Tickets name it ([below](#which-check-shows-which-criterion)), but for one called `none` |
| `adapter` | how its end is read ([below](#how-a-check-is-read)) |
| `argv` | the program, by a **name** that the host knows and never by a path, and its arguments, as they are. No shell reads them, unless that is the program. `{evidence}` stands for the directory where it can leave its report. It can have spaces: inside of a shell, put it in quotes |
| `cwd` | a directory of the project. No link is followed to it |
| `timeout_s` | at most what the ticket has (`limits.task_timeout_s`), which is also the most for all checks together |

- **A layer can only add checks**. There is no way to write a removal, and a configuration that drops or changes one is less restrictive than the one before it, which is refused ([policy.md](policy.md#unauthorized-changes)).
- **A check gives no permission.** That commands may run on this host is the capability `verify-local`, and pictures also need `playwright` or `ios-simulator`. Only a profile that is shipped has those, and a check without them is refused. `generic` has none, so it can have no check.
- **An older Greenlight refuses a project that has checks**, also the dashboard of an older checkout: it does not know the key. Update it first.
- `config apply` prints every check as it is, because it is a part of `effective_config_hash`, and so of what a person approves.
- **What Bootstrap discovers in a repository is no command**, and neither is a script in a `package.json` that nobody named here. Whoever names `npm test` runs what the commit says that it is: that is the code of a worker, and the reason why no host has a runner before #47.

## How a check is read

| Adapter | `PASS` | `FAIL` | `SKIPPED` | `UNKNOWN` |
|---|---|---|---|---|
| `command` | it ended with 0 | with 1 to 125 | | with anything else |
| `tests`: a JUnit report in `{evidence}/report.xml`, which nearly every test program can write | at least one test, and all passed | anything in it says that something failed or had an error, whatever else is wrong with the report and with the end of the program | something was skipped or not run, and nothing failed | no report, one that cannot be read or contradicts itself, no test in it, a program that ended with an error or was ended although nothing failed, or a test that passed only when it was tried again |
| `pictures`: `{evidence}/picture.png`, taken once at the commit that the work began with and once at the one that is verified | there are both, and each is a PNG with all of its parts | | | not so |

For all of them: what Greenlight ended is `UNKNOWN`, because that can be why something failed. Its time was over, it printed more than 8 MiB, or the disk was getting full. So is what could not be started, what something else ended, and what nobody saw end. Only a report that shows a failure counts also when something else ended the program.

### Reports of tests

What a report says counts only if the program ended without Greenlight. It is only counted, and one of more than 8 MiB, one that is a link and one that defines names of its own (a `<!DOCTYPE`, but not one that a test printed) is none.

**The format** is this, and nothing else is guessed:

| Where | What can be in it |
|---|---|
| the document | one `<testsuites>` or one `<testsuite>` |
| a suite (both names mean the same) | suites, `<testcase>`, results, and what is besides |
| `<testcase>` | results, and what is besides |
| results | `<failure>`, `<error>`, `<skipped>`, `<flakyFailure>`, `<flakyError>`, `<rerunFailure>`, `<rerunError>`, with anything in them |
| besides | `<properties>`, `<system-out>`, `<system-err>`. It does not matter what is in them, but for a result, which counts wherever it is, and a test or a suite, which the format does not have there |

**Any other element directly in a suite or in a test makes the report `UNKNOWN`**, because it can be a result: PHPUnit has written `<warning>`, for example. An element with a prefix is another one too. A test or a suite where the format has none makes it `UNKNOWN` as well, at any depth.
Of the attributes only the ones below are read. Another one (`name`, `time`, `file`, `assertions`) changes nothing.

**A test passed only if nothing in it or about it says otherwise:**

| Says it | In a test, or in a suite |
|---|---|
| failed | `<failure>`, `<error>`; `status` or `result` is `fail`, `failed`, `failure` or `error`; of a suite `failures` or `errors` above 0 |
| skipped | `<skipped>`; `status` or `result` is `notrun`, `disabled`, `suppressed`, `skipped`, `skip`, `ignored` or `pending`; of a suite `skipped`, `skip` or `disabled` above 0 |
| tried again | `<flakyFailure>`, `<flakyError>`, `<rerunFailure>`, `<rerunError>`; of a suite `flakes` above 0 |
| nothing that can be gone by | `status` or `result` is another word than these and than `run`, `completed`, `passed`, `pass`, `success` or `ok`; a count that is no number; `tests` that does not agree, as below; an element that is not known; XML that ends or breaks in the middle |

Upper and lower case are the same in these words, and not in the names of elements.

**How many tests a suite says that it has**, in `tests`:

- **None said** is no contradiction. The tests that are there count.
- **A number** has to agree with what is there, also `0`, and also when it is too small. Suites can be in suites, and programs count them in two ways. For each suite one of them has to give the number:
  1. all tests in it, at any depth. So do PHPUnit, and the ones that have suites only directly in `<testsuites>`: pytest, jest-junit, Vitest, Playwright, mocha-junit-reporter, GoogleTest, Surefire. In a suite that has no suites in it both ways are the same;
  2. what is directly in it, where a suite that has tests counts as one. So does the test runner of Node.
- If neither does, the report is `UNKNOWN`. That is so for Catch2, which writes there how many assertions it made (if that is not by chance the number of tests), and for mocha-junit-reporter when it leaves out the pending ones (its option `includePending` brings them in). Use the adapter `command` for a program like that.
- The other counts are not compared with what is there. One above 0 can make the result worse, and none makes it better.

**A failure that was seen is not lost to anything else that is wrong**, also if the rest of the report cannot be read, unless Greenlight ended the program: what gives no answer can be asked again, and so a real failure could pass at the next try.

A picture has its parts in their order, each with its checksum, and all of its lines. That every program can show it is not proved. An interlaced one is not taken.

**That there are pictures of before and after shows no criterion.** What is on them is for a person to look at, and not for a [reviewer](review.md), who is not given any.

## The matrix

Each acceptance criterion of the ticket gets the worst result of the checks that show it, in this order: `FAIL`, `UNKNOWN`, `SKIPPED`, `PASS`. One that nothing shows is `UNKNOWN`, and so is one that only a picture shows, or that a check should show that there is not.

| All criteria and all checks | Status |
|---|---|
| `PASS`, and there is at least one of each | `pass` |
| one of them is `FAIL` | `fail` |
| if not, one is `UNKNOWN`, or there is no criterion or no check | `inconclusive` |
| if not, one is `SKIPPED` | `skip` |

These are words of `gate_status` in the v1 contracts, and only `pass` counts as success. A check that shows no criterion counts too: what worked before and does not now is a failure, whatever the ticket is about.

### Which check shows which criterion

The ticket says it, in its section `Verification`, with one line for each criterion ([the form](spec/v1.md#issues-that-are-tickets), [ADR-0012](adr/0012-the-ticket-says-what-shows-each-criterion.md)):

```text
- AC1 unit, types
- AC2 none
```

1. **Read:** Greenlight reads it as strictly as the rest of a ticket. A criterion without a line, a line without a criterion and a check that the configuration of the project does not have are refused before work is taken, and nothing is guessed.
2. **Approved:** the signed [approval of the ticket](spec/v1.md#approval-of-a-ticket) names the mapping as Greenlight read it. Another one ends that approval, also if it is changed back.
3. **Recorded:** right after that was compared with the approval, the claim writes it down in its own transaction, next to the criteria (`claim_checks`), where the core changes and deletes nothing. `shown_by()` reads it there.
4. **Used:** it is in the manifest, with the hash of the approval. A verification asks for the approvals of the claim again right before it.

- **An Issue names checks and brings none.** What `unit` runs is in the configuration, which is approved with the project.
- `none` is an answer too: no check shows this, and somebody has to look. The criterion is `UNKNOWN`, so no verification of that ticket passes, and nothing says `VERIFIED` of it.
- **No opinion of a model closes that**, by decision of the owner. The [reviewer](review.md) is not even asked before a verification passed.
- A run that was claimed before tickets said this has no mapping, and all of its criteria are `UNKNOWN`.
- **That a check shows a criterion is what the approver says.** Greenlight does not compare the two texts, and does not know which test inside of a check is about it.

## What is verified

**A commit, in a copy that has nothing else.** Each check gets a new directory next to the worktree with the files of the commit, and after it that is deleted. So nothing that only this worktree has helps: no file that git ignores (`node_modules`, `.env`, a build of before), nothing that is not committed, no `.git`, and nothing that another check left.
A check that needs dependencies has to install them itself.

- **The copy is what the commit names:** its files as git stores them, with the ends of lines that its own `.gitattributes` ask for. Other conversions (`ident`, `working-tree-encoding`, filters) are not made. A worker writes the `.git` of its worktree, so the commit is fetched into a repository of the core first, for which git works out the digest of everything that it gets. What is
  not there under its own digest is not there, and if the settings of the worktree are not those that it was made with, nothing is started. The attributes of the operator and of the system do not count either.
- A disk that takes two names of the commit for the same (`a/x` and `A/y` on most Macs) cannot have a copy of it, and there is no answer.
- Nothing in the worktree changes, not even the date of a file.
- A tree can name one large file any number of times. About how much a copy takes is worked out before it is written, also of work that is not committed: three times the size of its files, because git writes it as an object too and can make each end of a line longer, and a block for each file and directory. What git itself needs besides comes out of the 10 GiB that Greenlight always spares.
- What a check leaves in its copy is deleted with it. If the system does not let Greenlight delete something of it, that stays in `.<ticket>-<run_id>.verifying-…`, and a person can.
- A submodule is an empty directory in it, as in the worktree.

**Work that is not committed gets a diagnosis.** The same checks run in a copy of the files that are there, and the matrix is as useful to a person. But its status is never `pass`, its `head_sha` is `null`, it has no checkpoint and no phase, and what comes next is a person. No SHA is invented for it.

> Claude Code, as it is started today, edits files and runs no command, so it cannot commit ([providers.md](providers.md)). Until there is a step that commits its work, that work can only be diagnosed.

## The manifest

What the answer depends on, and nothing else. It is written down before the first check starts. The same facts give the same bytes: there is no time, no number of a process and no path that the core made. (The arguments of a check are in it as they were approved, before `{evidence}` is filled in.)

| Field | |
|---|---|
| `kind`, `schema_version` | `verification-manifest`, `2` (`1` did not name the approval of the ticket) |
| `project_id`, `run_id`, `ticket` (`issue`, `spec_hash`, `approval`), `attempt` | whose work it is |
| `base_sha`, `head_sha`, `checkpoint_id`, `fingerprint` | the commits, the `IMPLEMENTED` checkpoint and the digest of the worktree that goes with it ([checkpoints.md](checkpoints.md#what-is-in-it)) |
| `configuration` | `effective_config_hash`, `policy_hash`, `skills_hash` (of the [skills](skills.md) in it, or `null`), and `revision`: one that was changed and changed back has the same hashes, and is another one |
| `criteria`, `shown_by`, `checks` | what is asked, and how |
| `programs`, `environment`, `wrapper` | the SHA-256 of each program and of where it is, of the environment that the host gives, and of `HEAVY_WRAPPER`. The host is asked once, and that is used until the end; the programs are compared again right before each start |
| `rules` | the version of how a result is read and summed up: `2` since C2.1. What was verified by another one is verified again |

It is internal to the core. `schemas/v1` has no contract for it, and did not change.

**It holds for as long as the manifest that is made now is the same, and all of its evidence is what it was.** Both are worked out again each time that somebody goes by it. No record says "verified", so there is none that could be out of date. If the work, the configuration, a program, the environment or the rules are another one, it does not hold. If what changed is put back, it holds again, but for a revision of the configuration.

## Evidence

In `$GREENLIGHT_HOME/artifacts/<project_id>/<run_id>/evidence/`, each file under its own SHA-256, readable for this user only. The ledger has its `sha256`, its `bytes`, its `kind`, and the `commit` that it is of.

| Kind | What is in it |
|---|---|
| `result`, one for each check | whose it is (project, run, verification, manifest, check), the result, counts (of the tests by what each says of itself), how each start of it ended and how long it took, how much it printed, the digest and the size of its report, and its pictures by their digests |
| `before`, `after` | a picture, only if it is one as said above, and not larger than about 8000 by 8000 points |

**Not kept:** what a check printed, the text of its report with the names of its tests and their messages, the environment. Each of them can have a secret in it. So the reason for a failure is found by running the check, not in the evidence. In the Journal there are only numbers and known words.

The result names whose it is, so the evidence of another verification, run or project is none for this one, although its digest is right.

## What is recorded

- `verifications`: the manifest, before anything starts. `verification_ends`: the status, the result of each check and its evidence. Both are only added to. The matrix is not recorded: it is worked out from the checks whenever it is read, and has to give the status that is recorded.
- The event [`gate.decision`](journal.md): the gate, `shadow` or `diagnosis`, the status, the hash of the manifest and how many criteria passed, failed, are unknown and were skipped.
- **The checkpoint `VERIFIED`**, only when a verification of a commit passed, in the same transaction as its end and its event: all, or nothing. It says `gates.verification: pass`, no pending criteria, and what ran with the digest of its result. No other checkpoint speaks of a verification: one of an interruption or a block says `not_run`, because nobody looked for it whether the last one still holds. `authorizes_transition` is `false`. The core does not go by it, but by the manifest and the evidence.
- The phase `VERIFYING`, when the verification of a commit begins ([the table](spec/v1.md#history-phase-and-end)). It does not say with what result.

## What comes next

`resume` ([checkpoints.md](checkpoints.md#how-a-run-goes-on)) says it, from what is there:

| | Phase | `next` |
|---|---|---|
| no verification of exactly this yet | `IMPLEMENTED` | `verify` |
| it passed, and holds | `VERIFYING` | `review` ([review.md](review.md)) |
| it failed | `VERIFYING` | `person` |
| it gave no answer, or something was skipped | `VERIFYING` | `verify` again, up to `limits.max_attempts` times in all, and then `person` |
| it was a diagnosis | `IMPLEMENTED` | `person` |
| it does not hold any more, because its evidence is not what it was | `IMPLEMENTED` | `verify`, as often in all as said above, and then `person` |
| it does not hold any more, because something else that it depends on is another one | `IMPLEMENTED` | `verify`: that is another question |
| the work was changed | `IMPLEMENTING` | `implement` |

- **A failure is an answer.** The same is not asked again until it passes. Another commit, configuration or program is another question.
- **A failure starts nothing.** Whether another attempt follows is for a person while this is in shadow mode, and another attempt is refused for as long as the work is as it was left.
- The approvals of the claim are asked for right before it, because to run what a worker wrote is an effect. That a verification passed gives none.

## Limits and interruptions

A check runs as a session of B3 does ([providers.md](providers.md)): the same supervisor, the same limits for its time, output, files and the disk, and the lease of the project until it is proved that nothing is left of what it started. `HEAVY_WRAPPER` of the operator (an absolute path and arguments) is put before every check. It has to end as the command ended: Greenlight sees no other end, so a wrapper that ends with 0 when it did not run the command hides that. `LOAD_CHECK` is asked once, before the first one, as the approvals are: a verification is one effect, and all of it has no more time than an attempt. Before each check the configuration is compared with the one of the claim again.

If whoever verifies is gone, the supervisor ends the check. The next one who holds the project deletes the copy and writes down how it ended: it failed, if one of its checks had failed by then, and gave no answer if not. Then it can begin again. If it cannot be proved that nothing is left, a person has to look and to confirm it ([leases.md](leases.md)). A run is not closed while a verification has no end.

If something that it depends on is changed while it runs, what passed is `inconclusive`. If the evidence of a check is gone before the end, that check is `UNKNOWN`. What failed did fail, also if Greenlight itself fails, or is killed, after that: what a check said is kept as soon as it is known. Only a kill in the moment between the end of a check and that takes it away. No check begins when the time is over.

## What a host has to have

`runner()` gives the program of each name that a configuration can use, by its absolute path, and all of the environment of a check. A program has to pass the same rule as `git` ([registry.md](registry.md)): nobody else can change it, and it is not in a repository.

It gives nothing today. A check is what a worker wrote, under the account of whoever runs Greenlight, who can write the ledger, read their own files and use their credentials. Until that code runs apart from both, and that is proved ([ADR-0009](adr/0009-controller-and-workers-are-separate-identities.md), #47), nothing starts. #41 and #44 stand before that too.

## For the Eval Engine (phase D), and the reviewer

Both come after a verification, and never in its place. The reviewer is built ([review.md](review.md)). What they can go by:

| | |
|---|---|
| When | `resume` says `review`: a verification holds now. An event or a checkpoint that says so is not enough |
| What it is of | `verification.of(db, run_id)`: the manifest, the matrix and the evidence of each. `manifest_hash` names all inputs at once: an eval result that names it, and the hashes of its own inputs (suite, dataset, model, prompt, grader), is of exactly that commit |
| Its own evidence | the same store and the same rule: by SHA-256, with size and commit, for each project and run on its own, read again when somebody goes by it |
| Its own gate | `gates.eval` and `gates.review` of the checkpoint and `gate.decision` of the Journal exist in v1. Each has its own status, and none changes the one of `verification` |
| What it cannot do | turn `fail`, `inconclusive` or `skip` into `pass`, or a criterion that is `UNKNOWN`, `FAIL` or `SKIPPED` into `PASS`; add a criterion that it met, or be an adapter: those are read by rules, and an opinion of a model is none |

An eval that is deterministic, for example a program with a threshold, can be a check with the adapter `command` today. One that asks a model is a gate of its own.

## Limits

- A copy that takes longer to make than a lease lasts (120 s) gives no answer: the holder was late. No attempt can begin in a worktree that takes as long to look at either ([ADR-0010](adr/0010-history-phase-and-end-are-three-things.md)).
- A copy is no sandbox. A check can read whatever this account can, also through a link that is in the commit.
- **The result is as good as the checks.** A worker writes the tests too, and a test can say anything. What it can do is bounded, what it says is not: that is what the reviewer and a person are for.
- What shows each criterion is compared with the signed approval before work is taken, and not again when a verification starts. That has to come before the first real run (#79).
- Whoever can write in the database and in the evidence can write a verification that adds up. That is #47 again. It would still give no approval, and nothing goes on because of it.
- A program is compared by its own file. A script that starts another program, or one that loads libraries, can change without that file. The environment is given by the host, and what is in its directories (a cache in `HOME`) is not compared.
- No file can be locked against other programs of this user. What is changed in the moment between the last look and the record is found by whoever goes by it next, who looks again ([ADR-0010](adr/0010-history-phase-and-end-are-three-things.md)).
- A check that fetches dependencies depends on what is out there. Its lock file is in the commit, and more than that is not proved.
- The time of a check is counted from when the supervisor starts it, so the last one can end a moment after the time for all of them.
- `sha256` repositories have no checkpoint in v1, and so no verification.
