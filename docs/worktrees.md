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
| `create(run_id)` | the process that has the lease of that run, now and in time | builds it next to its place, checks that it is the commit of the claim and nothing else, writes down which directory it is, gives it its name, and records it as `ready` | checks the one that is there |
| `use(run_id)` | the same | says where it is, and what there is in it: the head, the commit of its branch, the commits since the claim, and how many files are changed or were added. No name and no content | looks again |
| `remove(run_id)` | the process at work on the project, for a run that is closed | deletes it, only if it is exactly the commit of the claim | nothing |

- **One that is not provably the one of the run is not used.** It has to be the directory that Greenlight made (its inode), so a copy is not it. Its branch has to be there, and what is checked out and that branch have to come from the commit of the claim. If it is gone, it is not made again: nobody knows what was in it. The run can still be abandoned.
- **Something else in its place** is neither used nor touched, also when it has the same content. An interruption can leave a worktree with its name and not recorded as `ready`: it is accepted if it is the directory that was written down, and nothing was added.
- **An interruption while it is built** leaves a directory `.<ticket>-<run_id>.building-…`. Nobody uses it again, and Greenlight does not delete it: a person can.

## What is deleted

**One thing only: a directory that Greenlight made itself, and that was just proved to be the commit of its claim, and nothing more.** `remove` keeps it, and says why, if there is any of this in it:

- a file that is changed, missing, new or ignored, or that can be run now, also when the index or a setting was told to hide it;
- anything in its repository that is not in the history of that commit: a commit on any branch, a stash, what is staged, and what nothing names any more;
- something staged, also a file that is only staged to go; something in the directory of a submodule; a branch of the run that is elsewhere, or another git setting;
- anything that could not be examined.

First it is moved to `.<ticket>-<run_id>.removing`, then looked at there, and then deleted or moved back. So what is deleted is what was looked at, also if somebody had its path. An interruption leaves it in one of these places, and `remove` goes on from there, if it is still the same directory and nothing was added since: the files go first and the repository last, so that can still be told.

In B3 nobody pushes the work, so a worktree with work in it always stays. Deleting one whose work was merged is for the phase that can prove it.

## What is in it is not trusted

A worker wrote it. Git runs there without the hooks, and without the configuration of the user and of the system. The repository's own configuration has to be the one it was made with, except for `user.name` and `user.email`. With any other setting the worktree is refused,
because it could name a program or another place, or hide a change. A `.git` that is a link or a file, has a link in it, or takes objects from another repository is refused too.

## Limits

- Filters are not applied: files of Git LFS are the pointers, and submodules are empty directories.
- A process that already had a directory of the worktree open could write there between the look and the deletion. Of the run itself none is left by then ([providers.md](providers.md#what-is-still-alive)).
- A tool that changes the git configuration of the repository, for example to install its hooks, makes the worktree unusable for the run.
- Its inode tells a directory from any other for as long as it exists. After a move to another disk, or a restore from a backup, a worktree is another one: it stays, and is not used.
- A checkout without its whole history, or that lacks the commit, cannot give it. Nothing is asked of a remote.
- A worker runs as the same user as Greenlight until the owner decides otherwise ([spec §12, §17](spec/v1.md#12-security-model-and-autonomy)): nothing here keeps it from writing outside of its worktree.
