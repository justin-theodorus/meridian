import { defineConfig, devices } from '@playwright/test'

// Against a stack that is already running. deploy/smoke-test.sh starts one and sets the variables.
export default defineConfig({
  testDir: 'smoke',
  forbidOnly: !!process.env.CI,
  workers: 1,
  reporter: 'list',
  expect: { timeout: 15_000 },
  use: {
    ...devices['Desktop Chrome'],
    baseURL: process.env.DASHBOARD_URL ?? 'http://127.0.0.1:8000',
    // Set to `chrome` to use the installed browser instead of Playwright's.
    channel: process.env.DASHBOARD_BROWSER_CHANNEL,
    screenshot: 'only-on-failure',
  },
})
