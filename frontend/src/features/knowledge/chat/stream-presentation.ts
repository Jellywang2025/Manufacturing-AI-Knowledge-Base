import { flushSync } from 'react-dom';

const graphemes = new Intl.Segmenter(undefined, { granularity: 'grapheme' });
const maxRevealFrames = 4;

export function streamPresentation(signal: AbortSignal, show: (text: string) => void) {
  let text = '';
  let prefix = '';
  let tail = '';
  let frame: number | undefined;
  let accepting = true;
  let started = false;
  let complete: (() => void) | undefined;

  function extendPrefix(delta: string) {
    const pending = tail + delta;
    const lastCode = pending.charCodeAt(pending.length - 1);
    const completeScalars = lastCode >= 0xd800 && lastCode <= 0xdbff ? pending.slice(0, -1) : pending;
    let boundary = 0;
    for (const { index } of graphemes.segment(completeScalars)) boundary = index;
    // 最后一簇仍可能与下一分片的组合符或连接符组成同一个字形。
    tail = pending.slice(boundary);
    if (boundary === 0) return false;
    prefix += pending.slice(0, boundary);
    return true;
  }

  function stopFrame() {
    if (frame !== undefined) window.cancelAnimationFrame(frame);
    frame = undefined;
  }

  function dispose() {
    accepting = false;
    stopFrame();
    text = '';
    prefix = '';
    tail = '';
    complete = undefined;
    document.removeEventListener('visibilitychange', onVisibility);
    signal.removeEventListener('abort', dispose);
  }

  function finish() {
    const publish = complete;
    dispose();
    if (!signal.aborted) publish?.();
  }

  function onVisibility() {
    if (document.visibilityState === 'hidden') finish();
  }

  signal.addEventListener('abort', dispose, { once: true });

  return {
    append(delta: string) {
      if (signal.aborted || !accepting || !delta) return;
      if (started) {
        if (extendPrefix(delta)) show(prefix);
        return;
      }
      text += delta;
      if (frame === undefined) {
        // 在首个可绘制帧提交真实增量。此后正常分片直接更新。
        frame = window.requestAnimationFrame(() => {
          frame = undefined;
          if (signal.aborted) return;
          started = true;
          if (extendPrefix(text)) flushSync(() => show(prefix));
          text = '';
        });
      }
    },
    settle(publish: () => void) {
      accepting = false;
      complete = publish;
      stopFrame();
      if (signal.aborted || started || !text || document.visibilityState === 'hidden') {
        finish();
        return;
      }

      // 终帧赶在首个增量可见之前到达，仅分帧展示已接收的正文。
      const ends = Array.from(graphemes.segment(text), ({ index, segment }) => index + segment.length);
      const step = Math.ceil(ends.length / maxRevealFrames);
      let shown = 0;
      function reveal() {
        frame = undefined;
        if (signal.aborted || shown === ends.length || document.visibilityState === 'hidden') {
          finish();
          return;
        }
        shown = Math.min(shown + step, ends.length);
        flushSync(() => show(text.slice(0, ends[shown - 1])));
        if (!signal.aborted) frame = window.requestAnimationFrame(reveal);
      }
      document.addEventListener('visibilitychange', onVisibility);
      frame = window.requestAnimationFrame(reveal);
    },
    dispose,
  };
}
