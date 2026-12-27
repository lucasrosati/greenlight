// The browser tests of the dashboard: `npm ci && npm test` in this directory. They need Chromium once: `npx playwright install chromium`.
// What is looked at is the synthetic demo, served by the real command. Nothing here reads the registry of whoever runs it.
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { defineConfig } from "@playwright/test";

process.env.GREENLIGHT_CONTROL ??= fs.mkdtempSync(path.join(os.tmpdir(), "greenlight-playwright-"));  // the workers get it from here
export const PORT = 4792;

export default defineConfig({
  testDir: "tests", globalTeardown: "./tests/after.js",
  workers: 1,  // there is one demo, and what a test does to it is there for the next one
  fullyParallel: false,
  forbidOnly: !!process.env.CI,
  timeout: 40_000,
  expect: { timeout: 8_000 },
  reporter: [["list"]],
  use: { baseURL: `http://127.0.0.1:${PORT}/`, browserName: "chromium", viewport: { width: 1360, height: 900 }, locale: "en-US" },
  webServer: {
    command: `"$(bash scripts/find-python.sh)" -B tests/core/dashboard_demo.py --runs 0 --seconds 2 --port ${PORT} --control "$GREENLIGHT_CONTROL"`,
    cwd: "..", url: `http://127.0.0.1:${PORT}/`, reuseExistingServer: false, timeout: 180_000, gracefulShutdown: { signal: "SIGTERM", timeout: 15_000 },
  },
});
