// What happens while somebody looks. Each of these leaves its mark on the demo.
import { command, demo, expect, go, oneRun, serve, test } from "./help.js";
import { PORT } from "../playwright.config.js";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

const ids = (page) => page.locator("[data-event]").evaluateAll((rows) => rows.map((r) => Number(r.dataset.event)));

test("a response that crosses a stream reconnect cannot make the page Live", async ({ page }) => {
  // Hold the next scheduled refresh. The old draw must actually finish after hello,
  // before a newer draw can supersede it or make the status Live for the right reason.
  await page.clock.install({ time: new Date("2026-01-01T00:00:00Z") });
  await page.clock.pauseAt(new Date("2026-01-01T00:01:00Z"));
  await go(page, "overview?period=all");
  const live = page.locator("#live");
  await expect.poll(() => page.evaluate(() => stream)).toBe("on");
  await page.clock.runFor(300);
  await expect(live).toHaveText("Live");

  let sent, release;
  const answered = new Promise((resolve) => { sent = resolve; }), held = new Promise((resolve) => { release = resolve; });
  await page.route("**/api/summary*", async (route) => {
    const response = await route.fetch();
    sent();
    await held;
    await route.fulfill({ response });
  }, { times: 1 });
  const old = page.evaluate(async () => {
    const title = document.querySelector("main h1");
    await draw(true);
    return { replaced: !title.isConnected, status: document.getElementById("live").textContent };
  });
  try {
    await answered;
    await page.evaluate(() => {
      source.dispatchEvent(new Event("error"));
      source.dispatchEvent(new MessageEvent("hello", { data: JSON.stringify({ journal: known, reset: false }) }));
    });
    await expect(live).toHaveText("Connecting again");
  } finally {
    release();
  }
  expect(await old).toEqual({ replaced: true, status: "Connecting again" });
  await page.clock.runFor(300);
  await expect(live).toHaveText("Live");
});

test("a run appears, goes on and ends without a reload", async ({ page, request }) => {
  await go(page, "overview");
  await expect(page.locator("#live")).toHaveText("Live");
  await expect(page.getByText("Nothing is at work now.")).toBeVisible();
  await page.evaluate(() => { window.mine = true; });
  await page.locator("details", { hasText: "The numbers" }).locator("summary").click();
  const run = await oneRun(request), now = page.locator("section", { has: page.getByRole("heading", { name: "At work now" }) });
  await expect(now).toContainText("docs-site");
  await expect(now).toContainText("2 of 3", { timeout: 15_000 });
  await run.over();
  await expect(page.getByText("Nothing is at work now.")).toBeVisible();
  await expect(page.locator(".list").last().locator("li").first()).toContainText("Run finished");
  await expect(page.locator("details[open]")).toHaveCount(1);  // what somebody opened stays open
  expect(await page.evaluate(() => window.mine)).toBe(true);
});

test("a review begins, goes on and ends without a reload", async ({ page, request }, its) => {
  its.setTimeout(120_000);
  await go(page, "reviews?period=24h&provider=codex");
  await expect(page.locator("#live")).toHaveText("Live");
  const first = page.getByRole("table", { name: "Reviews" }).locator("tbody tr").first(), before = await page.locator("tbody tr").count();
  await page.evaluate(() => { window.mine = true; });
  const hold = path.join(process.env.GREENLIGHT_CONTROL, "hold");
  fs.writeFileSync(hold, "");  // it ends when somebody has seen that it goes on
  const run = await oneRun(request);
  try {
    await expect(first).toContainText("Not ended", { timeout: 30_000 });
    await expect(first).toContainText("not ended");  // and not 0 s
    const summary = first.locator("summary");
    await summary.focus();
    await summary.evaluate((x) => { window.before = x; });
    await expect.poll(() => page.evaluate(async () => { await draw(true); return window.before.isConnected; })).toBe(false);  // the page is drawn again, also if another drawing was faster, and nobody loses their place
    await expect(summary).toBeFocused();
  } finally {
    fs.rmSync(hold);
  }
  await expect(first).toContainText("Passed", { timeout: 15_000 });
  await expect(page.locator("tbody tr")).toHaveCount(before + 1);
  await run.over();
  await page.getByRole("navigation", { name: "Pages" }).getByRole("link", { name: "Tickets" }).click();
  await expect(page.getByRole("table", { name: "Tickets" }).locator("tbody tr").first()).toContainText(/#4\d.*nobody looked.*Finished.*Passed.*Passed/s);
  expect(await page.evaluate(() => window.mine)).toBe(true);
});

test("the server goes away and comes back: every event is there once", async ({ page, request }) => {
  const { env } = demo();
  await go(page, "journal?period=all");
  await expect(page.locator("#live")).toHaveText("Live");
  const before = await ids(page);
  expect(command(env, "stop").stdout).toContain("stopped");
  await expect(page.locator("#live")).not.toHaveText("Live");
  expect(await ids(page)).toEqual(before);  // what is there stays
  fs.writeFileSync(path.join(process.env.GREENLIGHT_CONTROL, "run"), "");  // the core works on, whether somebody looks or not
  await expect.poll(() => fs.existsSync(path.join(process.env.GREENLIGHT_CONTROL, "run"))).toBe(false);
  const again = await serve(env, PORT);
  await expect(page.locator("#live")).toHaveText("Live", { timeout: 20_000 });
  const newest = async () => (await (await request.get("api/events?limit=50")).json()).events;
  await expect.poll(async () => { const [e] = await newest(); return e.event_id > before[0] && e.event.type; }, { timeout: 30_000 }).toBe("run.finished");
  const all = (await newest()).map((e) => e.event_id);
  await expect.poll(() => ids(page)).toEqual(all);
  const after = await ids(page);
  expect(new Set(after).size).toBe(after.length);
  expect(after[0]).toBeGreaterThan(before[0] + 10);
  expect(again.exitCode).toBeNull();
});

test("a page that nobody sees lets go of its stream, and goes on from its cursor", async ({ page, request }) => {
  await page.addInitScript(() => { let hidden = false; Object.defineProperty(document, "hidden", { get: () => hidden }); window.hide = (x) => { hidden = x; document.dispatchEvent(new Event("visibilitychange")); }; });
  const streams = [];
  page.on("request", (r) => { if (r.url().includes("/api/stream")) streams.push(new URL(r.url()).searchParams); });
  await go(page, "journal?period=all");
  await expect(page.locator("#live")).toHaveText("Live");
  const before = await ids(page);
  await page.evaluate(() => window.hide(true));
  await expect(page.locator("#live")).toHaveText("Paused while hidden");
  await (await oneRun(request)).over();
  expect(await ids(page)).toEqual(before);
  await page.evaluate(() => window.hide(false));
  await expect.poll(() => ids(page)).toEqual((await (await request.get("api/events?limit=50")).json()).events.map((e) => e.event_id));
  expect(streams).toHaveLength(2);
  expect(streams[1].get("after")).toBe(String(before[0]));
  expect(streams[1].get("journal")).toBe(streams[0].get("journal"));
});

test("answers of two registries never make one page", async ({ page }) => {
  await page.route("**/api/runs*", async (route) => { const r = await route.fetch(), d = await r.json(); await route.fulfill({ response: r, json: { ...d, origin: "real", journal: "0".repeat(32) } }); }, { times: 1 });
  await page.route("**/api/runs/run_*", async (route) => { const r = await route.fetch(), d = await r.json(); await route.fulfill({ response: r, json: { ...d, origin: "real", journal: "1".repeat(32) } }); }, { times: 1 });
  let loads = 0;
  page.on("load", () => { loads++; });
  await page.goto("/#/runs?period=all");
  await expect(page.getByRole("table", { name: "Runs" })).toBeVisible();  // the page began anew, and now both are of one
  expect(loads).toBe(2);
  await expect(page.locator("#source")).toHaveText("Synthetic data");
  await page.goto(`/#/runs/run_${"0".repeat(26)}`);  // it is not there in the other one either, and that is no page of this one
  await expect.poll(() => loads).toBe(3);
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("There is no such run");
  await expect(page.getByRole("note")).toBeVisible();  // also a page that has nothing says whose nothing it is
});

test("another registry at the same address: nothing of the synthetic one stays, and it is called real", async ({ page }) => {
  const { env } = demo(), home = fs.mkdtempSync(path.join(os.tmpdir(), "greenlight-empty-"));
  await go(page, "runs?period=all");
  await expect(page.locator("#live")).toHaveText("Live");
  expect(command(env, "stop").stdout).toContain("stopped");
  const other = { ...env, GREENLIGHT_HOME: home };
  try {
    await serve(other, PORT);
    await expect(page.locator("#source")).toHaveText("Real data of this computer", { timeout: 20_000 });
    await expect(page.getByRole("note")).toBeHidden();
    await expect(page.locator("body")).not.toContainText(/docs-site|billing-api|field-app/);
    await expect(page).toHaveTitle("Runs – Greenlight");
    await page.getByRole("link", { name: "Overview" }).click();
    await expect(page.getByRole("heading", { name: "No project is registered on this computer yet" })).toBeVisible();
    expect(command(other, "stop").stdout).toContain("stopped");
    expect(fs.readdirSync(home)).toEqual(["dashboard.lock"]);  // to look at nothing makes nothing
  } finally {
    command(other, "stop");
    fs.rmSync(home, { recursive: true });
    await serve(env, PORT);
  }
  await expect(page.getByRole("note")).toBeVisible({ timeout: 20_000 });  // and back
});
