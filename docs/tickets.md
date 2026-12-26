# Tickets (B1)

`tickets check` reads one GitHub Issue and says whether work could be taken for it **now**, and why not. It takes no work, starts no agent, writes nothing (not in the
Registry, a repository or GitHub), and its answer counts for nothing later. The rules are in the spec: [eligibility](spec/v1.md#eligibility-for-tickets) and
[tickets](spec/v1.md#issues-that-are-tickets).

```bash
bin/greenlight tickets check --project my-app --issue 12 [--json]
```

**Today it never says "eligible".** That needs signed approvals and the proof that workers are kept apart from what approves. Greenlight has nowhere to read either from until the
owner sets it up ([spec §17](spec/v1.md#17-open-questions-for-the-owner)), and it cannot store a `READY` project. The rules are exercised in the tests, with synthetic ledgers and keys.

## What it looks at

| Requirement | Met when |
|---|---|
| `identity` | the checkout is the registered repository, checked now with GitHub, and the identity is not provisional (#31) |
| `bootstrap` | no apply or rollback is unfinished |
| `onboarding` | it is `verified`, and the same check passes on the commit that GitHub gives for the base branch. The files of the checkout do not count |
| `configuration` | the applied configuration is the one the policy, the profile and the overrides give now |
| `project-state` | the project is `READY` and not blocked |
| `project-approval` | the [approval of the project](spec/v1.md#approval-of-a-project) in use on this host is in force |
| `issue` | the Issue is an open ticket of that repository, in the form below, and names only checks that the configuration of the project has |
| `dependencies` | every Issue it depends on was closed as completed by a pull request merged into the base branch, and that merge is in the commit the work would start from |
| `ticket-approval` | the [approval of the ticket](spec/v1.md#approval-of-a-ticket) is in force. It is not the one of the project, and neither replaces the other |

Each is `met`, `failed` (something was read, and it is not as it has to be) or `unproved` (it could not be read, or nothing proves it), with every reason.
Exit codes: `0` eligible; `1` a requirement failed; `2` none failed, and something is unproved.

If the commit is not in the checkout, run `git fetch` there. Greenlight asks GitHub questions through `gh`, and never fetches.

## Writing a ticket

```markdown
## Acceptance criteria
- AC1 The command lists every project.
- AC2 An unknown project is refused.

## Verification
- AC1 unit, types
- AC2 none

## Depends on
- none
```

- `Verification` has one line for each criterion: the checks that show it, by their `id` in the configuration of the project ([`config show`](policy.md)), or `none`. Then nothing but a person can say that the criterion is met, and no verification of this ticket passes
  ([verification.md](verification.md#which-check-shows-which-criterion)). Plain words, as above: no backticks and no colon. Any other section with that name is refused too, so call it something else.
- `Depends on` has `- #12` for each Issue of the same repository, or `- none`.
- Anything else can be in other sections. HTML outside of code, link definitions (`[name]: …`) and invisible characters are refused, because the page does not show them to whoever approves.
  So are underlined headings (use `#`), links in headings and code blocks inside a list or a quotation: where they end is easy to get wrong.
  `` `<name>` `` in backticks is fine. The approval is of the raw text, so targets of links and descriptions of images are part of it.
- Every edit ends an approval, also one that is undone, and also checking a box.
- Closing and reopening the Issue ends it too, whoever did it and why. Sign a new one after that. Closing alone does not, but nothing is taken for a closed Issue.
- When the history GitHub gives does not agree with the Issue, for example open and never reopened after it was closed, nothing is said about the approval: the answer is `unproved`.

## Limits

- One Issue at a time, by number. Choosing among Issues is a later phase. Taking the work and recording it is in [leases.md](leases.md), which no command uses yet.
- "Eligible" does not say that the work is free: it does not look at who has the lease of the repository, or whether another run is at work on the host. A claim does.
- Dependencies between repositories are refused. Two Issues that depend on each other just wait for each other: each says that the other is open.
- A dependency that was merged, reopened and then closed by hand still counts as met: the old merge is there, and it is not asked whether it is older than the last reopening (#41). This has to be solved before the first real run.
- It believes the history that GitHub gives when it is consistent. If GitHub gives a whole older state of an Issue, nothing in the answer shows it. That is one reason why a run will ask again before each effect.
- It trusts the objects in the `.git` of the checkout, as git does. Their history is read without replaced objects, grafts, commit-graph files or fetches.
- Nobody can yet give Greenlight a ledger, approvers, a proof of isolation, or what GitHub says about the protection of a branch.
