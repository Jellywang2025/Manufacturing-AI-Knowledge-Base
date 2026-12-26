import { availableParallelism } from 'node:os';
import tailwind from '@tailwindcss/vite';
import react from '@vitejs/plugin-react';
import { loadEnv } from 'vite';
import { defineConfig } from 'vitest/config';

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, process.cwd(), 'API_PROXY_');
  return {
    plugins: [react(), tailwind()],
    cacheDir: process.env.MAKB_VITE_CACHE_DIR,
    build: { manifest: true },
    server: { proxy: { '/api': env.API_PROXY_TARGET?.trim() || 'http://127.0.0.1:8000' } },
    test: {
      environment: 'jsdom',
      setupFiles: ['./tests/setup.ts'],
      testTimeout: 25_000,
      // 限制 jsdom 文件并行，避免交互测试因资源争用超时。
      maxWorkers: Math.max(1, Math.min(2, Math.floor(availableParallelism() / 2))),
    },
  };
});
