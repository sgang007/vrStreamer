import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

// MERIDIAN_PREVIEW_BASE lets the dev server live behind the Meridian preview proxy
// (/api/vibe/builds/<id>/preview/). Standalone local dev: base is '/'.
const base = process.env.MERIDIAN_PREVIEW_BASE || '/';
const backend = process.env.MERIDIAN_BACKEND_URL || 'http://127.0.0.1:8000';
const apiPrefix = `${base.endsWith('/') ? base : `${base}/`}api`;

export default defineConfig({
  base,
  plugins: [react()],
  server: {
    host: '127.0.0.1',
    port: Number(process.env.PORT) || 5173,
    strictPort: true,
    proxy: {
      // The app always fetches RELATIVE 'api/...' URLs, which resolve under `base` —
      // strip the base back off and hand the call to the backend service.
      [apiPrefix]: {
        target: backend,
        changeOrigin: true,
        ws: true, // community chat upgrades <base>api/ws/chat/<id> to a WebSocket
        rewrite: (p) => p.slice(apiPrefix.length - 4),
      },
    },
  },
});
