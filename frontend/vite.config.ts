import { readFileSync, writeFileSync } from 'node:fs';
import { availableParallelism } from 'node:os';
import { join } from 'node:path';
import { brotliCompressSync, constants, gzipSync } from 'node:zlib';
import tailwind from '@tailwindcss/vite';
import react from '@vitejs/plugin-react';
import { loadEnv, type Plugin } from 'vite';
import { defineConfig } from 'vitest/config';

// 只处理本次构建实际写出的静态资源。保留原文件，兼容不支持压缩的请求。
const compressedAssets: Plugin = {
  name: 'compressed-assets',
  apply: 'build',
  writeBundle({ dir }, bundle) {
    if (!dir) return;
    for (const name of Object.keys(bundle)) {
      if (!/^assets\/.*\.(js|css)$/.test(name)) continue;
      const path = join(dir, name);
      const data = readFileSync(path);
      if (data.length < 1024) continue;
      writeFileSync(path + '.gz', gzipSync(data));
      writeFileSync(path + '.br', brotliCompressSync(data, {
        params: { [constants.BROTLI_PARAM_QUALITY]: 5 },
      }));
    }
  },
};

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, process.cwd(), 'API_PROXY_');
  return {
    plugins: [react(), tailwind(), compressedAssets],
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
