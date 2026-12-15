import { defineConfig } from 'vite';
import { svelte } from '@sveltejs/vite-plugin-svelte';

// The app is served by the web listener under /app/ (routes.py). Nothing is inlined: the listener's
// Content-Security-Policy allows no data: fonts or scripts, so every asset stays its own hashed file.
export default defineConfig({
  base: '/app/',
  plugins: [svelte()],
  build: {
    outDir: '../src/personal_agent/web/dist',
    emptyOutDir: true,
    assetsInlineLimit: 0,
    cssCodeSplit: false,
    sourcemap: false,
    target: 'es2022',
  },
});
