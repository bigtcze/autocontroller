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
  test: {
    environment: 'jsdom',
    include: ['src/**/*.test.{ts,tsx}'],
    setupFiles: ['src/test/setup.ts'],
  },
});
