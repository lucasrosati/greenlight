# The dashboard (Control Center, B5 and C4)

A page on this computer that shows tickets, runs, reviews, events and usage of all projects while they happen. It can change none of it. Decided in [ADR-0004](adr/0004-control-center-local-read-only.md) and [ADR-0014](adr/0014-what-the-dashboard-may-show-of-github-of-evidence-and-of-a-model.md).

![Overview of three synthetic projects: one run interrupted, one blocked, tokens by day](images/dashboard-overview-light.png)

## Look at it

Use the synthetic demo. **Issue #57 blocks use with real data.** Any local program can reach a loopback port. A project owner must also explicitly authorize display of real findings after #57.

```bash
python3 tests/core/dashboard_demo.py
```

Open the printed URL on this Mac (by default `http://127.0.0.1:4781/`). Ctrl-C closes the demo and removes its temporary data.

It makes three synthetic projects in a `GREENLIGHT_HOME` of its own, with nine days of work: runs that ended well, failed, were interrupted and were blocked, a check that fails, reviews that pass, that find something, that nobody could answer and that nobody ended, evidence that somebody deleted, and Issues and pull requests in every state. Then it lets four more runs happen while you look.
The core does all of it with the synthetic provider, reviewers and approvals of its tests: no provider is started and GitHub is not asked. It needs Python 3.11 and git, and takes half a minute or so to begin.

### Server commands for an isolated synthetic registry

These commands read the selected `GREENLIGHT_HOME`. Use only an isolated synthetic home until #57 is resolved. The demo above manages its own home and server.

```bash
bin/greenlight dashboard start
bin/greenlight dashboard start --port 0
bin/greenlight dashboard status
bin/greenlight dashboard stop
```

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
| Tickets | each Issue that there was work for, or that was seen on GitHub: its state, its pull requests, its last run, and what the last verification and the last review of that run said |
| Runs | all runs. One of them has its timeline: when somebody was at work, the implementation, the verifications, the reviews and the checkpoints; then its budgets, its verifications criterion by criterion, its reviews, and its last 500 events (the Event Journal has all of them) |
| Reviews | all reviews: who, the verdict, how many findings of each severity, how long it took, whether it still counts, and what it depends on |
| Projects | each project: its state, its open run, who implements and reviews, its limits and budget, its last check |
| Event Journal | every event as it was written, the newest first |
| Usage | tokens and cost for the implementation and for the reviews, by day, project, provider and model, and each session |

Filters for the project, the ticket, the state, the provider and the period are in the address, so a view can be kept or sent to somebody at the same computer. The project and the period go along to the other pages.

| | |
|---|---|
| ![A run that is blocked, in dark](images/dashboard-run-blocked-dark.png) | ![Usage, in dark](images/dashboard-usage-dark.png) |
| ![Tickets with their pull requests](images/dashboard-tickets-light.png) | ![Reviews, in dark](images/dashboard-reviews-dark.png) |
| ![A run that failed its review, and passed the next one](images/dashboard-run-reviewed-light.png) | ![Verification passed and the reviewer could not be asked](images/dashboard-run-verified-light.png) |
| ![The Event Journal](images/dashboard-journal-light.png) | ![Projects](images/dashboard-projects-light.png) |

## What is real, and what is known

- **Synthetic data says so on every page,** in the title, and in every answer of the API (`"origin": "synthetic"`). The mark is in the database and is written before anything else. A registry without it is real. The two are never in one place, and if another registry takes the place of the one that a page shows, the page starts anew.
- **Unknown is not 0.** A session that did not say what it used is counted as unknown, and each sum says how many of them are missing in it. In a budget it counts for all that it was allowed, as the core counts it.
- **An estimate is marked** (`≈`, `estimated`). The cost is what Claude Code works out from API prices. It is no bill, and says nothing of a subscription. Codex says no cost.
- **A ticket is an Issue of one project.** #12 of one is not #12 of another, and a filter for a number shows the project with each.
- **“Implemented” is not “verified”.** A run has a table of its [verifications](verification.md), with what each says of every criterion. They are in shadow mode, and on a real host there are none yet. That a run is in the phase “verifying” does not say with what result.
- **Damaged records.** A broken project or run history is excluded from the totals. A broken verification, review, checkpoint chain or GitHub history is marked separately. The reader uses the project and run together. A configuration needs its application revision. End rows have no project column. The reader uses the corresponding numbered event under the same project and run. For closed runs that predate the Journal, the reader can recover historical implementation attempts from the ledger if no events exist or only the release and finish were recorded. This preserves pre-Journal runs without granting a verification, review or approval. An unattributed end leaves the operation without a known outcome. The event's alarm is unknown when the review end is missing.
- **Limits of detection.** One displaced row can be missing at its source without a way to identify the source. Examples include a criterion or a worktree step. The checks cover single changes and compare the other projects field by field. They cannot authenticate an entire database rewritten by someone with write access.
- **Timeline.** Simultaneous or very short operations have separate buttons in recorded order. Labels give the stored times to the second. A crowded track scrolls horizontally inside the panel. Button widths include the space needed to use them, so use the timestamps for exact durations.

### What is said of GitHub

Tickets shows the last local observation of the Issue and each pull request, with the time of that observation. It also flags subsequent run activity. A missing observation is unknown. The dashboard never runs Git or contacts GitHub.

The pull request, verification and review columns each show their own commit. The short labels reveal the full SHA on hover. The reader compares full SHAs and uses the project, ticket, specification and ticket approval. A rejection or alarm on the proposed SHA remains visible even if another attempt is running, was interrupted or eventually produced a different commit. A new SHA gets its own assessment. A new claim with no measurement leaves the commit relationship unknown, even when an earlier run has a recorded commit. A failed or interrupted attempt can observe a commit. The page reports a confirmed implementation only when a successful attempt actually produced that commit. An open attempt with no measurement cannot rule out a different commit.

The core can verify work before looking at other runs' reviews. When a verification holds and the next step requires those reviews, an unreadable record under the same approval can stop that step. The table reports uncertainty if such a record could hide a rejection. A recorded verification failure has its own label. A positive label requires a recorded pass and its evidence, including the linked verification for a review. No label approves a merge.

`sightings.seen()` stores only numbers, fixed states, a commit and observation metadata. A change has a Journal event. A repeat links to the preceding row of the same project and item. The next writer adds this optional reference to an earlier C4 preview database. Older repeats have no such link. No command collects observations yet.

### Reviews

A [review](review.md) is the opinion of a model, and its table says what it is of: the commits, the verification that it goes by, and the digests of the configuration, the skills, the reviewer and all else that it depends on. "No answer" is none: also when nobody was asked because the change could not be shown whole, and then nothing was used. If such a review said all the same that something is wrong, a person has to look, and the tables and the Journal say so. In the API that is `alarm`, next to the event and not in it: the event has only what was found. It is `null` if the record of the review does not add up.

**What it found is not shown of a real project,** by the page or by its API: only the verdict and how many of each severity. That needs #57 and an authorization of the owner for that project. Of a synthetic project it is shown, as text and never as markup.

### What still counts

Each ticket's latest claim is selected by ledger sequence across the whole project before any filtering or pagination. Earlier runs keep their recorded verdicts and files. Their positive results are historical, including when a newer run of the same SHA fails. A rejection or alarm still applies to its exact commit and approval. An unreadable review under that approval makes the PR assessment uncertain unless a readable rejection already settles it. The review usage event can attribute an end when the corresponding gate event is lost. This preserves a rejection or alarm. A positive result still requires its matching gate. A closed run with a missing review end cannot give an all-clear.

| It says | That is |
|---|---|
| Nothing newer | The latest relevant core observation names this attempt and result, or the warning still applies to the recorded commit. Check the verdict and the evidence separately. This is a historical observation. The dashboard cannot inspect the current checkout. |
| Outdated | A newer run of the same project and ticket, a later attempt, a change recorded by the core, a superseding configuration or a different work fingerprint at interruption or blocking displaced this result. A warning tied to the proposed commit stays on that PR. |
| Not recorded whether it counts | The record is ambiguous, a result lacks a matching receipt, or a configuration changed in the same second and the available records cannot establish the order. A result whose inputs moved can become relevant again. Only the core can establish that. |
| Passed (recorded) | A past PASS has uncertain relevance, has been superseded or lacks complete evidence. The review also reports when its verification evidence is unavailable. |
| A diagnosis: not recorded whether it still holds | it is of work that is not committed, or goes on over such work. The run has no phase for that, so what is recorded does not say whether the core would still go by it. Once the core finds that the work was changed, or there is a later attempt, it is outdated |
| Evidence is there | the files that were kept of it are there, are what they were by their digests, and say what the ledger says |
| Evidence is there, but not of all checks | some checks left none, or it was not theirs any more when the core looked |
| No evidence was kept | there was nothing to keep, for example because nobody saw it end |
| Evidence is gone, or is not what it was | one of them is missing or was changed. The core makes such a result again before it goes on |
| Evidence cannot be read now | this computer could not say |

## What it cannot do, and for whom it is

- **It has no control.** Only GET is accepted. HEAD returns 405. No request starts, stops, approves or merges anything. `dashboard stop` leaves a file that the server looks for.
- **It cannot write in the registry.** SQLite opens it for reading, and refuses the rest. What it does write in `$GREENLIGHT_HOME`: `dashboard.lock`, with its port while it runs, and SQLite's own `-wal` and `-shm` files next to the database. It never makes or changes a table: a registry of an earlier version is refused, with what to do.
- **It listens on 127.0.0.1 only.** There is no option for another address. It answers only when it is asked by its own address, so another site that points a name at this computer gets nothing, and neither does a page of another site. Remote access would need a new ADR.
- **Every user and program of this computer can open it.** A loopback port has no owner. It gives no credential, no path of a checkout, no user name, no number of a process and no reason of the ledger, which can name anything: for a reason it names the command that tells it.
- It asks no other computer: no font, no script, no picture. It is HTML, CSS and one script without a build step.

## For another program

`GET`, JSON, on the same address. Every answer has `origin`, `journal`, `last_event_id`, `now` and `version`. An error has `error`: `400` for a parameter that is not known, `503` while the registry cannot be read, `500` if nobody expected what happened (it says no more than that), and `404`, which has the rest too if it is a run that is not there.

| | Parameters |
|---|---|
| `/api/summary` | `project`, `since`, `until`, `tz` |
| `/api/projects` | `project`, `lifecycle`, `provider` |
| `/api/tickets` | `project`, `ticket`, `state` (of the last run, or `none`), `provider` (who implements or reviews), `since`, `until`, `skip`, `limit` |
| `/api/runs` | `project`, `ticket`, `state`, `provider`, `since`, `until`, `before`, `limit` |
| `/api/runs/<run_id>` | none. It has up to 500 events of the run, the last ones. `findings` of a review is `null` unless the project is synthetic, and `findings_shown` says which it is |
| `/api/reviews` | `project`, `ticket`, `provider`, `verdict` (`pass`, `fail`, `inconclusive`, `open`), `since`, `until`, `before`, `limit` |
| `/api/events` | `project`, `ticket`, `run`, `type` (can be there many times), `since`, `until`, `after`, `before`, `limit` |
| `/api/usage` | `project`, `ticket`, `state`, `provider`, `role` (`implementation`, `review`), `since`, `until`, `tz`, `limit` |
| `/api/stream` | `after`, `journal`, `project` |

`/api/stream` gives Server-Sent Events. The first message is `hello`; then each event of the Journal is a message `journal`, whose `id` is its `event_id`.

- Event cursors are integers up to 9223372036854775807. Preserve all decimal digits when requesting a page or resuming a stream. The dashboard keeps the original digits for cursors beyond JavaScript's safe integer range.
- A client that lost the connection comes back with `Last-Event-ID`, as a browser does by itself, or with `after`. It gets everything after that, each event once and in order, also from a server that was started again.
- A cursor needs `journal`, the name of the journal that it is of, as every answer gives it. **Put it in the address of the first connection,** because a browser that comes back asks the same address again. Without it, with another one, or for an event that is not there, `hello` has `"reset": true` and what follows begins now: what the client has does not belong to it, and it has to start anew. (`after=0` alone is for whoever reads the Journal once, from the beginning, and does not come back.)
- At most 16 clients can listen. A page that nobody sees lets go of its stream, and goes on from its cursor. If there is no stream, the page still asks every 15 seconds.

The API has no version of its own yet, and can change with the page. ADR-0004 also names `evidence` and `resources`. There is no way to a file of the evidence, only whether it is there. Nothing writes resources yet.

## Tests

`tests/core/test_dashboard.py` has the server, the answers and the stream, `test_control_center.py` the tickets, the reviews and what counts of them, and both run in CI. The pages are tested in Chromium with [Playwright](testing.md#the-dashboard-in-a-browser), on the synthetic demo, and that runs in CI too.
