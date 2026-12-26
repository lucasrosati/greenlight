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
| `create(run_id)` | the process that has the lease of that run, now and in time | asks whether the disk has room for twice what it needs, and 10 GiB more, and does nothing if not. Builds it next to its place, checks that it is the commit of the claim and nothing else, writes down which directory it is and a digest of all that is in it, gives it its name, and records it as `ready` | checks the one that is there |
| `use(run_id)` | the same | says where it is, and what there is in it: the head, the commit of its branch, the commits since the claim, and how many files are changed, also if that is only staged, or were added. No name and no content | looks again |
| `remove(run_id)` | the process at work on the project, for a run that is closed | writes down that the run was interrupted or blocked, if nobody has ([checkpoints.md](checkpoints.md#when-one-is-written)). Then deletes it, only if it is exactly as it was made | nothing |

- **One that is not provably the one of the run is not used.** It has to be the directory that Greenlight made (its inode), so a copy is not it. Its branch has to be there, and what is checked out and that branch have to come from the commit of the claim. If it is gone, it is not made again: nobody knows what was in it. The run can still be abandoned.
- **Something else in its place** is neither used nor touched, also when it has the same content. An interruption can leave a worktree with its name and not recorded as `ready`: it is accepted if it is the directory that was written down, exactly as it was made.
- **An interruption while it is built** leaves a directory `.<ticket>-<run_id>.building-…`. Nobody uses it again, and Greenlight does not delete it: a person can.
- **A [verification](verification.md#what-is-verified) never works in it.** It makes a copy of the commit next to it, `.<ticket>-<run_id>.verifying-…`, for each check, and deletes that. So does whoever makes the change for a [review](review.md#what-it-is-given). What an interruption leaves of one is deleted by whoever holds the project next, once it is proved that nothing is left that could use it.

## What is deleted

**One thing only: a directory that Greenlight made itself, and that is still exactly as it was made.** When it is made, a digest is recorded of every name, kind, permission and byte in it, and of when the system says that anything about it was changed last, the repository included. `remove` makes it again, and keeps the worktree if there is any difference:

- a file that is changed, missing, new or ignored, that can be run now, or whose line ends are others, also when git was told to hide it or takes it for the same;
- anything in its repository: a commit on any branch, a stash, a branch, a hook, a setting, what is staged, and what nothing names any more;
- an empty directory, or something in the directory of a submodule;
- **its metadata**: an owner, a permission, an ACL, a flag, an extended attribute, a date or another hard link, also if it was changed and given back. That something was only touched is a doubt, and it stays;
- anything that could not be examined.

Of the index of git only the metadata and what is staged in it are compared, because git writes it anew when it only looks. The dates of two directories are not compared either, because they change with that index and with the name of the worktree: `.git`, and the worktree itself. Their owner, permissions, ACL, flags and attributes are.

First it is moved to `.<ticket>-<run_id>.removing`, then looked at there, and then deleted or moved back. So what is deleted is what was looked at, also if somebody had its path. Each entry is compared once more right before it is deleted: what was added or changed meanwhile stays, with all that it is in, for a person. No move ever takes a name that something has. An interruption leaves it in one of these places, and `remove` goes on
from there. If the deletion itself was interrupted, nobody can tell any more whether something was added: what is left stays in `.removing`, for a person.

In B3 nobody pushes the work, so a worktree with work in it always stays. Deleting one whose work was merged is for the phase that can prove it.

## What is in it is not trusted

A worker wrote it. Git runs there without the hooks, and without the configuration of the user and of the system. The repository's own configuration has to be the one it was made with, except for `user.name` and `user.email`. With any other setting the worktree is refused,
because it could name a program or another place, or hide a change. A `.git` that is a link or a file, has a link in it, or takes objects from another repository is refused too.

Nor may it cost more than it should. What git writes to look at it has a limit that the kernel keeps, 64 MiB for each file, and there has to be room for four of them. It is written next to the worktree, in `.<ticket>-<run_id>.looking-…`, because it has names of its files in it; and a configuration one of 1 MiB. A tree that a worker made without end is noticed before git opens it. More than that is refused, and stays for a person.

The messages say what is wrong, and not the names that a worker gave to files. An attempt records only that its worktree could not be used.

## Limits

- A program that only marks files, such as a backup, an indexer or a virus scanner, makes a worktree stay. Then a person deletes it.
- Between the last look and the deletion of the empty directory itself somebody of the same user could put another empty directory in its place, and it would be deleted. Nothing is in it. That nobody else can write there is a part of #47.
- Filters are not applied: files of Git LFS are the pointers, and submodules are empty directories.
- Between the last look at a file and its deletion there are a few microseconds, in which a process of the same user that already has it open could still write to it. Of the run itself none is left by then ([providers.md](providers.md#what-is-still-alive)). That nobody else can write there is a part of #47.
- A tool that changes the git configuration of the repository, for example to install its hooks, makes the worktree unusable for the run.
- Its inode tells a directory from any other for as long as it exists. After a move to another disk, or a restore from a backup, a worktree is another one: it stays, and is not used.
- A checkout without its whole history, or that lacks the commit, cannot give it. Nothing is asked of a remote.
- A worker runs as the same user as Greenlight until #47 ([ADR-0009](adr/0009-controller-and-workers-are-separate-identities.md)): nothing here keeps it from writing outside of its worktree.
