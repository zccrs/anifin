import { defineConfig, devices } from '@playwright/test'

const port = process.env.ANIFIN_E2E_PORT || '4173'
const baseURL = 'http://127.0.0.1:' + port

export default defineConfig({
  testDir: './e2e',
  timeout: 30000,
  use: {
    baseURL,
    trace: 'retain-on-failure',
    launchOptions: process.env.PW_EXECUTABLE
      ? { executablePath: process.env.PW_EXECUTABLE, args: ['--no-sandbox'] }
      : undefined,
  },
  projects: [
    { name: 'desktop', use: { ...devices['Desktop Chrome'] } },
    { name: 'mobile', use: { ...devices['iPhone 13'], defaultBrowserType: 'chromium' } },
  ],
  webServer: { command: process.execPath + ' node_modules/vite/bin/vite.js --host 127.0.0.1 --port ' + port, url: baseURL, reuseExistingServer: false },
})
