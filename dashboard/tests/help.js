import { spawn, spawnSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { expect, test as base } from "@playwright/test";

export const PAGES = { overview: "Overview", tickets: "Tickets", runs: "Runs", reviews: "Reviews", projects: "Projects", journal: "Event Journal", usage: "Usage" };
const control = process.env.GREENLIGHT_CONTROL, root = path.resolve(import.meta.dirname, "../..");
export const demo = () => JSON.parse(fs.readFileSync(path.join(control, "ready.json"), "utf8"));
export const command = (env, ...args) => spawnSync(path.join(root, "bin/greenlight"), ["dashboard", ...args], { env, encoding: "utf8" });
export async function serve(env, port) {  // as a person starts it, until its test is over
  const p = spawn(path.join(root, "bin/greenlight"), ["dashboard", "start", "--port", String(port)], { env, stdio: ["ignore", "pipe", "ignore"] });
  await new Promise((done, failed) => { p.stdout.once("data", done); p.once("exit", () => failed(new Error("the dashboard did not start"))); });
  return p;
}
export async function oneRun(request) {  // the demo does one more run now: resolves when it is over
  const before = (await (await request.get("api/runs?limit=1")).json()).total;
  fs.writeFileSync(path.join(control, "run"), "");
  return { over: () => expect.poll(async () => { const d = await (await request.get("api/runs?limit=1")).json(); return d.total > before && d.runs[0].state; }, { timeout: 45_000 }).toBe("finished") };
}

// every test fails if the page asks anybody else, asks with anything but GET, or complains
export const test = base.extend({
  page: async ({ page, baseURL }, use) => {
    const wrong = [];
    page.on("request", (r) => { if (!r.url().startsWith(baseURL) || r.method() !== "GET") wrong.push(`${r.method()} ${r.url()}`); });
    page.on("pageerror", (e) => wrong.push(String(e)));
    page.on("console", (m) => { if (["error", "warning"].includes(m.type()) && !/Failed to load resource|ERR_CONNECTION|ERR_INCOMPLETE/.test(m.text())) wrong.push(m.text()); });
    try {
      await use(page);
    } finally {
      // A refresh triggered by the stream may still be in route.fetch(). Keep
      // the request context alive until the handlers have actually returned.
      await page.unrouteAll({ behavior: "wait" });
      expect(wrong).toEqual([]);
    }
  },
});
export { expect };
export const go = async (page, where) => { await page.goto(`/#/${where}`); await expect(page.locator("main h1")).toBeVisible(); await expect(page.locator("main")).not.toHaveClass(/waiting/); };
export const runOf = async (request, issue) => (await (await request.get("api/runs?limit=100")).json()).runs.find((r) => r.issue === issue).run_id;
