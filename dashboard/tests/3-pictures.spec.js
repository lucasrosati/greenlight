// The pictures of docs/dashboard.md: `PICTURES=../docs/images npx playwright test --workers=1 pictures`. They show the synthetic demo, and say so. Without PICTURES they stay in test-results/ until the next run.
import path from "node:path";
import { expect, go, runOf, test } from "./help.js";

const LOOKS = [["overview", "light", 1280, 860], ["overview", "dark", 1280, 860], ["tickets", "light", 1280, 1000], ["reviews", "dark", 1280, 940], ["projects", "light", 1280, 860], ["runs", "dark", 1280, 640], ["run-blocked", "dark", 1280, 1010], ["run-resumed", "light", 1280, 860], ["run-reviewed", "light", 1280, 2560], ["run-verified", "light", 1280, 2040], ["journal", "light", 1280, 760], ["usage", "dark", 1280, 1100], ["overview-phone", "dark", 390, 844], ["run-phone", "light", 390, 844]];

test("the pictures of the documentation", async ({ page, request }, info) => {
  for (const [name, colorScheme, width, height] of LOOKS) {
    await page.goto("about:blank");  // each as somebody who comes there first
    await page.setViewportSize({ width, height });
    await page.emulateMedia({ colorScheme, reducedMotion: "reduce" });
    const where = name.startsWith("run-") ? `runs/${await runOf(request, { "run-resumed": 207, "run-reviewed": 38, "run-verified": 35 }[name] || 81)}` : name.replace("-phone", "");
    await go(page, `${where}${name.startsWith("run-") ? "" : "?period=30d"}`);
    await expect(page.locator("#live")).toHaveText("Live");
    await page.screenshot({ path: path.join(process.env.PICTURES || info.outputDir, `dashboard-${name}${/phone/.test(name) ? "" : `-${colorScheme}`}.png`) });
  }
});
