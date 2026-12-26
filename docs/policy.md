# Effective configuration and policy (P2)

Each registered project has one **effective configuration**, computed from three layers (spec v1 §6):

**global minimum policy → versioned profile → project overrides**

A layer may only **restrict** the one above. A valid configuration is **not** a human approval: it
never sets `approved_hash`, never changes the lifecycle and never makes a project `READY`. Its
capabilities are a ceiling for later phases. Nothing executes them yet, and autonomy stays blocked (spec §12).

## Layers

| Layer | Where | Who changes it |
|---|---|---|
| Global minimum policy | `policy/global.json` | a reviewed PR (HIGH risk), with a new `version` |
| Profile | `policy/profiles/<name>.v<N>.json` | a reviewed PR (HIGH risk), as a new file `v<N+1>` |
| Overrides (optional) | `$GREENLIGHT_HOME/overrides-<project_id>.json` | the operator |

The global layer has a second document, `skills/catalog.json`: the [skills](skills.md) that are in force. It is one of its own, so that another version of a skill is not another global policy, which would be drift for every project at once.

Nothing else is read: no file in the target repository, no environment variable, no working directory.
The overrides file must be a regular file of `$GREENLIGHT_HOME` (no symlink, no second hard link) and
must name its own `project_id`. It has no effect until `config apply`; afterwards the Registry holds
the applied copy.

Profiles and overrides share one closed format, `restrict`. All its keys are optional, and an omitted
key inherits:

```json
{
  "schema_version": 1,
  "project_id": "prj_…",
  "restrict": {
    "capabilities": ["branch-push", "pr-open"],
    "limits": {"max_attempts": 2, "task_timeout_s": 1800},
    "add_required_checks": [
      {"name": "lint", "source": {"app_slug": "github-actions", "workflow_path": ".github/workflows/ci.yml", "workflow_from": "base"}}
    ]
  }
}
```

| Field | Rule |
|---|---|
| `capabilities` | a subset of the layer above; `[]` means none |
| `limits.max_attempts`, `limits.task_timeout_s` | lower or equal |
| `limits.budget` | each amount lower or equal ([below](#budgets)) |
| `add_required_checks` | only adds; there is no way to write a removal. The same name with another source is a conflict |
| `add_verification` | only adds: the commands that a commit has to pass ([verification.md](verification.md#what-can-run)). Each needs a capability of the same configuration, and gives none |
| `skills` | names from the layer above; `[]` means none ([skills.md](skills.md#which-ones-a-project-gets)) |
| agents, concurrency, merge mode | fixed by the global policy; a layer has no key for them |
| credentials, autonomy, anything else | refused as unknown |

Integers must be written as integers (`3`, not `3.0` or `true`).

### Budgets

`limits.budget` says how much the sessions of a provider may use ([providers.md](providers.md#limits-of-a-session)). A profile or the overrides can have one; the global policy has none today, and neither has any profile:

```json
{"claude": {"attempt": {"cents": 500}, "run": {"cents": 900}, "ticket": {"cents": 1500, "tokens": 4000000}}, "codex": {"attempt": {"tokens": 2000000}}}
```

- For each provider (`claude`, `codex`) and each scope (`attempt`, `run`, `ticket`), the most `tokens` and `cents` of a dollar. All of them are optional whole numbers from 1. What is not there has no limit.
- A layer that says nothing of the budget inherits it. One that does replaces it as a whole, so it has to repeat every amount of the layer above, or a lower one.
- It is a part of the effective configuration: another budget is another hash, and needs another approval.

These three formats are internal to the core (`core/greenlight_core/policy.py`). They are built from
the definitions in `schemas/v1/project.schema.json`, which is unchanged.

## Commands

```bash
bin/greenlight config apply --project my-app --profile cli@1 --plan   # resolve and show; writes nothing
bin/greenlight config apply --project my-app --profile cli@1          # record it as a new revision
bin/greenlight config show --project my-app                           # effective configuration and hashes
bin/greenlight config history --project my-app                        # every configuration, oldest first
bin/greenlight doctor --project my-app                                # identity (P1) and policy drift
```

- Applying the same inputs again is a no-op (`unchanged`). Different inputs with the same result, such as an
  override that repeats an inherited limit, are a new revision with the same hashes.
- `--plan` changes nothing in `$GREENLIGHT_HOME`. Like `register --plan`, it reads a private temporary copy of
  the database ([registry.md](registry.md#storage)).
- `config history` shows revision, time, actor, global version, profile, overrides and both hashes. The full
  policy documents of each revision stay in the database.

## Hashes

Both are `sha256:` over canonical JSON: sorted keys, UTF-8, no insignificant whitespace. Lists that are
sets (capabilities, checks) are sorted first, so neither formatting nor order changes a hash.

- `policy_hash` covers the whole global policy, the whole profile and the skills in force. Projects with the same policy share it.
- `effective_config_hash` covers the whole effective document: `project_id`, `base_branch`, profile,
  `policy_hash`, capabilities, checks, agents, limits, merge mode, skills and the commands of a verification. A configuration from before there were skills, and one without such commands, has none in it, and its hashes are what they were. Because it contains the
  `project_id`, evidence or a future approval for one project never matches another.

## Unauthorized changes

- **A released version is immutable.** If the global policy or a profile changed but kept its version,
  `config apply` is refused for every project on the host that has the old content in its history. In the
  repository, `tests/core/policy-golden.json` pins the digest of every released document.
- **No rollback.** A global version older than one already used on the host is refused.
- **No loosening.** Another skill is none, because it permits nothing; it is another configuration, with another hash. A revision less restrictive than the current one is refused, whether it comes from
  the overrides, from another profile or from a newer global policy. It needs a human approval of its own, and
  that does not exist yet: the [approval of a project](spec/v1.md#approval-of-a-project) is of a configuration that is already recorded. Deleting the overrides file does not drop its restrictions.
- **One way in.** The Registry refuses any other change to `config`, `policy`, `agents`, `limits`,
  `merge`, `credentials` or `base_branch`, and refuses to register a project with them already set.
- **Recomputed on every read.** The inputs of each configuration are kept in `config_revisions`
  (append-only, in the same transaction as the project revision). Every read resolves the current ones again,
  and the record must match exactly, otherwise the command is refused as inconsistent. Older revisions are
  verified the same way by `config history`.

## Drift

For a configured project, `doctor` compares the global policy and the profile in force with the ones
applied, each on its own. If either is proved to be another one, the project becomes `BLOCKED`, with reasons:

| Observed | It is |
|---|---|
| read, and the content differs, is invalid, or declares another name or version | drift |
| not in its directory, which could be listed; or not a regular file | drift |
| it exists and cannot be opened or read (permission, I/O, a link that leads nowhere), or its directory cannot be listed | not verified |

What is not verified is neither drift nor a pass: with no difference proved, nothing is recorded and `doctor` exits 2
([registry.md](registry.md#what-doctor-records)). A failure in one document never hides a difference in the other.
`config apply` and `init --plan` also exit 2 when a policy document, or the operator's overrides file, exists and cannot
be read. Nothing is applied, and it is never taken for "no overrides". `bootstrap discover` reads no policy document,
only the list of profiles, and exits 2 when that cannot be read.

`config apply`, with `--plan` too, first checks that the checkout is still there and is still the registered repository, as `init` does.
When it is not, nothing is recorded (exit 1); when that cannot be checked, for example without a connection to GitHub, exit 2.

`config apply` on a `BLOCKED` project is allowed and keeps it `BLOCKED`: unblocking is not available yet.

**After upgrading Greenlight to a new global policy version, run `config apply` for each project before
`doctor`.** Otherwise `doctor` blocks them, as the spec requires for drift.

A project that was never configured (every P1 record) is not drift. Its placeholder values grant no
capability, and `config show` reports `"configured": false`.

## Limits

- A configuration that is tighter than intended cannot be loosened until approvals exist. Use `--plan` first.
- Agents cannot be switched per project: that needs a new global policy version and, for a project already
  configured, an approval.
- A document that is missing or half written while Greenlight itself is being updated is read as it is, and that is
  drift. Do not run `doctor` during an update of its checkout.
- `doctor` reads the policy files one after the other. Someone swapping them during that moment can hide a
  change from that run, not from the next one.
- Whoever can write `$GREENLIGHT_HOME` or Greenlight's own checkout as the same OS user can forge a
  consistent history. That is an open precondition for autonomy (spec §12, ADR-0005).
- A Greenlight from P1 can still open the database, and its `doctor` does not check policy drift.
