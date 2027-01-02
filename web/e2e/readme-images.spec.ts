import { expect, test, type Page, type Route } from '@playwright/test';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import type { components } from '../src/api/schema';

type Schemas = components['schemas'];

// Synthetic data only: example-owner/... repositories, no credentials, no real paths.
const DESKTOP_IMAGE = 'autocontroller-overview.png';
const PHONE_IMAGE = 'autocontroller-overview-phone.png';
const REGENERATE = 'mise run readme-images-update';
const readmePath = fileURLToPath(new URL('../../README.md', import.meta.url));

// Fixed clock and display state: the visible time is pinned, so no live "Updated" time drifts between runs.
const FIXED_NOW = new Date('2026-05-14T08:00:00Z');

function imageMessage(image: string): string {
  return `docs/images/${image} is missing or differs from the Overview this run rendered. If the UI change is intended, regenerate and review the README images in this PR with: ${REGENERATE}`;
}

// Fixtures: the response bodies the Overview reads, typed against the generated API so schema drift breaks tsc.
const session: Schemas['SessionOut'] = { authenticated: true, csrf_token: 'example-csrf-token' };
const setup: Schemas['SetupStatusOut'] = { required: false };
const runtime: Schemas['RuntimeOut'] = { live: true, version: '2.5.1' };
const engram: Schemas['EngramOut'] = {
  state: 'healthy',
  problems: [],
  notes: [],
  evidence: 'example evidence',
  cause: null,
  next_step: null,
  phase: null,
};

const unit = (state: string): Schemas['UnitSummaryOut'] => ({ state, sub: state === 'active' ? 'running' : 'dead', restarts: 0 });

type Activity = NonNullable<Schemas['ProjectOut']['activity']>;
type Blocker = NonNullable<Activity['blockers']>[number];

const minutesAgo = (minutes: number) => new Date(FIXED_NOW.getTime() - minutes * 60_000).toISOString();
const activity = (code: string, extra: Partial<Activity> = {}): Activity => ({ code, evidence: 'worker', ...extra });
const issue = (repo: string, number: number) => ({ kind: 'issue', number, url: `https://github.com/example-owner/${repo}/issues/${number}` });

const renovate = {
  kind: 'renovate', number: 58, title: 'Update dependency vite to v8.4.6',
  url: 'https://github.com/example-owner/web-client/pull/58',
};
const question: Blocker = {
  code: 'awaiting_input', ...issue('billing-api', 291), reason: 'Which payment region should the export use?',
  since: minutesAgo(600),
};

// Representative project states the backend really emits (lifecycle_projects.project_state). `name` is the short
// config name; `repo` is the owner/repo. Every project has a repo: the controller reads entry["repo"] for each one,
// including disabled projects (storage_import.py requires a string repo).
const projects: Schemas['ProjectOut'][] = [
  {
    name: 'billing-api', repo: 'example-owner/billing-api', state: 'RUNNING', enabled: true,
    activity: activity('task_implementation', { work: issue('billing-api', 286), since: minutesAgo(38), blockers: [question] }),
  },
  {
    name: 'web-client', repo: 'example-owner/web-client', state: 'VERIFYING', enabled: true,
    activity: activity('renovate_pr_checks', { work: renovate, since: minutesAgo(6) }),
  },
  {
    name: 'mobile-app', repo: 'example-owner/mobile-app', state: 'RECOVERING', enabled: true,
    activity: activity('task_repair', { work: issue('mobile-app', 41), since: minutesAgo(12) }),
  },
  {
    name: 'release-tool', repo: 'example-owner/release-tool', state: 'WAITING', enabled: true,
    activity: activity('release_approval', {
      reason: 'Release v1.3.0 waits for the owner', since: minutesAgo(90),
      work: { kind: 'issue', number: 40, title: null, url: 'https://github.com/example-owner/release-tool/issues/40' },
      blockers: [{
        code: 'release_approval', kind: 'issue', number: 40, title: null,
        url: 'https://github.com/example-owner/release-tool/issues/40', reason: 'Release v1.3.0 waits for the owner',
        since: minutesAgo(90),
      }],
    }),
    release: { type: 'FEATURE', phase: 'approval', tag: 'v1.3.0', number: 40 },
  },
  { name: 'docs-site', repo: 'example-owner/docs-site', state: 'IDLE', enabled: true, activity: activity('idle') },
  { name: 'legacy-importer', repo: 'example-owner/legacy-importer', state: 'DISABLED', enabled: false },
];
// The Overview images are compared pixel for pixel, so any row change is made together with regenerated images.

const status: Schemas['StatusOut'] = {
  version: '2.0.0',
  controller: { running: true, health: 'healthy', unit: unit('active') },
  runtime: { live: true, health: 'healthy', last_restart: null, unit: unit('active') },
  web: { unit: unit('active') },
  drain: { requested: false },
  pending: {},
  apply: { record: null, unit: unit('inactive') },
  database: { state: 'normal' },
  projects: Object.fromEntries(projects.map((project) => [project.name, project.state])),
};

/**
 * Every /api request is answered here, and nothing else. An unmocked path is a test failure, never a request to a
 * real backend: the preview server has no /api proxy, and this route is the only place an API answer comes from.
 */
async function routeApi(page: Page) {
  const answers: Record<string, unknown> = {
    '/api/v1/setup': setup,
    '/api/v1/session': session,
    '/api/v1/status': status,
    '/api/v1/projects': { projects } satisfies Schemas['ProjectsOut'],
    '/api/v1/engram': engram,
    '/api/v1/runtime': runtime,
  };
  const unmocked: string[] = [];
  await page.route('**/api/**', async (route: Route) => {
    const path = new URL(route.request().url()).pathname;
    const body = answers[path];
    if (body === undefined) {
      unmocked.push(path);
      await route.fulfill({ status: 599, contentType: 'application/json', body: JSON.stringify({ error: 'unmocked' }) });
      return;
    }
    await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(body) });
  });
  return unmocked;
}

/**
 * The Overview opens an EventSource on /api/v1/events. A closed stream turns the Live badge off, so this stub stays
 * open and delivers exactly one status snapshot, which is the same snapshot the HTTP route answers with.
 */
async function stubEventSource(page: Page) {
  await page.addInitScript((snapshot) => {
    class StubEventSource extends EventTarget {
      readonly url: string;
      readonly readyState = 1;
      onerror: ((event: Event) => void) | null = null;
      constructor(url: string | URL) {
        super();
        this.url = String(url);
        setTimeout(() => {
          this.dispatchEvent(new MessageEvent('status', { data: JSON.stringify(snapshot) }));
        }, 0);
      }
      close() {}
    }
    Object.defineProperty(window, 'EventSource', { configurable: true, writable: true, value: StubEventSource });
  }, status);
}

/** Pins what the screenshot could otherwise pick up: animations, caret, focus and the pointer. */
async function settle(page: Page) {
  await page.evaluate(() => {
    if (document.activeElement instanceof HTMLElement) document.activeElement.blur();
    window.scrollTo(0, 0);
  });
  await page.mouse.move(0, 0);
  // Wait for the three fonts the app self-hosts, so a capture never shows a fallback face.
  await page.evaluate(async () => {
    await document.fonts.ready;
  });
  const fontsLoaded = await page.evaluate(() => [...document.fonts].filter((face) => face.status === 'loaded').map((face) => `${face.family} ${face.weight}`));
  expect(fontsLoaded, 'Inter and JetBrains Mono must be loaded before capture').toEqual(expect.arrayContaining([
    'Inter 400', 'Inter 600', 'JetBrains Mono 400',
  ]));
}

test('README Overview images', async ({ page }, testInfo) => {
  // CI never writes images: refuse update mode (including the CLI flag) before anything is captured.
  if (process.env.CI) {
    expect(testInfo.config.updateSnapshots, `README images are never regenerated in CI. ${REGENERATE} is local only.`).toBe('none');
  }
  // Fail closed when the README stops embedding the images this check compares. Only text before the first section
  // heading counts, so an image moved below Features is reported as missing.
  const readme = readFileSync(readmePath, 'utf8');
  const intro = readme.slice(0, readme.indexOf('\n## ') === -1 ? readme.length : readme.indexOf('\n## '));
  expect.soft(intro, `README.md must embed docs/images/${DESKTOP_IMAGE} before the first section heading`)
    .toContain(`](docs/images/${DESKTOP_IMAGE})`);
  expect.soft(intro, `README.md must embed docs/images/${PHONE_IMAGE} before the first section heading`)
    .toContain(`src="docs/images/${PHONE_IMAGE}"`);

  const unmocked = await routeApi(page);
  await stubEventSource(page);
  await page.clock.setFixedTime(FIXED_NOW);
  // Tall enough that the whole Overview fits the viewport, so the fixed sidebar background reaches the bottom.
  await page.setViewportSize({ width: 1280, height: 1100 });
  await page.goto('/');
  await expect(page.getByRole('heading', { level: 2, name: 'Overview' })).toBeVisible();
  // billing-api has two rows (its question and its current work), so the check is the section, not a single name.
  await expect(page.getByRole('region', { name: 'Needs attention' })).toBeVisible();
  await expect(page.getByRole('link', { name: 'release-tool' })).toBeVisible();
  await expect(page.getByText('Live', { exact: true })).toBeVisible();
  await page.waitForLoadState('networkidle');
  await settle(page);
  await expect.soft(page, imageMessage(DESKTOP_IMAGE)).toHaveScreenshot(DESKTOP_IMAGE, {
    animations: 'disabled', caret: 'hide', fullPage: true, maxDiffPixels: 0, threshold: 0,
  });

  // Phone: the first screen only, at 390x844, same data.
  await page.setViewportSize({ width: 390, height: 844 });
  await expect.poll(() => page.evaluate(() => window.innerWidth)).toBe(390);
  await expect(page.getByRole('region', { name: 'Needs attention' })).toBeVisible();
  await settle(page);
  await expect.soft(page, imageMessage(PHONE_IMAGE)).toHaveScreenshot(PHONE_IMAGE, {
    animations: 'disabled', caret: 'hide', maxDiffPixels: 0, threshold: 0,
  });

  expect(unmocked, 'every /api request must be mocked by this spec').toEqual([]);
});
