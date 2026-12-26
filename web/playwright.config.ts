import { defineConfig } from '@playwright/test';

// README screenshot check (e2e/readme-images.spec.ts). It serves the production build (web/dist) with `vite preview`
// on a dedicated loopback port and never reuses a running server, so a foreign process cannot answer for the build
// under test. The /api proxy is disabled in vite.config.ts (preview.proxy).
const PORT = 4179;

export default defineConfig({
  testDir: 'e2e',
  testMatch: ['readme-images.spec.ts'],
  // The committed README images. `{arg}` is the name given to toHaveScreenshot.
  snapshotPathTemplate: '../docs/images/{arg}{ext}',
  // Update mode is only the explicit CLI flag (`--update-snapshots=changed`, see mise `readme-images-update`).
  updateSnapshots: 'none',
  outputDir: 'test-results',
  fullyParallel: false,
  workers: 1,
  retries: 0,
  forbidOnly: true,
  reporter: [['list']],
  use: {
    baseURL: `http://127.0.0.1:${PORT}`,
    // Fixed display inputs: English UI and dates, a fixed zone, light theme and no motion.
    locale: 'en-US',
    timezoneId: 'Europe/Prague',
    colorScheme: 'light',
    reducedMotion: 'reduce',
    trace: 'off',
    screenshot: 'off',
    video: 'off',
    // Same glyph rasterisation on every host: no hinting and no LCD (subpixel) text, so the committed PNGs match a
    // runner with different fonts and fontconfig. The app's own Inter and JetBrains Mono are loaded before capture.
    launchOptions: {
      args: ['--font-render-hinting=none', '--disable-lcd-text'],
    },
  },
  webServer: {
    command: `npx vite preview --host 127.0.0.1 --port ${PORT} --strictPort`,
    url: `http://127.0.0.1:${PORT}/`,
    reuseExistingServer: false,
    stdout: 'ignore',
    stderr: 'pipe',
    timeout: 60_000,
  },
});
