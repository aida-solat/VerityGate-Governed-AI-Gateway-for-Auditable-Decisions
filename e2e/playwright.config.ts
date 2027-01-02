import { defineConfig } from "@playwright/test";

// Browser tests of a stack that is already up, with the demo sign-in. They
// publish documents and make decisions, so use a disposable stack:
//   pnpm install && pnpm exec playwright install chromium
//   E2E_URL=http://127.0.0.1:3010 pnpm test
// A package of its own, so that nothing of it ends up in the dashboard's image.
export default defineConfig({
  workers: 1, // they share one stack
  forbidOnly: !!process.env.CI,
  reporter: "list",
  use: { baseURL: process.env.E2E_URL ?? "http://127.0.0.1:3010", trace: "retain-on-failure" },
});
