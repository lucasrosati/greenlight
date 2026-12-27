// Tickets, reviews, and what counts of them (C4). These do not change the demo.
import { demo, expect, go, runOf, test } from "./help.js";

const rows = (page, name) => page.getByRole("table", { name, exact: true }).locator("tbody tr");
const row = (page, name, ticket) => rows(page, name).filter({ has: page.getByText(`#${ticket}`, { exact: true }) });

// Finish reading the demo before installing a route. All stream refreshes get the same answer.
async function demoAnswer(request, path) {
  const response = await request.get(`api/${path}`);
  try {
    expect(response.ok()).toBe(true);
    return await response.json();
  } finally {
    await response.dispose();
  }
}

test("one place for Issues, pull requests and runs", async ({ page }) => {
  await go(page, "tickets?period=all");
  await expect(rows(page, "Tickets")).toHaveCount(15);
  await expect(page.getByText("A recorded PASS gives no approval to merge.", { exact: false })).toBeVisible();
  await expect(row(page, "Tickets", 36)).toContainText(/docs-site.*Completed.*#37 merged.*checks passed.*review recorded PASS for this commit.*Finished.*reviewing, 1 run.*Passed.*Passed.*Codex, 1 finding/s);
  await expect(row(page, "Tickets", 38)).toContainText(/Open.*something happened since.*#39 open.*checks failed.*a review says that something in its commit has to be settled.*Finished.*Passed.*Passed/s);  // the pull request is still of the earlier commit
  const byCommit = row(page, "Tickets", 38);
  const head = await byCommit.locator('td[data-label="Pull request"] code').getAttribute("title");
  const checked = await byCommit.locator('td[data-label="Verification"] code').getAttribute("title");
  expect(head).toMatch(/^[a-f0-9]{40,64}$/);
  expect(checked).not.toBe(head);
  await expect(byCommit.locator('td[data-label="Review"] code')).toHaveAttribute("title", checked);
  await expect(row(page, "Tickets", 209)).toContainText(/#210 draft.*checks not done yet.*evidence may be missing or unreadable.*Passed.*Evidence is gone, or is not what it was/s);
  await expect(row(page, "Tickets", 209).locator('td[data-label="Review"] .state.muted')).toHaveText("Passed (recorded)");
  await expect(row(page, "Tickets", 79)).toContainText(/Not planned.*#80 closed.*checks unknown.*Abandoned/s);
  await expect(row(page, "Tickets", 28)).toContainText(/Abandoned.*Failed/s);
  await expect(row(page, "Tickets", 211)).toContainText(/nobody looked.*nobody looked.*Interrupted/s);  // and not "open"
  await expect(row(page, "Tickets", 83)).toContainText(/Open.*none was seen.*none/s);
  await expect(page.getByText("Nothing here asks GitHub")).toBeVisible();
  await row(page, "Tickets", 38).getByRole("link", { name: "Finished" }).click();
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("#38 of docs-site");
});

test("filters by ticket, state, provider and period, and pages", async ({ page }) => {
  await go(page, "tickets?period=all");
  await page.getByRole("textbox", { name: "Ticket" }).fill("#38");
  await page.getByRole("textbox", { name: "Ticket" }).press("Enter");
  await expect(rows(page, "Tickets")).toHaveCount(1);
  await expect(page).toHaveURL(/ticket=38/);
  await page.reload();
  await expect(page.getByRole("textbox", { name: "Ticket" })).toHaveValue("38");
  await page.getByRole("button", { name: "Clear" }).click();
  await page.getByLabel("State").selectOption("none");
  await expect.poll(() => rows(page, "Tickets").locator(".ticket").allInnerTexts()).toEqual(["#27", "#83"]);
  await page.getByLabel("State").selectOption("");
  await page.getByLabel("Period").selectOption("custom");
  await page.getByLabel("From").fill("2020-01-01");
  await page.getByLabel("To", { exact: true }).fill("2020-01-02");
  await expect(page.getByRole("heading", { name: "No ticket is like that" })).toBeVisible();
  await go(page, "reviews?period=all");
  await expect(rows(page, "Reviews")).toHaveCount(7);
  for (const [label, value, n] of [["State", "inconclusive", 3], ["State", "fail", 1], ["State", "", 7], ["Provider", "claude", 3]]) {
    await page.getByLabel(label).selectOption(value);
    await expect(rows(page, "Reviews")).toHaveCount(n);
  }
  await page.getByRole("textbox", { name: "Ticket" }).fill("12345");
  await page.getByRole("textbox", { name: "Ticket" }).press("Enter");
  await expect(page.getByRole("heading", { name: "No review is like that" })).toBeVisible();
  await page.route("**/api/tickets*", async (route) => { const r = await route.fetch(), d = await r.json(), skip = new URL(route.request().url()).searchParams.get("skip"); await route.fulfill({ response: r, json: { ...d, total: 60, next: skip ? null : 50 } }); });
  await go(page, "tickets?period=all");
  await page.getByRole("link", { name: "Older ones" }).click();
  await expect(page).toHaveURL(/skip=50/);
  await expect(page.getByRole("link", { name: "The newest" })).toBeVisible();
  await page.getByLabel("State").selectOption("blocked");  // another question begins with its first page
  await expect(page).not.toHaveURL(/skip=/);
});

test("a table of reviews, with what each depends on", async ({ page }) => {
  await go(page, "reviews?period=all");
  const all = rows(page, "Reviews");
  await expect(all.nth(1)).toContainText(/#38.*docs-site.*1.*Codex.*Failed.*1 high.*1 low.*2 min 53 s.*Outdated: something newer took its place.*Evidence is there/s);
  await expect(all.nth(0)).toContainText(/#38.*2.*Passed.*1 medium.*1 low.*Nothing newer/s);
  await expect(all.nth(2)).toContainText(/#35.*No answer.*the change is larger than what a reviewer can be given.*nobody was asked/s);
  await expect(all.nth(3)).toContainText(/#209.*3.*Claude Code.*Passed.*Evidence is gone/s);
  await expect(all.nth(3).locator('td[data-label="Verdict"] .state.muted')).toHaveText("Passed (recorded)");
  await expect(all.nth(5)).toContainText(/#209.*1.*Claude Code.*No answer.*nobody saw it end.*unknown/s);
  await all.nth(1).locator("summary").click();
  const facts = all.nth(1).locator("dl");
  for (const what of ["Commit", "Began at commit", "Manifest", "Text of the ticket", "Approval of the ticket", "Approval of the project", "Configuration", "Policy", "Skills", "Program", "Its options", "Its environment"])
    await expect(facts.locator("div", { has: page.locator("dt", { hasText: new RegExp(`^${what}$`) }) }).locator("dd")).toHaveText(/^[0-9a-f]{10}$/);
  await expect(facts.locator("div", { has: page.locator("dt", { hasText: "Model" }) })).toContainText("unknown");  // Codex does not say it
  await page.waitForTimeout(400);
  await expect(facts).toBeVisible();
  await all.nth(1).getByRole("link", { name: "#38" }).click();
  await expect(page.getByRole("article", { name: "Review 1" })).toContainText("The old text is lost");
});

test("the timeline has the implementation, the verifications, the reviews and the checkpoints", async ({ page, request }) => {
  await go(page, `runs/${await runOf(request, 38)}`);
  const track = page.locator(".track");
  await expect(track.locator("> span")).toHaveText(["At work", "Implementation", "Verification", "Review", "Checkpoints"]);
  expect(await track.locator(".bar:not(.held)").evaluateAll((all) => all.map((x) => x.getAttribute("aria-label")))).toEqual(["Attempt 1: done, Claude Code, 11 min 53 s", "Attempt 2: done, Claude Code, 7 min 53 s", "Verification 1: passed, outdated", "Verification 2: passed", "Review 1: failed, outdated, Codex, 2 min 53 s", "Review 2: passed, Codex, 2 min 53 s"]);
  const at = async (name) => (await track.getByRole("button", { name }).boundingBox()).x;
  const order = [await at("Attempt 1"), await at("Verification 1"), await at("Review 1"), await at("Attempt 2"), await at("Verification 2"), await at("Review 2")];
  expect(order).toEqual([...order].sort((a, b) => a - b));
  await expect(page.locator(".track .mark")).toHaveCount(6);
  const verified = page.getByRole("table", { name: "Verifications of the run" }).locator("tbody tr");
  await expect(verified.nth(0)).toContainText("Outdated");
  await expect(verified.nth(1)).toContainText("Nothing newer");
});

test("a finding is a text, whatever is in it", async ({ page, request }) => {
  const run = await runOf(request, 38);
  await page.setViewportSize({ width: 320, height: 640 });
  await go(page, `runs/${run}`);
  const its = page.getByRole("article", { name: "Review 2" }).locator(".findings li");
  await expect(its).toHaveCount(2);
  await expect(its.first()).toContainText("<b>A title</b> that looks like markup");
  await expect(its.first()).toContainText("<script>document.title = 'owned'</script> is a text here");
  await expect(page.locator(".findings b, .findings script, .findings a, main script")).toHaveCount(0);
  await expect(page).toHaveTitle("#38 of docs-site – Greenlight (synthetic data)");
  expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThanOrEqual(0);  // also with a word that is longer than the page
});

test("what is gone, and what a real project does not show", async ({ page, request }) => {
  const run = await runOf(request, 209);
  await go(page, `runs/${run}`);
  const last = page.getByRole("article", { name: "Review 3" });
  await expect(last).toContainText(/Passed.*1 medium.*1 low.*Evidence is gone, or is not what it was.*What it found is not there any more/s);
  await expect(last.locator(".head .state.muted")).toHaveText("Passed (recorded)");
  await expect(page.getByRole("button", { name: /Review 3: passed, evidence is gone, or is not what it was/ })).toHaveClass(/recorded/);
  await expect(last.locator(".findings")).toHaveCount(0);
  await expect(page.getByRole("article", { name: "Review 1" })).toContainText(/nobody saw it end.*tokens unknown, cost unknown/s);
  await page.route("**/api/runs/run_*", async (route) => { const r = await route.fetch(), d = await r.json(); for (const x of d.reviews) x.findings = null; await route.fulfill({ response: r, json: { ...d, findings_shown: false } }); });
  await go(page, `runs/${await runOf(request, 38)}`);
  await expect(page.getByRole("article", { name: "Review 1" })).toContainText(/1 high.*What it found is not shown of a real project/s);
  await expect(page.locator("main")).not.toContainText("The old text is lost");
});

test("a historical PASS keeps its verdict and explains what is outdated, missing or unknown", async ({ page, request }) => {
  const cases = [
    [false, "there", "outdated"],
    [null, "there", "relevance unknown"],
    [true, "gone", "evidence is gone, or is not what it was"],
    [true, "part", "evidence is there, but not of all checks"],
    [true, "unread", "evidence cannot be read now"],
    [true, "none", "no evidence was kept"],
  ];
  const run = await runOf(request, 36), d = await demoAnswer(request, `runs/${run}`), original = d.verifications[0];
  d.verifications = [original, ...cases.map(([counts, evidence], i) => ({ ...original, number: i + 2, counts, evidence }))];
  await page.route(`**/api/runs/${run}*`, (route) => route.fulfill({ json: d }));
  await go(page, `runs/${run}`);
  const says = rows(page, "Verifications of the run").locator('td[data-label="Says"]');
  await expect(says.locator(".state.ok")).toHaveText("It passed");
  await expect(says.locator(".state.muted")).toHaveText(cases.map(() => "It passed (recorded)"));
  const bars = page.locator(".track .bar.recorded");
  await expect(bars).toHaveCount(cases.length);
  for (const [i, [, , why]] of cases.entries()) await expect(bars.nth(i)).toHaveAccessibleName(`Verification ${i + 2}: passed, ${why}`);
});

test("a PASS from an earlier run of the same ticket stays historical in Reviews and in that run", async ({ page, request }) => {
  const list = await demoAnswer(request, "reviews?ticket=36"), [earlier] = list.reviews;
  expect(earlier).toMatchObject({ issue: 36, status: "pass", counts: true, evidence: "there" });
  // Both runs have review 1 of the same commit, and both still have their evidence.
  const later = { ...earlier, run_id: `run_${"1".repeat(26)}`, seq: earlier.seq + 1 };
  const run = await demoAnswer(request, `runs/${earlier.run_id}`);
  earlier.counts = false;
  run.reviews[0].counts = false;
  run.verifications[0].counts = false;
  await page.route("**/api/reviews*", (route) => route.fulfill({ json: { ...list, reviews: [later, earlier], total: 2 } }));
  await page.route(`**/api/runs/${earlier.run_id}*`, (route) => route.fulfill({ json: run }));
  await go(page, "reviews?period=all&ticket=36");
  const reviews = rows(page, "Reviews");
  await expect(reviews).toHaveCount(2);
  await expect(reviews.first().locator('td[data-label="Verdict"] .state.ok')).toHaveText("Passed");
  await expect(reviews.first()).toContainText("Nothing newer, evidence is there");
  await expect(reviews.last().locator('td[data-label="Verdict"] .state.muted')).toHaveText("Passed (recorded)");
  await expect(reviews.last()).toContainText(/Outdated: something newer took its place.*Evidence is there/s);
  await reviews.last().getByRole("link", { name: "#36" }).click();
  await expect(page).toHaveURL(new RegExp(`/runs/${earlier.run_id}`));
  const review = page.getByRole("article", { name: "Review 1" });
  await expect(review.locator(".head .state.muted")).toHaveText("Passed (recorded)");
  await expect(review).toContainText(/Outdated: something newer took its place.*Evidence is there/s);
  await expect(page.getByRole("button", { name: /^Review 1: passed, outdated/ })).toHaveClass(/recorded/);
  await expect(rows(page, "Verifications of the run").locator('td[data-label="Says"] .state.muted')).toHaveText("It passed (recorded)");
});

test("the implementation and the reviews are counted apart", async ({ page, request }) => {
  await go(page, "usage?period=all");
  const by = rows(page, "Implementation and review");
  await expect(by.nth(0)).toHaveText(/^Implementation16354,900 \+ 2 unknown54,100 \+ 2 unknown≈ \$2\.31 \+ 5 unknown$/);
  await expect(by.nth(1)).toHaveText(/^Review632,300 \+ 1 unknown3,440 \+ 1 unknown≈ \$0\.12 \+ 4 unknown$/);
  await page.getByLabel("For").selectOption("review");
  await expect(rows(page, "Sessions")).toHaveCount(6);
  await expect(page.locator(".figures")).toContainText("≈ $0.12");
  await go(page, `runs/${await runOf(request, 38)}`);
  await expect(page.getByRole("article", { name: "Review 2" })).toContainText("tokens 8,100, cost unknown");
  await go(page, "overview?period=all");
  await expect(page.locator(".figures")).toContainText("implementation 409K + 2 unknown, review 35.7K + 1 unknown");
  await expect(page.locator(".figures")).toContainText("implementation ≈ $2.31 + 5 unknown, review ≈ $0.12 + 4 unknown");
  await go(page, "runs?period=all&ticket=209");
  await expect(rows(page, "Runs").first()).toContainText(/unknown.*review: ≈ \$0\.12 \+ 1 unknown/s);
});

test("Runs warns about omitted projects with and without matching runs", async ({ page, request }) => {
  const d = await demoAnswer(request, "runs?ticket=36");
  const partial = { ...d, damaged: 1 }, empty = { ...d, runs: [], total: 0, next: null, damaged: 2 };
  await page.route("**/api/runs*", (route) => {
    const ticket = new URL(route.request().url()).searchParams.get("ticket");
    return route.fulfill({ json: ticket === "36" ? partial : empty });
  });
  await go(page, "runs?period=all&ticket=36");
  const warning = page.locator("main > p.bad");
  await expect(warning).toHaveText("1 project cannot be shown here in full: their runs do not add up.");
  await expect(row(page, "Runs", 36)).toBeVisible();
  await go(page, "runs?period=all&ticket=12345");
  await expect(warning).toHaveText("2 projects cannot be shown here in full: their runs do not add up.");
  await expect(page.getByRole("heading", { name: "No matching runs to show" })).toBeVisible();
  await expect(page.getByRole("table", { name: "Runs" })).toHaveCount(0);
  await expect(page.locator("main")).not.toContainText("Nothing ran in this period");
});

test("a ticket whose runs do not add up says so in every column", async ({ page }) => {
  await page.route("**/api/tickets*", async (route) => { const r = await route.fetch(), d = await r.json(); d.damaged = 1; d.tickets = d.tickets.map((t) => (t.issue === 36 ? { ...t, seen: { ...t.seen, before: null }, runs: null, run: null, verification: null, verification_damaged: true, review: null, review_damaged: true } : t)); await route.fulfill({ response: r, json: d }); });
  await go(page, "tickets?period=all");
  await expect(row(page, "Tickets", 36).locator(".bad", { hasText: "damaged" })).toHaveCount(3);
  await expect(row(page, "Tickets", 36)).toContainText("it is not known what happened since");
  await expect(row(page, "Tickets", 38)).toContainText("Finished");
});

test("what a verification left out, and what nobody knows, breaks no page", async ({ page, request }) => {
  const change = (v) => ({ ...v, status: "skip", counts: null, evidence: "part" });
  await page.route("**/api/tickets*", async (route) => { const r = await route.fetch(), d = await r.json(); d.tickets = d.tickets.map((t) => (t.verification ? { ...t, verification: change(t.verification), pulls: t.pulls.map((p) => ({ ...p, commit_is: "unsure" })) } : t)); await route.fulfill({ response: r, json: d }); });
  await page.route("**/api/runs/run_*", async (route) => { const r = await route.fetch(), d = await r.json(); await route.fulfill({ response: r, json: { ...d, verifications: d.verifications.map(change) } }); });
  await go(page, "tickets?period=all");
  await expect(row(page, "Tickets", 36)).toContainText(/evidence may be missing or unreadable, or its relevance is unknown.*Left something out.*Not recorded whether it counts.*Evidence is there, but not of all checks/s);
  await go(page, `runs/${await runOf(request, 36)}`);
  await expect(page.getByRole("button", { name: "Verification 1: left something out" })).toBeVisible();
});

test("a pull request says it if a review found something in its commit", async ({ page }) => {
  await page.route("**/api/tickets*", async (route) => { const r = await route.fetch(), d = await r.json(); d.tickets = d.tickets.map((t) => ({ ...t, pulls: t.issue === 36 ? t.pulls.map((p) => ({ ...p, commit_is: "found" })) : t.pulls })); await route.fulfill({ response: r, json: d }); });
  await go(page, "tickets?period=all");
  await expect(row(page, "Tickets", 36).locator(".bad")).toHaveText("a review says that something in its commit has to be settled");
  await expect(row(page, "Tickets", 36)).not.toContainText("review recorded PASS for this commit");
});

test("a pull request distinguishes a verification PASS, a FAIL and work on a different commit", async ({ page, request }) => {
  const d = await demoAnswer(request, "tickets"), t = d.tickets.find((t) => t.issue === 36);
  t.pulls = ["verified", "failed", "another", "implemented", "observed"].map((commit_is, i) => ({ ...t.pulls[0], number: 40 + i, commit_is }));
  await page.route("**/api/tickets*", (route) => route.fulfill({ json: d }));
  await go(page, "tickets?period=all");
  const pulls = row(page, "Tickets", 36).locator('td[data-label="Pull request"] li');
  await expect(pulls.nth(0)).toContainText("verification recorded PASS for this commit");
  await expect(pulls.nth(1).locator(".bad")).toHaveText("verification recorded FAIL for this commit");
  await expect(pulls.nth(2)).toContainText("its commit differs from the latest recorded work");
  await expect(pulls.nth(3)).toContainText("implementation recorded for this commit");
  await expect(pulls.nth(4).locator(".warn")).toHaveText("commit observed without a confirmed implementation");
  await expect(pulls.nth(4)).not.toContainText("implementation recorded for this commit");
  await expect(pulls.filter({ hasText: /approved|verified here|reviewed here/ })).toHaveCount(0);
});

test("while another attempt goes on, a commit that can be of it is not called another one", async ({ page }) => {
  await page.route("**/api/tickets*", async (route) => { const r = await route.fetch(), d = await r.json(); d.tickets = d.tickets.map((t) => ({ ...t, pulls: t.issue === 38 ? t.pulls.map((p) => ({ ...p, commit_is: "unknown" })) : t.pulls })); await route.fulfill({ response: r, json: d }); });
  await go(page, "tickets?period=all");
  await expect(row(page, "Tickets", 38)).toContainText("the latest attempt may still be running or its work was not measured");
  await expect(row(page, "Tickets", 38)).not.toContainText("its commit differs from the latest recorded work");
});

test("a diagnosis is said to be one, and never that it counts", async ({ page, request }) => {
  const change = (v) => ({ ...v, head_sha: null, counts: null });
  await page.route("**/api/tickets*", async (route) => { const r = await route.fetch(), d = await r.json(); d.tickets = d.tickets.map((t) => (t.verification ? { ...t, verification: change(t.verification) } : t)); await route.fulfill({ response: r, json: d }); });
  await page.route("**/api/runs/run_*", async (route) => { const r = await route.fetch(), d = await r.json(); await route.fulfill({ response: r, json: { ...d, verifications: d.verifications.map(change) } }); });
  await page.setViewportSize({ width: 320, height: 640 });
  for (const [where, its] of [["tickets?period=all", () => row(page, "Tickets", 36)], [`runs/${await runOf(request, 36)}`, () => rows(page, "Verifications of the run").first()]]) {
    await go(page, where);
    await expect(its()).toContainText("A diagnosis: not recorded whether it still holds");
    expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThanOrEqual(0);
  }
  await expect(page.getByRole("button", { name: /^Diagnosis 1: / })).toBeVisible();
});

test("a chart of a long time says what it leaves out, and of which year a day is", async ({ page }) => {
  await page.route("**/api/usage*", async (route) => { const r = await route.fetch(), d = await r.json(); d.days = ["2024-01-15", "2026-01-15"].map((day) => ({ ...d.days[0], day })); await route.fulfill({ response: r, json: d }); });
  await go(page, "usage?period=all");
  await expect(page.locator(".days.tokens .col")).toHaveCount(2);
  await expect(page.locator(".days.tokens")).toContainText("Days without a session are left out.");
  await expect(page.locator(".days.tokens")).toContainText("Only the last 2 days with a session are here.");  // the sum is of more sessions than these days have
  await expect(page.locator(".days.tokens .ends")).toContainText(/2024.*2026/s);
});

test("a chart of many days stays in its place on a small screen", async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 640 });
  await page.route("**/api/usage*", async (route) => { const r = await route.fetch(), d = await r.json(); d.days = ["2025-01-15", "2026-02-19"].map((day) => ({ ...d.days[0], day })); await route.fulfill({ response: r, json: d }); });
  await go(page, "usage?period=all");
  const chart = page.locator(".days.tokens");
  await expect(chart.locator(".col")).toHaveCount(401);
  expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThanOrEqual(0);
  const at = await chart.locator(".wide").evaluate((x) => ({ more: x.scrollWidth - x.clientWidth, left: x.scrollLeft }));
  expect(at.more).toBeGreaterThan(0);
  expect(Math.abs(at.left - at.more)).toBeLessThanOrEqual(1);  // and shows its last days
  await chart.locator(".most").scrollIntoViewIfNeeded();  // down the page. The chart itself is not moved by that
  await expect(chart.locator(".most")).toBeInViewport();
  await expect(chart.locator(".ends span").last()).toBeInViewport();
  await chart.locator(".wide").evaluate((x) => { x.scrollLeft = 40; });
  await page.evaluate(() => draw(true));  // it is drawn again, and nobody loses their place
  expect(await chart.locator(".wide").evaluate((x) => x.scrollLeft)).toBe(40);
});

test("a review that says that something is wrong and gives no answer is told to everybody", async ({ page }) => {
  await page.route("**/api/tickets*", async (route) => { const r = await route.fetch(), d = await r.json(); d.tickets = d.tickets.map((t) => (t.issue === 36 ? { ...t, pulls: [], review: { ...t.review, status: "inconclusive", alarm: true, found: { critical: 0, high: 0, medium: 0, low: 0 } } } : t)); await route.fulfill({ response: r, json: d }); });
  await go(page, "tickets?period=all");
  await expect(row(page, "Tickets", 36)).toContainText(/No answer.*It said that something is wrong. A person has to look..*0 findings/s);
});

test("the journal says it if a review said that something is wrong", async ({ page }) => {
  await page.route("**/api/events*", async (route) => { const r = await route.fetch(), d = await r.json(); await route.fulfill({ response: r, json: { ...d, events: d.events.map((e) => ("alarm" in e ? { ...e, alarm: true, event: { ...e.event, payload: { ...e.event.payload, status: "inconclusive", critical: 0, high: 0, medium: 0, low: 0 } } } : e)) } }); });
  await go(page, "journal?period=all&kind=verification");
  await expect(page.getByRole("table", { name: "Events" }).getByText(/said that something is wrong, and gave no answer: a person has to look/).first()).toBeVisible();
});

test("a review event without its warning record does not give an all clear", async ({ page }) => {
  await page.route("**/api/events*", async (route) => {
    const r = await route.fetch(), d = await r.json();
    for (const e of d.events) if (e.event?.payload.gate === "review") e.alarm = null;
    await route.fulfill({ response: r, json: d });
  });
  await go(page, "journal?period=all&kind=verification&ticket=36");
  const review = page.locator(".journal summary").filter({ hasText: "Review 1 passed" });
  await expect(review).toContainText("Warning status unknown. 0 critical or high findings, 1 smaller finding");
  await expect(review.locator(".lamp-warn")).toHaveCount(1);
  await expect(review).not.toContainText("0 to settle before a merge");
});

test("a timeline with many marks keeps all of them on a small screen", async ({ page, request }) => {
  await page.setViewportSize({ width: 320, height: 640 });
  await page.route("**/api/runs/run_*", async (route) => {
    const r = await route.fetch(), d = await r.json(), one = d.events.find((e) => e.event && e.event.type === "checkpoint.written");
    await route.fulfill({ response: r, json: { ...d, events: [...Array.from({ length: 30 }, () => one), ...d.events] } });
  });
  await go(page, `runs/${await runOf(request, 38)}`);
  const lane = await page.locator(".track .lane.line").boundingBox(), marks = await page.locator(".track .mark").evaluateAll((all) => all.map((x) => { const b = x.getBoundingClientRect(); return b.left + b.width / 2; }));
  expect(marks.length).toBeGreaterThan(30);
  for (const x of marks) { expect(x).toBeGreaterThanOrEqual(lane.x - 1); expect(x).toBeLessThanOrEqual(lane.x + lane.width + 1); }
  for (let i = 1; i < marks.length; i++) expect(marks[i] - marks[i - 1]).toBeGreaterThanOrEqual(23.5);  // none is on another one: each can be touched
  await page.locator(".track .mark").first().click();  // it comes into view, and nothing is in front of it
  await page.locator(".track .mark").last().click();
  expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThanOrEqual(0);
});

// Check the actual hit areas, not just the distance between the centres of two icons.
const lanesFit = (lanes) => lanes.evaluateAll((all) => all.length > 0 && all.every((lane) => {
  const bounds = lane.getBoundingClientRect();
  let right = bounds.left;
  for (const button of lane.children) {
    const box = button.getBoundingClientRect();
    if (box.width < 24 || box.height < 24 || box.left < right - 0.1 || box.right > bounds.right + 0.1) return false;
    right = box.right;
  }
  return true;
}));

test("same-second bars and marks stay in order even when the lane shrinks below 240 px", async ({ page, request }) => {
  await page.setViewportSize({ width: 1400, height: 800 });
  // A stream refresh may ask again during the last click. Materialize the
  // synthetic answer once, outside the route, so every redraw sees the same run.
  const run = await runOf(request, 38);
  const response = await request.get(`api/runs/${run}`);
  expect(response.ok()).toBe(true);
  const d = await response.json(), end = new Date(d.ended_at);
  end.setUTCSeconds(17);
  d.ended_at = end.toISOString();
  for (const { event } of d.events) if (event) event.recorded_at = d.ended_at;
  for (const item of [...d.sessions, ...d.verifications, ...d.reviews]) Object.assign(item, { started_at: d.ended_at, recorded_at: d.ended_at, duration_ms: 0 });
  const lease = d.events.filter(({ event }) => ["lease.acquired", "lease.released"].includes(event?.type));
  d.events.unshift(...lease);
  await response.dispose();
  await page.route(`**/api/runs/${run}*`, (route) => route.fulfill({ json: d }));
  await go(page, `runs/${run}`);
  const lanes = page.locator(".track .lane"), marks = page.locator(".track .mark");
  await expect(lanes).toHaveCount(5);
  await expect(marks).toHaveCount(6);
  await expect(page.locator(".track .bar.held").nth(1)).toBeVisible();
  const bars = page.locator(".track .bar:not(.held)");
  expect(await bars.evaluateAll((all) => all.map((x) => x.getAttribute("aria-label").split(":")[0]))).toEqual(["Attempt 1", "Attempt 2", "Verification 1", "Verification 2", "Review 1", "Review 2"]);
  for (const width of [1400, 320, 768, 320]) {
    await page.setViewportSize({ width, height: 640 });
    if (width === 320) expect((await lanes.last().boundingBox()).width).toBeLessThan(240);
    await expect.poll(() => lanesFit(lanes)).toBe(true);
    expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThanOrEqual(0);
  }
  await bars.first().click();
  await expect(bars.first()).toHaveAccessibleDescription(/\d\d:\d\d:17.* to .*\d\d:\d\d:17/);
  await expect(page.getByRole("tooltip")).toContainText(/Attempt 1.*\d\d:\d\d:17.* to .*\d\d:\d\d:17/s);
  await page.keyboard.press("Tab");
  await expect(bars.nth(1)).toBeFocused();
  await expect(page.getByRole("tooltip")).toContainText("Attempt 2");
  await marks.first().click();
  await expect(page.getByRole("tooltip")).toContainText(/Checkpoint: .*\d\d:\d\d:17/s);
  await marks.last().click();
  await expect(page.getByRole("tooltip")).toContainText(/Run finished.*\d\d:\d\d:17/s);
  const refresh = page.waitForResponse((r) => new URL(r.url()).pathname === `/api/runs/${run}`);
  await page.evaluate(() => draw(true));
  expect((await refresh).ok()).toBe(true);
  await expect(marks).toHaveCount(6);
  await expect.poll(() => lanesFit(lanes)).toBe(true);
});

test("the busiest lane can be bars, even at the very start of a run", async ({ page, request }) => {
  await page.setViewportSize({ width: 320, height: 640 });
  await page.route("**/api/runs/run_*", async (route) => {
    const r = await route.fetch(), d = await r.json();
    d.verifications = Array.from({ length: 16 }, (_, i) => ({ ...d.verifications[0], number: i + 1, started_at: d.claimed_at, recorded_at: i ? d.claimed_at : d.ended_at }));
    await route.fulfill({ response: r, json: d });
  });
  await go(page, `runs/${await runOf(request, 38)}`);
  const lane = page.locator(".track .lane").nth(2), bars = lane.getByRole("button");
  await expect(bars).toHaveCount(16);
  expect(await lanesFit(lane)).toBe(true);
  await bars.first().click();
  await expect(page.getByRole("tooltip")).toContainText("Verification 1:");
  await bars.last().click();
  await expect(page.getByRole("tooltip")).toContainText("Verification 16:");
  expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThanOrEqual(0);
});

test("a 64-bit Journal cursor is displayed, paged and replayed without rounding", async ({ page }) => {
  const last = "9223372036854775807";
  await page.route("**/api/events*", async (route) => {
    const r = await route.fetch(), d = await r.json();
    d.events[0] = { event_id: "large-id", event: null, project_id: null };
    d.next = d.last_event_id = "large-id";
    await route.fulfill({ response: r, body: JSON.stringify(d).replaceAll('"large-id"', last) });
  });
  await go(page, "journal?period=all");
  await expect(page.locator("[data-event]").first()).toHaveAttribute("data-event", last);
  await expect(page.getByText(`Event ${last} is damaged, and is not shown`, { exact: true })).toBeVisible();
  await expect(page.getByRole("link", { name: "Older ones" })).toHaveAttribute("href", new RegExp(`before=${last}`));
  await expect.poll(() => page.evaluate((id) => {
    source.dispatchEvent(new MessageEvent("journal", { lastEventId: id }));
    source.dispatchEvent(new MessageEvent("journal", { lastEventId: "9" }));
    return String(cursor);
  }, last)).toBe(last);
});

test("one event that is of nothing known does not take the page away", async ({ page }) => {
  const odd = (e) => (e.event && e.event.payload_schema === "usage.observed.review/1" ? { ...e, event: { ...e.event, payload: { ...e.event.payload, review: 0 } } } : e);
  await page.route("**/api/events*", async (route) => { const r = await route.fetch(), d = await r.json(); await route.fulfill({ response: r, json: { ...d, events: d.events.map(odd) } }); });
  await go(page, "journal?period=all&kind=usage");
  await expect(page.getByRole("table", { name: "Events" }).locator("tbody tr").filter({ hasText: "Review 0 ended" }).first()).toBeVisible();
});

test("with a project chosen, nothing of another one is there", async ({ page, request }) => {
  const mine = demo().projects["docs-site"];
  for (const where of ["tickets", "runs", "reviews", "journal", "usage", "overview"]) {
    await go(page, `${where}?period=all&project=${mine}`);
    const said = (await page.locator("main > :not(.filters)").allInnerTexts()).join("\n");  // the filter has the names of all
    expect(said).toMatch(/docs-site|#3\d/);
    expect(said).not.toMatch(/billing-api|field-app|#2\d\d|#[78]\d/);
  }
  await go(page, `runs/${await runOf(request, 209)}?project=${mine}`);
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("A run of another project");
  expect(await page.locator("main").innerText()).not.toMatch(/billing-api|209|Codex|Claude/);
  await page.getByRole("link", { name: "Look at it without the filter" }).click();
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("#209 of billing-api");
  await go(page, `tickets?period=all&project=${mine}&ticket=209`);  // it is a number of another one
  await expect(page.getByRole("heading", { name: "No ticket is like that" })).toBeVisible();
});
