# The dashboard (Control Center, B5)

A page on this computer that shows projects, runs, events and usage while they happen. It can change none of it. Decided in [ADR-0004](adr/0004-control-center-local-read-only.md).

![Overview of three synthetic projects: one run interrupted, one blocked, tokens by day](images/dashboard-overview-light.png)

## Look at it

```bash
bin/greenlight dashboard start            # http://127.0.0.1:4780/ ; it stays in the foreground, ctrl-C ends it
bin/greenlight dashboard start --port 0   # or any port that is free
bin/greenlight dashboard status           # its address; ends with 1 if it is not running
bin/greenlight dashboard stop             # from another terminal
```

It shows the registry in `$GREENLIGHT_HOME` ([registry.md](registry.md#setup)). No command of Greenlight takes work yet, so there are projects to see there, and no runs.

**With data that was made up,** to see all of it:

```bash
python3 tests/core/dashboard_demo.py      # http://127.0.0.1:4781/ ; ctrl-C ends it and deletes all of it
```

It makes three synthetic projects in a `GREENLIGHT_HOME` of its own, with nine days of runs that ended well, were interrupted and were blocked, and then lets four more runs happen while you look. The core does all of it with the synthetic provider and approvals of its tests: no provider is started and GitHub is not asked. It needs Python 3.11 and git, and takes some 15 seconds to begin.

## Keep it at one version, and update it

A server reads its program and its page when it starts, and stays at that version until it is started again. So it gets a checkout of its own, in which nobody works, at a commit of `main`. Once, in the checkout that is there:

```bash
git fetch origin
git worktree add --detach ../greenlight-control-center origin/main
```

To start it, use the commands above in that directory. To update it, also there:

```bash
bin/greenlight dashboard stop             # the demo: ctrl-C in its terminal
git fetch origin
git switch --detach origin/main
bin/greenlight dashboard start            # or the demo
```

A page that is open goes on with the new server, from the last event that it had, but with its old script: reload it. (The demo makes new projects each time, so its page starts anew by itself.) If the new version says that the registry was last used by an earlier one, it names the command that brings it up to date.

## The pages

| Page | What is there |
|---|---|
| Overview | what is at work now, what waits for somebody (blocked, interrupted, no sign, no attempt left, a project that is blocked or damaged), the sums of the period, the last events |
| Projects | each project: its state, its open run, who implements and reviews, its limits and budget, its last check |
| Runs | all runs. One of them has its timeline: when somebody was at work, each session and how it ended, what was written down; then its budget, its checkpoints, its verifications criterion by criterion, and every event |
| Event Journal | every event as it was written, the newest first |
| Usage | tokens and cost by day, project, provider and model, and each session |

Filters for the project, the state, the provider and the period are in the address, so a view can be kept or sent to somebody at the same computer. The project and the period go along to the other pages.

| | |
|---|---|
| ![A run that is blocked, in dark](images/dashboard-run-blocked-dark.png) | ![Usage, in dark](images/dashboard-usage-dark.png) |
| ![A run that was verified](images/dashboard-run-verified-light.png) | |
| ![The Event Journal](images/dashboard-journal-light.png) | ![Projects](images/dashboard-projects-light.png) |

## What is real, and what is known

- **Synthetic data says so on every page,** in the title, and in every answer of the API (`"origin": "synthetic"`). The mark is in the database and is written before anything else. A registry without it is real. The two are never in one place, and if another registry takes the place of the one that a page shows, the page starts anew.
- **Unknown is not 0.** A session that did not say what it used is counted as unknown, and each sum says how many of them are missing in it. In a budget it counts for all that it was allowed, as the core counts it.
- **An estimate is marked** (`≈`, `estimated`). The cost is what Claude Code works out from API prices. It is no bill, and says nothing of a subscription. Codex says no cost.
- **A [review](review.md) shows in the phase, the events and the checkpoints of a run.** There is no table of reviews yet, its findings are not shown, and the page of usage counts attempts only.
- **“Implemented” is not “verified”.** A run has a table of its [verifications](verification.md), with what each says of every criterion. They are in shadow mode, and on a real host there are none yet. That a run is in the phase “verifying” does not say with what result.
- **A project whose records do not add up** is shown as damaged, and nothing else is said of it. The others are not affected.

## What it cannot do, and for whom it is

- **It has no control.** No request starts, stops, approves or merges anything; only GET and HEAD are answered. `dashboard stop` leaves a file that the server looks for.
- **It cannot write in the registry.** SQLite opens it for reading, and refuses the rest. What it does write in `$GREENLIGHT_HOME`: `dashboard.lock`, with its port while it runs, and SQLite's own `-wal` and `-shm` files next to the database. It never makes or changes a table: a registry of an earlier version is refused, with what to do.
- **It listens on 127.0.0.1 only.** There is no option for another address. It answers only when it is asked by its own address, so another site that points a name at this computer gets nothing, and neither does a page of another site. Remote access would need a new ADR.
- **Every user and program of this computer can open it.** A loopback port has no owner. It gives no credential, no path of a checkout, no user name, no number of a process and no reason of the ledger, which can name anything: for a reason it names the command that tells it.
- It asks no other computer: no font, no script, no picture. It is HTML, CSS and one script without a build step.

## For another program

`GET`, JSON, on the same address. Every answer has `origin`, `journal`, `last_event_id`, `now` and `version`. An error has `error`: `400` for a parameter that is not known, `503` while the registry cannot be read, and `404`, which has the rest too if it is a run that is not there.

| | Parameters |
|---|---|
| `/api/summary` | `project`, `since`, `until`, `tz` |
| `/api/projects` | `project`, `lifecycle`, `provider` |
| `/api/runs` | `project`, `state`, `provider`, `since`, `until`, `before`, `limit` |
| `/api/runs/<run_id>` | none. It has up to 500 events of the run, the last ones |
| `/api/events` | `project`, `run`, `type` (can be there many times), `since`, `until`, `after`, `before`, `limit` |
| `/api/usage` | `project`, `provider`, `since`, `until`, `tz`, `limit` |
| `/api/stream` | `after`, `journal`, `project` |

`/api/stream` gives Server-Sent Events. The first message is `hello`; then each event of the Journal is a message `journal`, whose `id` is its `event_id`.

- A client that lost the connection comes back with `Last-Event-ID`, as a browser does by itself, or with `after`. It gets everything after that, each event once and in order, also from a server that was started again.
- A cursor needs `journal`, the name of the journal that it is of, as every answer gives it. **Put it in the address of the first connection,** because a browser that comes back asks the same address again. Without it, with another one, or for an event that is not there, `hello` has `"reset": true` and what follows begins now: what the client has does not belong to it, and it has to start anew. (`after=0` alone is for whoever reads the Journal once, from the beginning, and does not come back.)
- At most 16 clients can listen. A page that nobody sees lets go of its stream, and goes on from its cursor. If there is no stream, the page still asks every 15 seconds.

The API has no version of its own yet, and can change with the page. ADR-0004 also names `evidence` and `resources`: nothing writes those yet.

## Tests

`tests/core/test_dashboard.py` has the server, the answers and the stream, and runs in CI. The pages are tested in Chromium with [Playwright](testing.md#the-dashboard-in-a-browser), on the synthetic demo, and that runs in CI too.
