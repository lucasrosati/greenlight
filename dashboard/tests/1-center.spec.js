// Tickets, reviews, and what counts of them (C4). These do not change the demo.
import { demo, expect, go, runOf, test } from "./help.js";

const rows = (page, name) => page.getByRole("table", { name, exact: true }).locator("tbody tr");
const row = (page, name, ticket) => rows(page, name).filter({ has: page.getByText(`#${ticket}`, { exact: true }) });

test("one place for Issues, pull requests and runs", async ({ page }) => {
  await go(page, "tickets?period=all");
  await expect(rows(page, "Tickets")).toHaveCount(15);
  await expect(row(page, "Tickets", 36)).toContainText(/docs-site.*Completed.*#37 merged.*checks passed.*its commit was reviewed here.*Finished.*reviewing, 1 run.*Passed.*Passed.*Codex, 1 finding/s);
  await expect(row(page, "Tickets", 38)).toContainText(/Open.*something happened since.*#39 open.*checks failed.*its commit is not the one of the last run/s);
  await expect(row(page, "Tickets", 209)).toContainText(/#210 draft.*checks not done yet.*Evidence is gone, or is not what it was/s);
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
  await expect(last.locator(".findings")).toHaveCount(0);
  await expect(page.getByRole("article", { name: "Review 1" })).toContainText(/nobody saw it end.*tokens unknown, cost unknown/s);
  await page.route("**/api/runs/run_*", async (route) => { const r = await route.fetch(), d = await r.json(); for (const x of d.reviews) x.findings = null; await route.fulfill({ response: r, json: { ...d, findings_shown: false } }); });
  await go(page, `runs/${await runOf(request, 38)}`);
  await expect(page.getByRole("article", { name: "Review 1" })).toContainText(/1 high.*What it found is not shown of a real project/s);
  await expect(page.locator("main")).not.toContainText("The old text is lost");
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
  await expect(row(page, "Tickets", 36)).toContainText(/it is not recorded whether its verification counts.*Left something out.*Not recorded whether it counts.*Evidence is there, but not of all checks/s);
  await go(page, `runs/${await runOf(request, 36)}`);
  await expect(page.getByRole("button", { name: "Verification 1: left something out" })).toBeVisible();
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
