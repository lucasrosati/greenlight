# Bootstrap: discover and plan (P3)

Onboarding a repository starts by looking at it. For one **registered** project, Greenlight observes the
stack and the tools, recommends a profile with its evidence, and prints a plan of what onboarding would do
(spec v1 §3, §5). P3 is **read-only**: a plan is not stored, approves nothing and changes no lifecycle.
Applying it is P4, and there is no command for that yet.

```bash
bin/greenlight bootstrap discover --project my-app [--json]            # what is there, what is missing
bin/greenlight init --project my-app --plan [--json]                   # the plan, when one profile is clear
bin/greenlight init --project my-app --plan --profile web-react@1      # the plan for the profile you decided
```

Exit codes of `init --plan`: `0` a proposed plan; `1` blocked, waiting for a decision, or refused; `2` usage
or environment. `bootstrap discover` exits `0` even when the stack is ambiguous: that is an answer.

## What it never does

- **Runs nothing of the project.** It starts only the sanitized `git` commands and the `gh api` identity lookup
  that `register` uses. No script, package manager, compiler or `--version` probe; nothing is installed.
- **Writes nothing**, neither in the repository nor in `$GREENLIGHT_HOME`. The Registry and the effective
  configuration are read from the private temporary copy described in [registry.md](registry.md#storage).
- **Opens no `.env*` file.** Only the manifests listed below, `AGENTS.md` and `CLAUDE.md` are opened, and a
  symlink is never followed. Directories of `PATH` inside the checkout are ignored.
- **Repeats no content.** The output has only paths, digests, and names Greenlight already knows. Script
  bodies, dependency URLs, unknown dependencies and the text of an existing `AGENTS.md` are never printed.

Before reading, the checkout and its identity are checked again as in `doctor`. A project that no longer
matches its record is refused.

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
| `profile`, `config` | profile name and version; current and proposed `policy_hash` and `effective_config_hash` ; digest of the applied and of the proposed overrides |
| `discovery` | components, commands, gaps, recommendation, and the path and sha256 of each manifest read |
| `files` | for each file: action, exact text to write, and its digest before and after |

The same inputs give the same hash on any run and from any directory. The hash does not depend on time, on unrelated
files, on another project, on how the profile was chosen, or on the programs installed on the host.

**Rule for P4:** compute the plan again, inside the operation that applies it, and refuse when the hash is not
the approved one. Any change to an input above changes the hash.

### Files

| File | Change |
|---|---|
| `AGENTS.md` | a block between `<!-- greenlight:begin -->` and `<!-- greenlight:end -->`: the commands found and the rules for agents |
| `CLAUDE.md` | a line `@AGENTS.md` |

A skipped file is not an input: P4 leaves it alone, and only its digest is recorded when it could be read.
Actions are `create`, `modify` (append, or replace only the block), `unchanged` and `skip` (a symlink, a second hard link, not UTF-8,
damaged markers or CRLF inside the block, or too large). Existing text is kept. Once the files are written as shown, a new plan has nothing left to do.

The plan is an internal document of the core; `schemas/v1` is unchanged. `onboarding.plan_hash` of the project
contract stays `null` until P4.

## Limits

- Detection works by known names and declarations, so a stack can be misread. Gradle, Xcode and pubspec files are not
  parsed, only searched, so an invalid one is not noticed. The plan shows the evidence for a human to check.
- Components more than two levels down are not seen, and neither are directories with the names left out above.
- Package aliases (`"x": "npm:express@5"`, `package = "axum"`) are not resolved.
- `bin/greenlight` itself finds `dirname` and Python through the caller's `PATH`, as in every command since P1. Do not put
  a checkout first in it.
- Uncommitted files count: discovery reads the working tree, not a commit.
- No CI workflow is generated; its absence is only reported.
- Reading takes a moment. A file changed meanwhile gives a plan that is already stale, which P4 must catch.
