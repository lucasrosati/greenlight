// What is on the pages, for whoever sees them, and with which filters. These do not change the demo.
import { PAGES, demo, expect, go, runOf, test } from "./help.js";

test("the pages, with the mouse and with the keyboard", async ({ page }) => {
  await page.goto("/");
  await expect(page.locator("main h1")).toHaveText("Overview");
  for (const [name, title] of Object.entries(PAGES)) {
    await page.getByRole("navigation", { name: "Pages" }).getByRole("link", { name: title }).click();
    await expect(page.getByRole("heading", { level: 1 })).toHaveText(title);
    await expect(page).toHaveURL(new RegExp(`#/${name}`));
    await expect(page.getByRole("navigation", { name: "Pages" }).locator("[aria-current=page]")).toHaveText(title);
    await expect(page).toHaveTitle(`${title} – Greenlight (synthetic data)`);
  }
  await page.goBack();
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("Event Journal");
  await page.reload();
  await expect(page.locator("#live")).toHaveText("Live");
  await page.keyboard.press("Tab");
  await expect(page.getByRole("link", { name: "Skip to the content" })).toBeFocused();
  for (let i = 0; i < 4; i++) await page.keyboard.press("Tab");
  await expect(page.getByRole("link", { name: "Runs", exact: true })).toBeFocused();
  await page.waitForTimeout(700);  // the page was drawn again meanwhile, and nobody lost their place
  await expect(page.getByRole("link", { name: "Runs", exact: true })).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("Runs");
  await expect(page.getByRole("heading", { level: 1 })).toBeFocused();
});

test("every page says that the data was made up", async ({ page, request }) => {
  for (const where of [...Object.keys(PAGES), `runs/${await runOf(request, 81)}`]) {
    await go(page, where);
    await expect(page.getByRole("note")).toContainText("Synthetic data.");
    await expect(page.locator("#source")).toHaveText("Synthetic data");
    await expect(page.locator("h1")).toHaveCount(1);
  }
});

test("the overview says what waits for somebody", async ({ page }) => {
  await go(page, "overview");
  const waits = page.locator("section", { has: page.getByRole("heading", { name: "Waits for somebody" }) });
  await expect(waits.getByRole("listitem")).toHaveCount(2);
  await expect(waits).toContainText(/Interrupted\s*#211 of billing-api/);
  await expect(waits).toContainText(/Blocked\s*#81 of field-app/);
  await expect(page.locator(".figures")).toContainText("1 interrupted, 1 blocked");
  await waits.getByRole("link", { name: "#81" }).click();
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("#81 of field-app");
});

test("filters by project, state, provider and period are in the address and stay", async ({ page }) => {
  await go(page, "runs?period=all");
  const rows = page.getByRole("table", { name: "Runs" }).locator("tbody tr"), tickets = () => rows.locator("td:first-child").allInnerTexts();
  await expect(rows).toHaveCount(13);
  await page.getByLabel("State").selectOption("blocked");
  await expect.poll(tickets).toEqual(["#81"]);
  await expect(page).toHaveURL(/state=blocked/);
  await page.reload();
  await expect.poll(tickets).toEqual(["#81"]);
  await expect(page.getByLabel("State")).toHaveValue("blocked");
  await page.getByLabel("State").selectOption("");
  await page.getByLabel("Provider").selectOption("codex");
  await expect.poll(tickets).toEqual(["#211", "#209", "#207", "#204"]);
  await page.getByLabel("Period").selectOption("24h");
  await expect.poll(tickets).toEqual(["#211"]);  // it began before that, and is open
  await page.getByRole("button", { name: "Clear" }).click();
  await expect.poll(async () => (await tickets()).length).toBe(13);
  await page.getByLabel("Project", { exact: true }).selectOption({ label: "docs-site" });
  await expect.poll(tickets).toEqual(["#38", "#35", "#36", "#33", "#28", "#31"]);
  await page.getByRole("navigation", { name: "Pages" }).getByRole("link", { name: "Usage" }).click();  // the project goes along
  await expect(page.getByLabel("Project", { exact: true })).toHaveValue(demo().projects["docs-site"]);
  await expect(page.getByRole("table", { name: "Sessions" })).not.toContainText("billing-api");
  await page.getByRole("navigation", { name: "Projects" }).getByRole("link", { name: "field-app" }).click();
  await expect(page.getByRole("table", { name: "Sessions" }).locator("tbody tr").first()).toContainText("field-app");
  await page.getByLabel("Period").selectOption("custom");
  await page.getByLabel("From").fill("2020-01-01");
  await page.getByLabel("To", { exact: true }).fill("2020-01-02");
  await expect(page.getByText("None in this period.").first()).toBeVisible();
});

test("an address that is none says so", async ({ page }) => {
  await go(page, "runs?state=canary");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("This address cannot be read");
  await go(page, `runs/run_${"0".repeat(26)}`);
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("There is no such run");
  await page.getByRole("link", { name: "To the overview" }).click();
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("Overview");
});

test("the timeline of a run that was interrupted and went on", async ({ page, request }) => {
  await go(page, `runs/${await runOf(request, 207)}`);
  await expect(page.locator(".story li > span")).toHaveText([/Run began at commit [0-9a-f]{10}/, "Took the lease of the repository", "The ticket was claimed", "Now implementing: its worktree is ready", "Attempt 1 began", /Attempt 1 ended: done. Tokens 41.5K, cost unknown/, "Now implemented: attempt 1 implemented it",
    "Checkpoint: implemented", "Interrupted: its holder is gone", "Checkpoint: interrupted", "Went on after an interruption", "Let go of the lease", "Run finished"]);
  await expect(page.locator(".bar.held")).toHaveCount(2);  // two times at work, and a gap between them
  const session = page.getByRole("button", { name: /^Attempt 1: done/ });
  await session.focus();
  await expect(page.getByRole("tooltip")).toContainText("Codex, 18 min 53 s");
  await page.keyboard.press("Escape");
  await expect(page.getByRole("tooltip")).toBeHidden();
  await expect(page.locator(".phases [aria-current]")).toHaveText("Implemented");
  await expect(page.locator(".phases .lamp-ok")).toHaveCount(0);
  await expect(page.getByText("“Implemented” is not “verified”")).toBeVisible();
  await expect(page.getByRole("heading", { name: "Verifications" }).locator("..")).toContainText("None yet.");
});

test("a run that was verified, criterion by criterion", async ({ page, request }) => {
  await go(page, `runs/${await runOf(request, 36)}`);
  await expect(page.locator(".phases [aria-current]")).toHaveText("Reviewing");
  await expect(page.locator(".phases .lamp-ok")).toHaveCount(0);
  await expect(page.getByText("No phase grants approval to merge.")).toBeVisible();
  await expect(page.locator(".story li > span").filter({ hasText: /erif/ })).toHaveText(["Now verifying: verification 1 began", "Verification 1 passed: 2 of 2 criteria met", "Checkpoint: verified"]);
  await expect(page.locator(".story li > span").filter({ hasText: /eview/ })).toHaveText(["Now reviewing: review 1 began", /^Review 1 ended\. Tokens 5\.9K/, "Review 1 passed: 0 to settle before a merge, 1 smaller finding", "Checkpoint: reviewed"]);
  const row = page.getByRole("table", { name: "Verifications of the run" }).locator("tbody tr");
  await expect(row).toHaveCount(1);
  await expect(row).toContainText(/commit [0-9a-f]{10}.*It passed.*AC1 PASS.*AC2 PASS.*links-work PASS.*site-builds PASS/);
  await expect(page.getByText("Nothing goes on because of one")).toBeVisible();
  await go(page, "journal?period=30d&kind=verification&ticket=36");
  await expect(page.locator("[data-event]")).toHaveCount(2);
});

test("a run that is blocked, with its budget", async ({ page, request }) => {
  await go(page, `runs/${await runOf(request, 81)}`);
  await expect(page.locator(".phases li")).toHaveText(["Claimed", "Implementing", "Implemented", "Verifying", "Reviewing", "Blocked"]);
  await expect(page.locator(".story")).toContainText("Now blocked: an approval of the claim could not be used");
  await expect(page.locator(".meter")).toHaveCount(5);
  await expect(page.getByRole("meter", { name: "Budget of the run in tokens" })).toHaveAttribute("aria-valuenow", "71");
  await expect(page.locator(".meter").nth(3)).toContainText("85,700 of 120,000");
  await expect(page.getByRole("table", { name: "Sessions of the run" }).locator("tbody tr")).toHaveCount(2);
});

test("what is not known is never 0, and an estimate says that it is one", async ({ page, request }) => {
  await go(page, `runs/${await runOf(request, 211)}`);
  const cells = page.getByRole("table", { name: "Sessions of the run" }).locator("tbody td");
  await expect(cells.nth(5)).toHaveText(/^unknown\s*$/);
  await expect(cells.nth(6)).toHaveText(/^unknown\s*$/);
  await go(page, "usage?period=all");
  const by = page.getByRole("table", { name: "By provider" });
  const row = (who, role) => by.locator("tr", { hasText: who }).filter({ hasText: role }).locator("td");
  await expect(row("Codex", "implementation").nth(4)).toHaveText("unknown");
  await expect(row("Codex", "implementation").nth(2)).toHaveText("100,400 + 1 unknown");
  await expect(row("Claude Code", "implementation").nth(4)).toHaveText("≈ $2.31 + 1 unknown");
  await expect(row("Claude Code", "review").nth(4)).toHaveText("≈ $0.12 + 1 unknown");
  await expect(row("Codex", "review").nth(4)).toHaveText("unknown");
  await expect(page.locator(".figures")).toContainText("estimated, 9 sessions unknown");
  await expect(page.locator("main")).not.toContainText(/\$0(\.00)?\b(?!\.)/);
  await page.locator("details", { hasText: "The numbers" }).first().locator("summary").click();
  await expect(page.getByRole("table", { name: "tokens by day" })).toContainText("+ 1 unknown");
});

test("when nothing is known, nothing is said to be observed", async ({ page, request }) => {
  const run = await (await request.get(`api/runs/${await runOf(request, 211)}`)).json(), at = new Date(run.sessions[0].started_at);  // the only session of its day, and it said nothing
  const day = [at.getFullYear(), at.getMonth() + 1, at.getDate()].map((n) => String(n).padStart(2, "0")).join("-"), q = `project=${run.project_id}&period=custom&from=${day}&to=${day}`;
  await go(page, `usage?${q}`);
  const figure = (name) => page.locator(".figures > div", { has: page.locator("dt", { hasText: new RegExp(`^${name}$`) }) });
  for (const name of ["Tokens in", "Tokens out"]) {
    await expect(figure(name).locator(".big")).toHaveText("unknown");
    await expect(figure(name).locator(".small")).toHaveText("nothing is known: 1 session did not say");
  }
  await expect(figure("Cost").locator(".small")).toHaveText("no cost is known");
  await go(page, `overview?${q}`);
  await expect(figure("Tokens").locator(".small")).toHaveText("nothing is known: 1 session did not say");
  await go(page, "usage?period=custom&from=2020-01-01&to=2020-01-02");
  await expect(figure("Tokens in").locator(".small")).toHaveText("no session in this period");
  await go(page, "usage?period=all");
  await expect(figure("Tokens in").locator(".small")).toHaveText("observed, 3 sessions unknown");
  await page.route("**/api/usage*", async (route) => { const r = await route.fetch(), d = await r.json(); Object.assign(d.total, { sessions: 1, open: 1, input_tokens: null, output_tokens: null, cost_usd: null, tokens_unknown: 0, cost_unknown: 0 }); await route.fulfill({ response: r, json: d }); });
  await go(page, "usage?period=30d");
  await expect(figure("Tokens in").locator(".small")).toHaveText("no session has ended yet");
});

test("the journal shows an event as it was written", async ({ page }) => {
  await go(page, "journal?period=all");
  const rows = page.getByRole("table", { name: "Events" }).locator("tbody tr"), ids = async () => (await rows.locator("td:first-child").allInnerTexts()).map(Number);
  const first = await ids();
  expect(first).toHaveLength(50);
  expect(first).toEqual([...first].sort((a, b) => b - a));
  await page.getByRole("link", { name: "Older ones" }).click();
  await expect.poll(async () => (await ids())[0]).toBe(first.at(-1) - 1);
  await page.getByLabel("About").selectOption("checkpoint");
  await expect.poll(async () => new Set((await rows.locator("summary").allInnerTexts()).map((t) => t.trim().split(":")[0]))).toEqual(new Set(["Checkpoint"]));
  await rows.first().locator("summary").click();
  const event = JSON.parse(await rows.first().locator("pre").innerText());
  expect([event.type, event.sanitized, event.payload_schema]).toEqual(["checkpoint.written", true, "checkpoint.written/1"]);
});

test("light and dark, as the system or as somebody chose", async ({ page }) => {
  const paper = () => page.evaluate(() => getComputedStyle(document.body).backgroundColor);
  await page.emulateMedia({ colorScheme: "light" });
  await go(page, "overview");
  const light = await paper();
  await page.emulateMedia({ colorScheme: "dark" });
  const dark = await paper();
  expect(dark).not.toBe(light);
  await page.getByLabel("Theme").selectOption("light");
  expect(await paper()).toBe(light);
  await page.reload();
  expect(await paper()).toBe(light);
  await page.emulateMedia({ colorScheme: "light" });
  await page.getByLabel("Theme").selectOption("dark");
  expect(await paper()).toBe(dark);
  await page.getByLabel("Theme").selectOption("auto");
  expect(await paper()).toBe(light);
});

test("from a phone to a wide screen nothing is cut off", async ({ page, request }) => {
  const run = await runOf(request, 81);
  for (const [width, height] of [[320, 640], [375, 812], [430, 932], [768, 1024], [1024, 768], [1440, 900], [1920, 1080]]) {
    await page.setViewportSize({ width, height });
    for (const where of [...Object.keys(PAGES), `runs/${run}`]) {
      await go(page, where);
      expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth), `${where} at ${width}`).toBeLessThanOrEqual(0);
    }
    const nav = await page.getByRole("navigation", { name: "Pages" }).getByRole("link", { name: "Runs" }).boundingBox();
    expect(nav.height).toBeGreaterThanOrEqual(width <= 900 ? 44 : 36);
  }
});

test("nothing on it gives an order", async ({ page, request }) => {
  for (const where of [...Object.keys(PAGES), `runs/${await runOf(request, 211)}`]) {
    await go(page, where);
    const words = await page.locator("button:not(.col):not(.bar):not(.mark), input, [role=button], form").evaluateAll((all) => all.map((x) => x.tagName + ":" + (x.type || "") + ":" + (x.type === "text" ? x.id : x.innerText.slice(0, 20))));
    for (const w of words) expect(w).toMatch(/^(BUTTON:button:Clear|INPUT:date:|INPUT:text:f-ticket$|FORM::)/);
  }
  for (const method of ["post", "put", "delete", "patch"]) expect((await request[method]("api/runs", { data: {} })).status()).toBe(405);
});

test("a text of somebody else stays a text, and a damaged project is said to be", async ({ page }) => {
  const evil = "<img src=x onerror=document.title='owned'>";
  await page.route("**/api/projects*", async (route) => { const r = await route.fetch(), d = await r.json(); d.projects[0].alias = evil; d.projects[1] = { project_id: d.projects[1].project_id, alias: null, damaged: true }; await route.fulfill({ response: r, json: d }); });
  await go(page, "projects");
  await expect(page.getByRole("heading", { name: evil })).toBeVisible();
  await expect(page.locator("main img")).toHaveCount(0);
  await expect(page.locator(".alarm")).toContainText("Its records do not add up");
  await expect(page.locator("main > section")).toHaveCount(3);
  await expect(page).not.toHaveTitle(/owned/);
});

test("without reading rights it says so, and what was there stays", async ({ page }) => {
  await go(page, "overview");
  await expect(page.locator("#live")).toHaveText("Live");
  await page.route("**/api/{summary,projects}*", (route) => route.fulfill({ status: 503, json: { error: "the registry cannot be read now" } }));
  await page.evaluate(() => { document.dispatchEvent(new Event("visibilitychange")); });
  await expect(page.locator("#live")).toHaveText("No answer to this: the page is not of now");
  await expect(page.locator(".figures")).toContainText("Runs");
  const again = page.waitForRequest(/api\/stream/);  // a new stream says that events come. It does not say that this page is of now
  await page.evaluate(() => { window.said = []; new MutationObserver(() => window.said.push(document.getElementById("live").textContent)).observe(document.getElementById("live"), { childList: true }); document.dispatchEvent(new Event("visibilitychange")); });
  await again;
  await page.waitForTimeout(1500);
  expect(await page.evaluate(() => window.said)).not.toContain("Live");
  await expect(page.locator("#live")).toHaveText("No answer to this: the page is not of now");
  let streams = 0;  // a new one says "Live" by itself. From here on it is the answers that say it
  page.on("request", (r) => { if (r.url().includes("/api/stream")) streams += 1; });
  const to = (where) => page.evaluate((x) => { location.hash = x; }, `#/${where}`), live = page.locator("#live");
  await page.unrouteAll();
  await to("usage");
  await expect(live).toHaveText("Live");
  await page.route("**/api/{usage,projects}*", (route) => route.abort());
  await to("usage?period=all");
  await expect(live).toHaveText("The dashboard does not answer");
  await page.unrouteAll();
  await to("runs/run_00000000000000000000000000");  // that there is none is an answer too
  await expect(page.getByRole("heading", { name: "There is no such run" })).toBeVisible();
  await expect(live).toHaveText("Live");
  expect(streams).toBe(0);
  let let_go;  // the stream is back, and the answer to the next question is not there yet: the page is not of now
  const held = new Promise((done) => { let_go = done; });
  await page.route("**/api/projects*", async (route) => { await held; await route.continue(); });
  const stream = page.waitForResponse(/api\/stream/);
  await page.evaluate(() => { document.dispatchEvent(new Event("visibilitychange")); source.dispatchEvent(new Event("error")); });
  await stream;
  await page.waitForTimeout(700);
  await expect(live).toHaveText("Connecting again");
  let_go();
  await expect(live).toHaveText("Live");
  await page.unrouteAll();
  let old;  // an answer that was asked for before the stream was lost, and comes after that
  const late = new Promise((done) => { old = done; });
  await page.route("**/api/projects*", async (route) => { await late; await route.continue(); });
  const asked = page.waitForRequest(/api\/projects/);
  await to("usage?period=7d");
  await asked;
  await page.evaluate(() => { source.dispatchEvent(new Event("error")); });
  await expect(live).toHaveText("Connecting again");
  old();
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("Usage");
  await expect(live).toHaveText("Connecting again");
  // the stream is there again. What is on the page is from before that, so it takes one more answer
  expect(await page.evaluate(() => { source.dispatchEvent(new MessageEvent("hello", { data: JSON.stringify({ journal: known, reset: false }) })); return document.getElementById("live").textContent; })).toBe("Connecting again");
  await expect(live).toHaveText("Live");
});
