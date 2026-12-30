import { afterEach, expect, it, vi } from 'vitest';
import { createApi } from '../src/lib/api';

afterEach(() => vi.unstubAllGlobals());

it('迁厂预览保留浏览器生成的 multipart 边界、当前授权和取消信号', async () => {
  const send = vi.fn<(url: string, init: RequestInit) => Promise<Response>>(async () => Response.json({ id: 12 }));
  vi.stubGlobal('fetch', send);
  const api = createApi('fixture', 18);
  const body = new FormData();
  body.append('file', new Blob(['{}']), 'factory.json');
  const { signal } = new AbortController();
  await api('/transfer-pack/previews', { method: 'POST', body, signal });
  const [, init] = send.mock.calls[0];
  expect(init.body).toBe(body);
  expect(init.signal).toBe(signal);
  const headers = new Headers(init.headers);
  expect(headers.has('Content-Type')).toBe(false);
  expect(headers.get('X-Workspace-Id')).toBe('18');
  expect(headers.get('Authorization')).toBe('Bearer fixture');
  await api('/transfer-pack/previews/12/apply', { method: 'POST', body: { version: 2 } });
  const [, apply] = send.mock.calls[1];
  expect(new Headers(apply.headers).get('Content-Type')).toBe('application/json');
  expect(apply.body).toBe('{"version":2}');
});
