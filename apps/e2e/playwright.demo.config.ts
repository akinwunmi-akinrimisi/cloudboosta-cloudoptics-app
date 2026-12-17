import { defineConfig, devices } from '@playwright/test'

// The demo build (VITE_API_MODE=demo, served under /demo/), with no API: the application
// diagram's axe, keyboard, export and base-path checks (tests-demo/). The E2E stack's fake AWS
// has no map discovery, so these run on the demo's sample workspace instead. Build it first:
//   VITE_API_MODE=demo VITE_BASE=/demo/ pnpm --filter @cloudoptics/web build
// then `pnpm --filter @cloudoptics/e2e test:demo` serves it with `vite preview` on port 4174.

const WEB_URL = process.env.E2E_DEMO_URL ?? 'http://127.0.0.1:4174'
const PORT = new URL(WEB_URL).port || '4174'
const CI = Boolean(process.env.CI)

export default defineConfig({
  testDir: './tests-demo',
  outputDir: './reports/results-demo',
  timeout: 90_000,
  expect: { timeout: 15_000 },
  fullyParallel: true,
  forbidOnly: CI,
  retries: CI ? 1 : 0,
  workers: 2,
  reporter: [
    ['list'],
    ['html', { outputFolder: 'reports/html-demo', open: 'never' }],
  ],
  use: {
    // Relative paths ('./', './#/applications') resolve under /demo/.
    baseURL: `${WEB_URL}/demo/`,
    acceptDownloads: true,
    trace: 'retain-on-failure',
    screenshot: 'only-on-failure',
    locale: 'en-GB',
    timezoneId: 'Africa/Lagos',
  },
  projects: [
    { name: 'chromium', use: { ...devices['Desktop Chrome'] } },
    { name: 'webkit', use: { ...devices['Desktop Safari'] } },
  ],
  webServer: {
    command: `pnpm --filter @cloudoptics/web preview --host 127.0.0.1 --port ${PORT} --strictPort`,
    cwd: '../..',
    url: `${WEB_URL}/demo/`,
    env: { VITE_BASE: '/demo/', VITE_API_MODE: 'demo' },
    reuseExistingServer: !CI,
    timeout: 120_000,
  },
})
