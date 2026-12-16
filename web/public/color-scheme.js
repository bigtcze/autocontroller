// Applies the stored color scheme before first paint. A static file so the CSP can keep script-src 'self' (no inline
// scripts). The storage key matches the MantineProvider colorSchemeManager in src/theme/colorScheme.ts.
(function () {
  var stored = null;
  try {
    stored = window.localStorage.getItem('autocontroller-color-scheme');
  } catch (e) {
    stored = null;
  }
  var dark = stored === 'dark' || (stored !== 'light' && window.matchMedia('(prefers-color-scheme: dark)').matches);
  document.documentElement.setAttribute('data-mantine-color-scheme', dark ? 'dark' : 'light');
})();
