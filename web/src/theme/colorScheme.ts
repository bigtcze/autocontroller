import type { MantineColorScheme, MantineColorSchemeManager } from '@mantine/core';

// Same storage key as public/color-scheme.js (which sets the attribute before first paint, so no inline script).
export const COLOR_SCHEME_KEY = 'autocontroller-color-scheme';

export const colorSchemeManager: MantineColorSchemeManager = {
  get(defaultValue) {
    try {
      const stored = window.localStorage.getItem(COLOR_SCHEME_KEY);
      return stored === 'light' || stored === 'dark' || stored === 'auto' ? stored : defaultValue;
    } catch {
      return defaultValue;
    }
  },
  set(value: MantineColorScheme) {
    try {
      window.localStorage.setItem(COLOR_SCHEME_KEY, value);
    } catch {
      // Storage may be disabled; the choice then lasts for this page only.
    }
  },
  subscribe() {},
  unsubscribe() {},
  clear() {
    window.localStorage.removeItem(COLOR_SCHEME_KEY);
  },
};
