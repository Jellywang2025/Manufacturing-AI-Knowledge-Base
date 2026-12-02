import tailwind from '@tailwindcss/vite';
import react from '@vitejs/plugin-react';
import { loadEnv } from 'vite';
import { defineConfig } from 'vitest/config';

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, process.cwd(), 'API_PROXY_');
  return {
    plugins: [react(), tailwind()],
    server: { proxy: { '/api': env.API_PROXY_TARGET?.trim() || 'http://127.0.0.1:8000' } },
    test: { environment: 'jsdom', setupFiles: ['./tests/setup.ts'] },
  };
});
