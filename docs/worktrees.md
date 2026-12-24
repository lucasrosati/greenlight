# Worktrees of a run (B3)

Where a run works, and what Greenlight may delete. The rules are in the spec: [storage](spec/v1.md#13-storage-layout), [leases](spec/v1.md#10-leases-and-scheduling-v1) and [security](spec/v1.md#12-security-model-and-autonomy).

**Nothing uses it yet.** It is a part of the core (`worktrees.py`) that no command calls. It was built and tested with synthetic projects and repositories.

## What it is

```text
$GREENLIGHT_HOME/worktrees/<project_id>/<ticket>-<run_id>/
```

Each run has a **repository of its own**, with one branch, `greenlight/<ticket>-<run_id>`, that starts at the commit the claim recorded. The commit and its history are copied from the operator's checkout, which is only read.

It is not a linked worktree (`git worktree add`), on purpose. Git would write its metadata and the new branch into the operator's repository, and spec §13 allows nothing there but approved bootstrap artifacts. Whoever works in a linked worktree also
shares the branches, the hooks and the configuration of that repository with the operator. Here there is nothing to share, and no remote: a worker has nowhere to push to. The price is a copy of the history for each run, on the disk.

## Its life

| Operation | Who may | What it does | Repeated |
|---|---|---|---|
| `create(run_id)` | the process that has the lease of that run, now and in time | builds it next to its place, checks that it is the commit of the claim and nothing else, gives it its name, and records it as `ready` | checks the one that is there |
| `use(run_id)` | the same | says where it is, and what there is in it: the head, the commit of its branch, the commits since the claim, and how many files are changed or were added. No name and no content | looks again |
| `remove(run_id)` | the process at work on the project, for a run that is closed | deletes it, only if it is exactly the commit of the claim | nothing |

- **One that is not provably the one of the run is not used.** Its branch has to be there, and what is checked out and that branch have to come from the commit of the claim. If it is gone, it is not made again: nobody knows what was in it. The run can still be abandoned.
- **Something else in its place** is neither used nor touched. Only a directory that is exactly what would be made is accepted, because an interruption can leave it unrecorded.
- **An interruption while it is built** leaves a directory `.<ticket>-<run_id>.building-…`. Nobody uses it again, and Greenlight does not delete it: a person can.

## What is deleted

**One thing only: a worktree that was just proved to be the commit of its claim, and nothing more.** `remove` keeps it, and says why, if there is any of this in it:

- a file that is changed, missing, new or ignored, also when the index was told to hide it;
- a commit, on any branch, in a stash, or that no branch has any more;
- something that is only staged, something in the directory of a submodule, or a git setting that Greenlight does not know;
- anything that could not be examined.

First it is moved to `.<ticket>-<run_id>.removing`, then looked at there, and then deleted or moved back. So what is deleted is what was looked at, also if somebody had its path. An interruption leaves it in one of these places, and `remove` goes on from there.

In B3 nobody pushes the work, so a worktree with work in it always stays. Deleting one whose work was merged is for the phase that can prove it.

## What is in it is not trusted

A worker wrote it. Git runs there without the hooks, and without the configuration of the user and of the system. The repository's own configuration may only have what git itself puts there and `user.name` and `user.email`; with any other setting the worktree is refused,
because it could name a program or another place. A `.git` that is a link or a file, or that leads out of the worktree, is refused too.

## Limits

- Filters are not applied: files of Git LFS are the pointers, and submodules are empty directories.
- A process that already had a directory of the worktree open could write there between the look and the deletion. Of the run itself none is left by then ([providers.md](providers.md#what-is-still-alive)).
- A checkout without its whole history, or that lacks the commit, cannot give it. Nothing is asked of a remote.
- A worker runs as the same user as Greenlight until the owner decides otherwise ([spec §12, §17](spec/v1.md#12-security-model-and-autonomy)): nothing here keeps it from writing outside of its worktree.
