# Bootstrap: discover, plan and apply (P3, P4)

Onboarding a repository starts by looking at it. For one **registered** project, Greenlight observes the
stack and the tools, recommends a profile with its evidence, and prints a plan of what onboarding would do
(spec v1 §3, §5). Discovering and planning are **read-only**: a plan is not stored, approves nothing and changes no
lifecycle. A plan is [carried out](#applying-a-plan-p4) only when the operator names its hash.

```bash
bin/greenlight bootstrap discover --project my-app [--json]            # what is there, what is missing
bin/greenlight init --project my-app --plan [--json]                   # the plan, when one profile is clear
bin/greenlight init --project my-app --plan --profile web-react@1      # the plan for the profile you decided
bin/greenlight init --project my-app --apply --plan-hash sha256:…      # carry out the plan you reviewed, or finish it
bin/greenlight init --project my-app --verify                          # record whether it is in place
bin/greenlight init --project my-app --rollback --plan-hash sha256:…   # undo its files
bin/greenlight bootstrap status --project my-app [--json]              # what was planned, what was done
```

Exit codes of `init --plan`: `0` a proposed plan; `1` blocked, waiting for a decision, or refused; `2` usage
or environment. `bootstrap discover` exits `0` even when the stack is ambiguous: that is an answer.
`--apply`, `--rollback` and `--verify` exit `0` when done or when there was nothing to do; `1` refused, stopped by a change
someone else made, or not verified; `2` usage or environment, a failed write included.

## What discovering and planning never do

- **Runs nothing of the project.** It starts only the sanitized `git` commands and the `gh api` identity lookup
  that `register` uses, from [trusted places](registry.md#programs-greenlight-runs). No script, package manager,
  compiler or `--version` probe; nothing is installed.
- **Writes nothing**, neither in the repository nor in `$GREENLIGHT_HOME`. The Registry and the effective
  configuration are read from the private temporary copy described in [registry.md](registry.md#storage).
- **Opens no `.env*` file.** Only the manifests listed below, `AGENTS.md` and `CLAUDE.md` are opened, and a
  symlink is never followed.
- **Repeats no content.** The output has only paths, digests, and names Greenlight already knows. Script
  bodies, dependency URLs, unknown dependencies and the text of an existing `AGENTS.md` are never printed.

Before reading, the checkout and its identity are checked again as in `doctor`. A project that no longer
matches its record is refused, and so is one that [could not be verified](registry.md#what-doctor-records) (exit code 2).

## Discovery

It looks at the top level and two levels below it, so `apps/web` is seen. Hidden directories, installed
packages, build output, `examples`, `fixtures` and `testdata` are left out. So is a directory with its own `.git`,
an `*.xcodeproj` included: it is another repository, no file of it is opened, and the plan says so.

| Ecosystem | Manifest | Commands |
|---|---|---|
| Node | `package.json` | scripts `build`, `lint`, `test`, `verify`/`validate`/`check`/`typecheck`, with the package manager of `packageManager` or of the lockfile |
| Python | `pyproject.toml`, `requirements.txt`, `requirements-dev.txt` | `build-system`, pytest, ruff or flake8, mypy, when the project shows it uses them; through `uv` or `poetry` when their lockfile exists |
| Go, Rust | `go.mod`, `Cargo.toml` | the toolchain's own; golangci-lint and clippy when configured |
| Flutter, Gradle, Xcode | `pubspec.yaml`, `build.gradle(.kts)`, `*.xcodeproj` | `flutter test`/`analyze`; `gradle build`/`test`; none for Xcode |
| Any | `Makefile` | targets with the names above |

Reported as missing, never fixed: a command for each of build, lint, test and verify, a lockfile, a CI workflow, a
remote, a commit on the base branch, and programs that are not on this host's `PATH`. Programs are only looked up.
Their versions are not checked, and neither is whether `pytest` or `ruff` is installed inside an environment.

## Recommendation

A profile is **recommended** only when every component points to the same one. Otherwise no profile is chosen:

- `ambiguous`: more than one profile fits, or one fits but something else could not be classified (an unknown
  library, a framework without a profile, an unsupported or invalid manifest, a symlink that is not to a file beside it);
- `unknown`: nothing points to a profile, as in an empty repository.

`questions` says what could not be classified.

`init --plan` then answers `needs-decision`, with every profile, its evidence, its capabilities and what
`config apply` would say about it. A human decides with `--profile`. The choice is not remembered.

`generic` is never a fallback. A configuration can only get tighter once applied ([policy.md](policy.md)), so
starting from `generic` would lock the project out of every other profile.

The profile of a plan comes from, in this order: `--profile`; the profile already applied; the recommendation,
in its newest version. A choice that differs from the evidence is kept and said in `notes`.

## The plan

A plan is `blocked` when the project is `BLOCKED` or when `config apply` would refuse the profile, and only a
`proposed` plan has a `plan_hash`. That hash is the `sha256:` of the canonical JSON of the `plan` object:

| Part | Binds |
|---|---|
| `project` | `project_id`, alias, checkout, base branch, repository identity |
| `profile`, `config` | profile name and version; current and proposed `policy_hash` and `effective_config_hash`, and with them the [skills](skills.md) in force; digest of the applied and of the proposed overrides |
| `discovery` | components, commands, gaps, recommendation, and the path and sha256 of each manifest read |
| `files` | for each file: action, exact text to write, and its digest before and after |

The same inputs give the same hash on any run and from any directory. The hash does not depend on time, on unrelated
files, on another project, on how the profile was chosen, or on the programs installed on the host.

`--apply` computes the plan again and refuses when the hash is not the one it was given. Any change to an input above
changes the hash.

### Files

| File | Change |
|---|---|
| `AGENTS.md` | a block between `<!-- greenlight:begin -->` and `<!-- greenlight:end -->`: the commands found and the rules for agents |
| `CLAUDE.md` | a line `@AGENTS.md` |

A skipped file is left alone, and only its digest is recorded when it could be read.
Actions are `create`, `modify` (append, or replace only the block), `unchanged` and `skip` (a symlink, a second hard link, not UTF-8,
damaged markers or CRLF inside the block, or too large). Existing text is kept. Once the files are written as shown, a new plan has nothing left to do.

The plan is an internal document of the core; `schemas/v1` is unchanged.

## Applying a plan (P4)

`init --apply --plan-hash` needs the complete hash of the plan you reviewed. Inside one operation on the project it checks
the checkout and its identity, computes the plan again, and refuses any other hash before writing. When the profile was
your decision, repeat the same `--profile`. The refusal does not print the current hash: a new plan has to be read.

- **What it writes.** In the repository, only the files the plan creates or modifies, `AGENTS.md` and `CLAUDE.md`. They are left
  uncommitted; git is not touched. In `$GREENLIGHT_HOME`, the manifest and, last, the configuration, by the rules of
  `config apply` and only if the overrides are still those of the plan. While a file is being replaced, `.greenlight-<operation>-<file>` exists beside it.
- **What it keeps.** The text outside Greenlight's block, permissions, group, ACLs and extended attributes. A new file gets
  the operator's umask, and its owner can always read and write it. A file with flags (`uchg`, `hidden`), of another user, or that an ACL protects from being replaced
  stops the plan before anything is written.
- **Edits made meanwhile.** The new file and the old one change places in one step, and the old one is looked at after that. If it is not
  what the plan expected, content or permissions, it goes back and the operation stops with the name of the file. Nobody sees half a file.
- **What was right already.** A file that already has the planned content when its turn comes is yours: it is reported as `kept`,
  and a rollback leaves it alone.
- **Again.** Applying the same plan again changes nothing, as long as its result is still there and Greenlight still has the same policy and skills in force. If you edited a file since, the
  plan is stale, and so it is if one was removed: make a new one. (When the files are again exactly as they were before the plan, and so is
  everything else, that plan is current again, and its hash applies it once more.) Text outside the block is yours, and a new plan keeps it.
- **One at a time.** `--apply`, `--rollback`, `--verify` and `config apply` on the same project exclude each other, through a file lock the
  kernel releases when the process ends. Other projects are not affected. `doctor` does not take it: if it blocks the
  project meanwhile, the operation does not finish.

### After an interruption

Each step is recorded in the Registry database before and after it is taken. If the process is killed or a write fails, the
operation stays **unfinished**: `onboarding.state` is `planned`, `bootstrap status` shows it, and there is no new plan until one of these:

- the same `--apply --plan-hash` again finishes it, if the inputs of the plan are still the same;
- `--rollback --plan-hash` undoes what was written.

Until then the project is not eligible for anything: `planned` is not `verified`, `--verify` is refused, and the lifecycle does not change.

What to do is decided from the content on the disk, compared with the digests of the plan. A file you changed, removed or put
back after Greenlight wrote it is not written again: the operation stops, and `--rollback` closes it. An interrupted rollback is
finished by the same command.

### Rollback

`--rollback` undoes the files of the last applied plan; repeated with the hash of the plan before it, that one too. Files the plan
created are removed. The others get back their exact content, with the permissions they have now.

Before it undoes anything, it looks at every file. If one of them changed since, **nothing** is undone. What counts as changed:

| File | Changed means |
|---|---|
| created by the plan | other content, or **other permissions**: mode, owner, group, file flags or ACL. Greenlight made the file, but its permissions are now your decision. Extended attributes that are not an ACL are not looked at, and go with the file. A file you made again with the same content and the same permissions cannot be told from Greenlight's |
| modified by the plan | other content, or a protection (flag, ACL) that keeps it from being replaced. Other permissions are kept, so they do not stop it |

The **configuration stays**. It can only get tighter ([policy.md](policy.md)), and going back would loosen it.

`--keep-changed` leaves the changed files as they are, undoes the rest and closes the operation. This also holds when a rollback was interrupted and is
repeated: a file changed in between is looked at again. A tool that writes the file anew, such as `git switch`, can also change its permissions.

#### What is guaranteed while someone else is writing

Greenlight's lock keeps other Greenlight operations out, not an editor or `chmod`. A change made while a rollback runs is found, or not, by when it is made.
With `--keep-changed`, "stops" below means that the file is kept and the rollback goes on:

| When the change is made | What happens |
|---|---|
| before the first look at the files | nothing is undone |
| after that look, before that file's turn | the rollback stops there. Files that had their turn before **are undone**, the changed one is not touched, and the rollback stays unfinished: `--keep-changed` closes it |
| between the last look at that file and the moment it is taken away | the file is looked at again once it is out of the way: a change of content, mode, owner, group, flags or ACL is found, and the file goes back. The rollback stops. If the file cannot go back, because the change was an ACL or a flag that forbids moving it, it stays beside as `.greenlight-<operation>-<file>`, and the message says so |
| after that second look, by a program that still has the old file **open** | **lost**, with the file that was replaced or removed. This is the only window for content and permissions |
| an extended attribute that is not an ACL, set between the copy of a modified file's attributes and its replacement | found by the file's change time, except in the instant between that check and the exchange: then it is **lost** |
| after the file's turn | kept: Greenlight does not look at it again, except to say that a repeated rollback finds it changed |

So a rollback is all or nothing only against changes made before it starts. A change made while it runs can leave some files undone and
others not, always recorded, and never with your content replaced silently outside of the two cases marked **lost**. The same holds for `--apply`.

### Three separate facts

| Fact | Where | Set by |
|---|---|---|
| the configuration was applied | `config.effective_config_hash` | `init --apply`, `config apply` |
| every artifact is in place | `onboarding.state`: `none`, `planned`, `applied`, `verified` | `verified` only by `init --verify` |
| a human approved it | `config.approved_hash` | nothing yet; always `null` |

`--verify` makes the plan again and passes only with positive evidence: both `AGENTS.md` and `CLAUDE.md` were read, and have what the plan would write now.
Approving a plan is not evidence. If the plan skips a file, applying it is fine and the file stays as it is, but the onboarding cannot be `verified`;
`init --plan` says so in its notes. One common case is a `CLAUDE.md` that is a link to `AGENTS.md`: replace the link with a file that has the line `@AGENTS.md`.

| Found | Recorded | Exit |
|---|---|---|
| both artifacts in place, the configuration is the current one | `verified` | 0 |
| an artifact missing, skipped or different; another configuration or identity | `applied`, also if it was `verified` | 1 |
| something that is there could not be read: an artifact, a manifest, a directory, `git`, GitHub, the policy, the overrides | nothing: the last result stays | 2 |

Overrides that were read and are not valid are a difference: they are not the ones that were applied.

A proven difference is recorded also when something else could not be read, and the message names both. A block of `AGENTS.md` that differs while discovery is incomplete, because a manifest
could not be read, is no proof, because the commands in it come from the manifests. `verified` says that the artifacts are there; whether the commands they name work is not tested.
A manifest that discovery does not use, because it is not valid, too large, or has another hard link, is a question of the plan, which you answered when you reviewed it; it does not stop the verification. If it became so later, the plan would write another block now, and that is a difference.
A new configuration takes `verified` back to `applied`. None of this blocks the project.

### The lifecycle is another dimension

None of these commands changes the lifecycle ([spec §5](spec/v1.md#5-project-lifecycle), [ADR-0006](adr/0006-lifecycle-and-onboarding-are-independent.md)). A project stays `REGISTERED`,
or `BLOCKED`, through its whole bootstrap; it is never `READY`, and nothing runs by itself. They do look at it: a `BLOCKED` project cannot be applied, and does not pass `--verify`;
it can be rolled back.

`verified` is not a permission. It says that the check passed at that moment. A project will be [eligible for tickets](spec/v1.md#eligibility-for-tickets) (B1) only if the same check passes again when
the work is taken, together with the other requirements.

### The manifest

`bootstrap_operations` and `bootstrap_events`, append-only tables of `greenlight.db`, hold each operation with its whole plan, and
each step. The text of your files is not stored, with one exception: when an older Greenlight block is replaced, that block, so
that it can be put back. The tables serve recovery only. They are not the [Event Journal](journal.md), which tells of each revision that an operation makes.

## Limits

- Detection works by known names and declarations, so a stack can be misread. Gradle, Xcode and pubspec files are not
  parsed, only searched, so an invalid one is not noticed. The plan shows the evidence for a human to check.
- Components more than two levels down are not seen, and neither are directories with the names left out above.
- Package aliases (`"x": "npm:express@5"`, `package = "axum"`) are not resolved.
- Uncommitted files count: discovery reads the working tree, not a commit.
- No CI workflow is generated; its absence is only reported.
- Reading takes a moment. A file changed meanwhile gives a plan that is already stale, which `--apply` refuses.
- What a change made by someone else at the same moment can lose is in [Rollback](#what-is-guaranteed-while-someone-else-is-writing).
- The exchange needs `renameatx_np` (macOS) or `renameat2` (Linux) and a filesystem that supports it, such as APFS, ext4, XFS or Btrfs.
  Elsewhere the first write fails and the original stays; `--rollback` closes the operation.
- Files are flushed with `fsync`. macOS can keep them in the drive's cache for a while, so a power cut is covered less well there than
  a killed process.
- Whoever can write to the authorized root or to `$GREENLIGHT_HOME` as the same user is trusted, as everywhere in v1 (spec §12).
