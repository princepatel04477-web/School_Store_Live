import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';
import { execSync } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';

// Stop a build whose API address is a file path. Git Bash on Windows silently rewrites
// VITE_API_URL=/api into "C:/Program Files/Git/api" for native programs, which produced a
// site that could not reach the server.
const apiUrl = process.env.VITE_API_URL;
if (apiUrl && !/^(\/|https?:\/\/)/.test(apiUrl)) {
  throw new Error(`VITE_API_URL must be "/api" or an http(s) URL, got "${apiUrl}"`);
}

// Which code a page was built from, shown in camera test mode so readings are never
// compared across versions by mistake. Render gives the commit; elsewhere git does.
function buildLabel(): string {
  let commit = process.env.RENDER_GIT_COMMIT || '';
  if (!commit) {
    try {
      commit = execSync('git rev-parse HEAD', { stdio: ['ignore', 'pipe', 'ignore'] }).toString().trim();
    } catch {
      commit = 'unknown';
    }
  }
  return commit.slice(0, 7);
}

export default defineConfig(({ mode }) => ({
  plugins: [
    react(),
    {
      name: 'exclude-mediapipe-from-app-bundle',
      closeBundle() {
        if (mode === 'app') {
          const mediapipeOut = path.resolve(__dirname, 'dist-app/mediapipe');
          if (fs.existsSync(mediapipeOut)) {
            fs.rmSync(mediapipeOut, { recursive: true, force: true });
          }
        }
      },
    },
  ],
  define: { __BUILD__: JSON.stringify(buildLabel()) },
  server: {
    host: '0.0.0.0',
    port: 5173,
    fs: {
      allow: ['..'],
    },
    // The preview host is allowed explicitly so the sandboxed dev server can
    // be embedded; the browser only ever talks to this origin and the proxy
    // below forwards /api (and /media) to Django.
    allowedHosts: true,
    proxy: {
      '/api': {
        target: process.env.VITE_API_PROXY_TARGET || 'https://school-store.aqualite.workers.dev',
        changeOrigin: true,
      },
      // With the slash, so /mediapipe (the on-phone pose model) is not sent to Django.
      '/media/': {
        target: process.env.VITE_API_PROXY_TARGET || 'https://school-store.aqualite.workers.dev',
        changeOrigin: true,
      },
    },
  },
  preview: {
    host: '0.0.0.0',
    port: 4173,
    proxy: {
      '/api': {
        target: process.env.VITE_API_PROXY_TARGET || 'https://school-store.aqualite.workers.dev',
        changeOrigin: true,
      },
      '/media/': {
        target: process.env.VITE_API_PROXY_TARGET || 'https://school-store.aqualite.workers.dev',
        changeOrigin: true,
      },
    },
  },
  build: {
    target: 'es2020',
    sourcemap: false,
    rollupOptions: {
      output: {
        manualChunks(id) {
          if (!id.includes('node_modules')) return undefined;
          if (id.includes('react-router-dom') || id.includes('react-dom') || /node_modules\/react\//.test(id)) {
            return 'vendor-react';
          }
          if (id.includes('@tanstack/react-query')) return 'vendor-query';
          if (id.includes('motion')) return 'vendor-motion';
          if (id.includes('recharts') || id.includes('d3-')) return 'vendor-charts';
          return undefined;
        },
      },
    },
  },
}));
