import { fileURLToPath } from 'node:url';
import { defineConfig } from 'vite';

// The new operator cabinet (feature 002). The legacy cabinet is built first by
// scripts/build.mjs into the same dist/, so this build must not empty it.
export default defineConfig({
  root: fileURLToPath(new URL('.', import.meta.url)),
  base: '/',
  publicDir: false,
  build: {
    outDir: '../dist',
    emptyOutDir: false,
    assetsDir: 'assets/app',
  },
  test: {
    include: ['src/**/*.test.ts'],
    environment: 'node',
    // contrast.test.ts reads tokens.css as raw text; Vitest empties CSS by default.
    css: { include: [/tokens\.css/] },
    passWithNoTests: true,
  },
});
