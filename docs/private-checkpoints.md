# Private checkpoint notes (C5)

A person can carry a short record of a ticket run into a new session. The core owns the [execution history](checkpoints.md). The two commands below copy and verify historical context in the existing private session store. Neither starts a worker, renews a lease, moves a phase, contacts GitHub or runs an assistant skill. Shadow mode stays in force.

## Before using the adapter

Use an isolated synthetic registry and a private test home. Real execution and real dashboard access are still gated. The adapter needs a registered main checkout under an authorized root, its local Git origin, and a run with at least one committed checkpoint. A provisional project or a worktree supplied in place of the registered checkout cannot establish that identity.

1. Obtain the Greenlight project ID, ticket number and run ID from the registry and ledger. Use the opaque `prj_…` ID, even when an alias is unique.
2. In the **registered main checkout**, run `checkpoint where` with the existing Private Checkpoint Storage tool. Check the root. Use its private `project_id` for `--storage-project`. It differs from the Greenlight ID. This is an explicit choice of destination on every invocation.
3. The store must already have a project record and a private sessions directory. A path printed by `where` alone does not establish that they exist. The adapter never initializes a personal store, changes its metadata or follows project links. A host without the tool can still run the repository's tests. They supply the storage layout in a temporary home.

From Greenlight, with those four values in shell variables, run the first command to export committed history and the second to recover the latest context.

```bash
bin/greenlight memory salvar --project "$PROJECT_ID" --ticket "$ISSUE" --run "$RUN_ID" --storage-project "$PRIVATE_ID"
bin/greenlight memory retomar --project "$PROJECT_ID" --ticket "$ISSUE" --run "$RUN_ID" --storage-project "$PRIVATE_ID"
```

These are manual companions to `/salvar` and `/retomar`. The global skills retain their existing behavior. Use the adapter before leaving the run and again when more checkpoints have been committed. There is no background watcher. A later invocation recovers missed events.

## What a result means

Check **both the exit code and the JSON status**. The adapter reports the expected count for its snapshot when known, how many records it confirmed in order and how many of those it created. Counts cover the selected run. A file that was linked just before a process died may already exist even if that process reported nothing.

| Exit | Status | Meaning |
|---|---|---|
| 0 | `saved` | Every expected event has an identical private record. A complete replay creates zero new notes. |
| 0 | `historical` | All corresponding notes matched. The returned context is the last validated checkpoint in event order. |
| 1 | `refused` | No complete delivery was established. No context is returned. |
| 1 | `incomplete` | A prefix was confirmed. The run as a whole has no delivery receipt. |
| 2 | CLI error or `refused` with `environment` | Check arguments and the host environment. No successful export is implied. |

A process interruption, missing output, unknown status, missing checkpoint, unreadable input or missing store never counts as success. Every result from the adapter has `authorizes_transition: false`.

### After a resume

`retomar` returns `requires_reconciliation: true`. A note saying `REVIEWED` means a review was recorded then. The work may have changed, the approval may have ended or the run may already be closed. A successful read has no operational next step.

Only the existing [core resume path](checkpoints.md#how-a-run-goes-on) under the project lock can reconcile the claim, lease, processes, approvals, worktree, commits, diff, configuration and evidence. It selects the next step independently, repeats no confirmed effect and refuses damaged evidence. Changed inputs can invalidate a phase. An end stays terminal. Remote effects and checking PR state belong to the relevant operational phase when implemented. A cognitive read cannot stand in for them.

### At retrospective only

A person can review the validated history at retrospective and separately decide what is durable knowledge. Saving, replaying and reading do not consolidate notes or write documents. Neither command creates a `RETRO` transition. There is no automatic vault publication, Git synchronization, credential use or operator configuration change.

## Layout and privacy

The adapter accepts the default private layout under `$HOME/.local/share/session-checkpoints`. It expects `projects/<private-id>/project.json` with the exact local root and private ID. It checks the suffix derived from the mount point and inode of the Git common directory, as the private tool does. One matching directory name is required. No note or project metadata from another private project is opened. A different `CHECKPOINT_HOME` is refused.

Each file lives at `projects/<private-id>/sessions/greenlight-<journal-id>/event-<event-id>.md`. Its frontmatter uses the private project and session identifiers and the `auto-log` tag. The private tool's `checkpoint list --all` shows these notes among other sessions. Its default listing also shows automatic notes newer than the most recent human log. For a filename without a date, the tool reads the modification time. New notes receive the recorded time of the checkpoint so that a late export keeps its historical date. The adapter never uses that time or the general listing to establish order or validity. The JSON block contains only the format version, Journal and event, Greenlight project, repository digest, issue number and ticket specification digest, run, checkpoint, observed time, attempt, classification, recorded phase and the constant denial of authority. The repository digest is SHA-256 of the UTF-8 canonical remote, one zero byte and the registered repository node ID. It binds the observation without copying a remote URL or credentials.

No prompts, transcripts, findings, commands, paths, budgets, free-form next actions or operator decisions enter the record. Equality is checked against a reconstruction from a committed SQLite snapshot including the WAL. The adapter returns the reconstruction. Arbitrary Markdown is never interpreted.

## Recovery

Keep the original registry and store. Resolve the reported `reason` first.

| Reason | Operator action |
|---|---|
| `environment` | Check the local configuration, trusted programs, access to Git metadata and temporary directory. Fix the host setup before trying again. |
| `source_unavailable` | A consistent registry snapshot could not be obtained. Check active writers, disk space, availability and schema support. Retry after the condition clears. Persistent refusal needs inspection. |
| `busy` | A session is locked or the private tool replaced project metadata during the read. Wait for the write to finish and retry. |
| `no_checkpoint` | The run has no committed checkpoint to export. A zero count is a refusal. |
| `missing` | A required note is absent. Replay `salvar` against the same verified source. |
| `storage` | Check the existing project record, sessions directory, free space, write access and filesystem support. A session that has never been exported may have no directory yet. |
| `identity`, `moved` | Verify both project IDs, ticket, run, checkout, origin and the private binding. An unknown project or run is an identity error. A new checkout with the same name can have a different identity. |
| `not_private`, `unsafe_directory`, `unsafe_file` | Stop. Check for links, synchronization markers, location, owner and permissions. Use private regular files and owner-only directories. A crash immediately after linking can leave two names for the same file. Only the matching staging pair can be recovered by replay. |
| `source`, `conflict` | Preserve the records for human inspection. This includes invalid source text and missing Journal identity. Never overwrite a divergent note, edit the ledger to match it or fall back to an older note. Restore only from a verified backup under the owner's recovery procedure. |

After a partial batch, lost response or interrupted writer, repeat the same `salvar` command. It checks existing files and publishes only missing records. Confirm `saved` with all expected events and then `historical` for the same run. Reconcile current operational evidence separately before any authorized progress.

### Abrupt shutdown during snapshot creation

As with the [registry's read-only plans](registry.md), the source snapshot holds a full database copy and any WAL throughout validation of the checkpoint chain in a private `greenlight-plan-*` directory under the host's temporary directory. It can contain other projects' state. Use local, unsynchronized scratch space outside every checkout and the private store. The normal path removes the copy before reading or writing session notes. Termination during that interval can leave the copy behind, including a termination signal or a closed terminal that ends the process. Have the operator establish ownership, confirm that no process still uses the specific copy and follow the local private-data retention procedure. Never attach this raw directory to a report, copy it into the session store or clean directories by wildcard.

## Limits

- The snapshot is a point in time. A checkpoint committed later belongs to the next export. A file is published atomically, a batch can have a durable prefix.
- The filesystem must support POSIX directory descriptors, advisory locks, exclusive creation, hard links and directory synchronization. A successful sync and read-back establishes an observation at that point. Filesystem sync cannot guarantee survival of every power loss or hardware cache failure. Recheck and replay against the committed source after a restart. The identity convention inherits the private tool's inode and mount assumptions. Inode reuse, an unsupported store layout or a repository moved between filesystems require owner review.
- Local Git checks establish the observed origin and checkout. They cannot prove the current GitHub identity offline. The adapter detects known synchronization markers and refuses redirected storage. It cannot detect every external backup agent or defend against a writer controlling both the registry and the private store.
- The [architectural decision](adr/0015-private-checkpoint-projection.md) describes the trust boundary. The [tests](testing.md) exercise these commands with synthetic projects.
