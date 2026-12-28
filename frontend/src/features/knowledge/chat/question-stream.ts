import { ApiError, scopedSignal } from '../../../lib/api';
import type { Answer } from './api';

type QuestionInput = { question: string; parent_question_id?: number };
export type QuestionStream = (path: string, input: QuestionInput, onDelta: (text: string) => void, signal: AbortSignal) => Promise<Answer>;

function readEvent(frame: string) {
  const lines = frame.split(/\r?\n/);
  const type = lines.find((line) => line.startsWith('event:'))?.slice(6).trim();
  const data = lines.filter((line) => line.startsWith('data:')).map((line) => line.slice(5).replace(/^ /, '')).join('\n');
  return { type, data };
}

export function createQuestionStream(token: string, workspaceId: number | undefined, expired: () => void, scope?: AbortSignal): QuestionStream {
  return async (path, input, onDelta, requestSignal) => {
    const signal = scopedSignal(scope, requestSignal);
    signal.throwIfAborted();
    const headers = new Headers({ Authorization: `Bearer ${token}`, Accept: 'text/event-stream', 'Content-Type': 'application/json' });
    if (workspaceId !== undefined) headers.set('X-Workspace-Id', String(workspaceId));
    const response = await fetch(`/api/v1${path}/stream`, {
      method: 'POST', headers, body: JSON.stringify(input), signal, cache: 'no-store', redirect: 'error',
    });
    signal.throwIfAborted();
    if (!response.ok) {
      if (response.status === 401) expired();
      const data: { detail?: unknown } = await response.json().catch(() => ({}));
      throw new ApiError(response.status, typeof data.detail === 'string' ? data.detail : '问答未完成，请重新提问');
    }
    if (!response.body || !response.headers.get('Content-Type')?.toLowerCase().startsWith('text/event-stream')) {
      throw new ApiError(502, '无法读取问答回复，请重新提问');
    }

    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let pending = '';
    try {
      while (true) {
        const part = await reader.read();
        signal.throwIfAborted();
        if (part.done) break;
        const frames = (pending + decoder.decode(part.value, { stream: true })).split(/\r?\n\r?\n/);
        pending = frames.pop() ?? '';
        for (const frame of frames) {
          const event = readEvent(frame);
          if (!event.data) continue;
          if (event.type === 'delta') {
            const value: { text?: unknown } = JSON.parse(event.data);
            if (typeof value.text === 'string') onDelta(value.text);
          } else if (event.type === 'done') {
            const value: Answer = JSON.parse(event.data);
            if (Number.isSafeInteger(value?.id) && typeof value.answer === 'string' && typeof value.question === 'string' &&
              Array.isArray(value.citations)) return value;
            throw new ApiError(502, '问答回复不完整，请重新提问');
          } else if (event.type === 'error') {
            const value: { message?: unknown } = JSON.parse(event.data);
            throw new ApiError(503, typeof value.message === 'string' ? value.message : '问答未完成，请重新提问');
          }
        }
      }
      throw new ApiError(502, '回答在完成前已中断，请重新提问');
    } finally {
      void reader.cancel().catch(() => undefined);
      reader.releaseLock();
    }
  };
}
