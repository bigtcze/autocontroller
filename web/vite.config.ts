import { defineConfig } from 'vitest/config';
import react from '@vitejs/plugin-react';

// Build-time only. The release output is static files in web/dist, served same-origin by the FastAPI service.
export default defineConfig({
  base: '/',
  plugins: [react()],
  build: {
    outDir: 'dist',
    emptyOutDir: true,
    sourcemap: false,
    cssCodeSplit: false,
    // Third-party licenses of the bundled npm dependencies (fonts included), shipped in the release next to the
    // app. A visible file name, not Vite's hidden `.vite/license.md`, so the release archive carries it.
    license: { fileName: 'THIRD_PARTY_LICENSES.md' },
  },
  server: {
    proxy: {
      '/api': 'http://127.0.0.1:8790',
    },
  },
  // `vite preview` inherits server.proxy, which forwards /api to the local controller service. The README screenshot
  // check serves web/dist with preview, so it must never reach that service: an empty proxy stops the inheritance,
  // and web/e2e/readme-images.spec.ts routes every /api request itself.
  preview: {
    proxy: {},
  },
  test: {
    environment: 'jsdom',
    include: ['src/**/*.test.{ts,tsx}'],
    setupFiles: ['src/test/setup.ts'],
  },
});
