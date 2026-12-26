# Skills (C1)

A skill is a short text on how to work: how a ticket is implemented, how it is verified, what a review looks for. Greenlight gives such texts to a provider, before its prompt. **A skill is a text and nothing else.** It gives no permission, no credential and no approval, and nothing in it is run.

They matter because a provider follows them. So they are chosen, versioned and approved like the rest of the configuration ([policy.md](policy.md)), and never taken from wherever one happens to lie.

**No real session gets any yet.** What a provider would be given is made, tested, and shown by a command. A [review](review.md) is given the ones of its role; `attempts.py` does not ask for any. No host has a worker or a reviewer, and #41, #44 and #47 still block the first real run.

## The catalog

`skills/catalog.json` has every version of every skill that Greenlight comes with. The texts are next to it, in `skills/<id>/v<version>/`.

```json
{
  "id": "tdd",
  "version": 1,
  "source": "original",
  "reference": null,
  "license": "MIT",
  "files": {"SKILL.md": "sha256:…"},
  "roles": ["implementer"],
  "stages": ["IMPLEMENTING"],
  "requires": []
}
```

| Field | Rule |
|---|---|
| `id`, `version` | a name in lower case, and a whole number from 1. A version that was released never changes |
| `source`, `reference` | `original`, without a reference; or the `https` address of the repository it was taken from, and the full commit. A branch or a tag can move, and is refused |
| `license` | MIT, ISC, BSD-2-Clause, BSD-3-Clause, Apache-2.0 or CC0-1.0. Another one, or none, is refused |
| `files` | the SHA-256 of each file, as `shasum -a 256` gives it. `SKILL.md` has to be there, and all are Markdown |
| `roles`, `stages` | for whom it is, and at which phases of the [spec](spec/v1.md#7-ticket-state-machine) |
| `requires` | exact versions of others that it cannot be without |

`in_force` names the versions that the next configuration of a project gets, one of each skill at most. `version` of the catalog itself grows with every change of it.

| Role | Stages | Skills in force |
|---|---|---|
| `implementer` | `IMPLEMENTING` | `implement`, `tdd` |
| `implementer` | `RETRO` | `retro` |
| `reviewer` | `VERIFYING` | `verify` |
| `reviewer` | `REVIEWING` | `review` |

These are the two roles that a configuration names a provider for. Whoever verifies and whoever reviews are both read-only and apart from the implementer ([ADR-0009](adr/0009-controller-and-workers-are-separate-identities.md)), so both are the `reviewer` here. The five texts were written for Greenlight. No text of others is in them.

## Which ones a project gets

**What is in force in the catalog → the profile → the overrides of the project.** Each layer can only take away:

```json
{"schema_version": 1, "project_id": "prj_…", "restrict": {"skills": ["implement", "verify", "review"]}}
```

- A layer names ids, and nothing else: no version, no content, no place. Without `skills` it keeps what is above, and `[]` leaves none. No profile takes any away today.
- A name that the layer above does not have is refused, and so is a list without something that one of the others needs.
- What is left is put in one order: by name, and before each whatever it needs and is not there yet. Of that, a provider gets the ones for its role and its stage.

Refused, and never left out quietly: a skill that is missing, unknown, there twice, in two versions, changed, or that needs what is not chosen or is not for the same work.

## What it is bound to

When a configuration is applied, the entries that are in force become a part of it, with every hash. So they are in both hashes that were there before:

- `policy_hash` covers the global policy, the profile and the skills in force; `effective_config_hash` covers what is left of them for the project.
- **An approval** names both hashes. Another skill, another version or another byte is another configuration, and an approval of the one before has [ended](spec/v1.md#approval-of-a-project). The approval of a new one is as it always was.
- **A claim** names both hashes, and so does every checkpoint. When the project has another configuration by then, or had one in between, the run is given nothing, and no session of it begins.
- **The manifest** says exactly what one provider would be given: project, run, both hashes, role, stage, provider, and id, version and file hashes of each skill. It has no text. Its own hash is in the first line of what is given; when no skill is for that role and stage, nothing is given at all, and the manifest says so.

What a project has pinned stays, whatever the catalog offers. That is everything that was in force when it was applied, also what a layer took away: all of it is in `policy_hash`, and `doctor` looks at all of it. A newer version is no drift, and nothing is updated by itself.

## Commands

```bash
bin/greenlight skills list                                                              # every version, and whether its files are what the catalog says
bin/greenlight skills show --project my-app --role reviewer --stage REVIEWING            # which ones, and the hash of the manifest
bin/greenlight skills show --project my-app --role reviewer --stage REVIEWING --text     # the text itself, byte for byte
bin/greenlight config show --project my-app                                             # `effective.skills`: what the layers left, with every hash
bin/greenlight doctor --project my-app                                                  # is what is pinned still what it was?
```

`skills` only reads. Exit codes: 0 fine; 1 refused, or a file is not what the catalog says; 2 it cannot be told, for example because a file cannot be read.

## To add, approve, inspect, update and withdraw one

All of it is a pull request of HIGH risk ([spec §6](spec/v1.md#6-configuration-and-policy)), merged by a person. There is no command that adds, fetches or updates a skill.

1. **Add.** Write `skills/<id>/v1/SKILL.md`, and an entry in the catalog. For a text of others, look at its licence and its source first, take it from one commit, read all of it, and put the notice that the licence asks for next to it as `LICENSE`, which no provider is given. `skills list` says the hash of a file when the catalog has another one. Nothing private belongs here: the repository is public.
2. **Version.** Any change of a text, a role, a stage, the source or the licence is a new directory `v<N+1>` and a new entry. The old ones stay, for the projects that have them. `tests/core/skills-golden.json` holds each released version, and fails if one changes. A host that has used a version refuses it with anything else in it.
3. **Put it in force.** Name it in `in_force`, raise `version` of the catalog, and write both digests into the golden file. Until then nobody gets it.
4. **Approve.** The merge says that Greenlight may offer it. It does not give it to any project: `config apply` does, project by project (`--plan` names them first), and that is another configuration, which needs an approval of its own ([tickets.md](tickets.md)).
5. **Inspect.** `skills show` before and after.
6. **Update** a project: `config apply` with the same profile. Another version is not refused as less restrictive, because it permits nothing. It ends the approval all the same.
7. **Withdraw.** To stop offering a version, take it out of `in_force`, or name another one there. The tests want something in force for every role and stage. Projects that have it keep it; overrides that name a skill which is not in force any more are refused at the next `config apply`, and have to be written anew. If it turned out to be harmful, also take its files and its entry out of the catalog and its line out of the golden file, together with every version that needs it. Then `doctor` blocks every project that has it pinned, and none is given it any more.

## What is kept out

- **Only what comes with Greenlight.** Nothing is read from HOME, from the skills of Claude Code or Codex on this computer, from the target repository, or from an address in the environment. A project cannot bring its own.
- **Only what the catalog names.** Each file is opened name by name from `skills/`. No link is followed, and a file that has another name somewhere else is refused. A file that nobody named is never opened. What was compared with its hash is what is given: it is read once.
- **Only what a person can review.** A text with characters that are not shown, with HTML, or with a header (where other programs look for tools and hooks) is refused, and so is a reference to anything but an `https` page or a file of the same version, named as in `files`. An address of any other kind is refused wherever it is, also one without its beginning (`www.`), and so is a word with a colon and something right after it, which looks like one. No page is ever fetched. What one role is given at one stage is 64 KiB at most, which is seen to before anything is applied.
- **No rights.** The format has no key for a capability, a tool, a command, a hook or a variable. Capabilities, limits, arguments and environment of a session are the same with skills and without.
- **No text in the records.** The database has the entries of the catalog: names, versions, sources and hashes. The Journal has the hash of the configuration, as before, and no message repeats what a file says.

## Projects from before

A configuration that was applied before there were skills has none, and keeps its hashes, its history and its approval. It gets them with the next `config apply`, as another configuration. The skills in force are an input of a plan of `init`, like the policy and the profile. So a plan that was made before another one was in force has to be made and reviewed again, also one that was carried out and is only repeated. An `init --apply` that was interrupted before the update is undone with `init --rollback`, as its message says, and then planned again.

## Limits

- What a text asks for is judged by whoever reviews it. Greenlight checks where it comes from and that it is the same, not whether it is good.
- While a pinned text is not what it was, whoever would be given it is given nothing at that stage, and the approval of the project cannot be used. But it has not ended: if the text is put back to the last byte, it is what was approved. The same goes for a policy document.
- A catalog that is read while Greenlight itself is being updated can be half written, and that is drift. Do not run `doctor` during an update of its checkout ([policy.md](policy.md#limits)).
- A provider can ignore a skill. Whether the work is right is for verification and review, and never follows from what was given.
- Private skills of an operator cannot be used. They would need a source, a protection and an approval of their own, so that is a decision for an ADR.
- An older Greenlight refuses a project that a newer one has configured with skills. That goes for the dashboard of an older checkout too: update it first ([dashboard.md](dashboard.md)).
- Whoever can write in Greenlight's own checkout can change the catalog and the texts together. Hosts that have used a version notice it. A new host does not: that is the open precondition of spec §12, as for the policies.
