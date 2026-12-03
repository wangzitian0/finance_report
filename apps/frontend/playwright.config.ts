import { defineConfig, devices } from '@playwright/test';

/**
 * Name of the mobile-viewport Playwright project (#1827 G-mobile-lane).
 *
 * The EPIC-022 flagship IA is the mobile bottom-tab shell, so the shell
 * journeys must run under a true mobile device profile (touch enabled,
 * mobile UA, narrow viewport) inside the blocking Playwright job — not
 * only under Desktop Chrome with a hand-resized viewport.
 */
export const MOBILE_PROJECT_NAME = 'mobile-chrome';

/**
 * The EPIC-022 shell journeys that MUST run under the mobile project.
 */
export const MOBILE_LANE_SPECS = [
  'ui-visual-smoke.spec.ts',
  'statement-review-multicaliber.spec.ts',
  'reconciliation-and-splits.spec.ts',
  'portfolio-dual-table-reconciliation.spec.ts',
  'reports-drilldown-and-advisor.spec.ts',
] as const;

export function buildPlaywrightConfig(env: Partial<NodeJS.ProcessEnv> = process.env) {
  const port = env.PORT || '3000';
  const baseUrl = env.NEXT_PUBLIC_APP_URL || `http://127.0.0.1:${port}`;
  const reuseServer = env.PW_REUSE_SERVER === '1';

  return defineConfig({
    testDir: './playwright',
    fullyParallel: true,
    forbidOnly: !!env.CI,
    retries: env.CI ? 2 : 0,
    workers: env.CI ? 2 : undefined,
    reporter: 'html',
    webServer: {
      command: env.CI
        ? `npm run start -- --port ${port}`
        : `npm run build && npm run start -- --port ${port}`,
      url: baseUrl,
      reuseExistingServer: reuseServer,
      timeout: 120_000,
      env: {
        // Hermetic telemetry config consumed at request time by the force-dynamic root layout (#1169).
        NEXT_PUBLIC_OTEL_EXPORTER_OTLP_ENDPOINT: `${baseUrl}/v1/traces`,
        NEXT_PUBLIC_DEPLOYMENT_ENVIRONMENT: 'e2e-telemetry',
        NEXT_PUBLIC_GIT_SHA: 'e2e-test-sha',
        OPENPANEL_CLIENT_ID: 'e2e-telemetry-client',
        OPENPANEL_API_URL: `${baseUrl}/openpanel-api`,
        OPENPANEL_SCRIPT_URL: `${baseUrl}/openpanel-op1.js`,
        OPENPANEL_ENVIRONMENT: 'e2e-telemetry',
        NEXT_PUBLIC_APP_URL: baseUrl,
      },
    },
    use: {
      baseURL: baseUrl,
      trace: 'on-first-retry',
    },
    projects: [
      {
        name: 'chromium',
        use: { ...devices['Desktop Chrome'] },
        testIgnore: 'telemetry-emission.spec.ts',
      },
      {
        // #1827 G-mobile-lane: true mobile device profile (touch, mobile UA,
        // 412px-wide viewport) for the EPIC-022 shell journeys. Runs on the
        // same chromium binary CI already installs.
        name: MOBILE_PROJECT_NAME,
        use: { ...devices['Pixel 7'] },
        testMatch: [...MOBILE_LANE_SPECS],
      },
      {
        name: 'telemetry',
        use: { ...devices['Desktop Chrome'] },
        testMatch: 'telemetry-emission.spec.ts',
      },
    ],
  });
}

export default buildPlaywrightConfig();
