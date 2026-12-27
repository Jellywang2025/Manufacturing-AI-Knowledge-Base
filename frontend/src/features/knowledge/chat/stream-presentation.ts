import { flushSync } from 'react-dom';

const graphemes = new Intl.Segmenter(undefined, { granularity: 'grapheme' });
const maxRevealFrames = 4;

export function streamPresentation(signal: AbortSignal, show: (text: string) => void) {
  let text = '';
  let frame: number | undefined;
  let accepting = true;
  let started = false;
  let complete: (() => void) | undefined;

  function stopFrame() {
    if (frame !== undefined) window.cancelAnimationFrame(frame);
    frame = undefined;
  }

  function dispose() {
    accepting = false;
    stopFrame();
    text = '';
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
      text += delta;
      if (started) {
        show(text);
      } else if (frame === undefined) {
        // 在首个可绘制帧提交真实增量。此后正常分片直接更新。
        frame = window.requestAnimationFrame(() => {
          frame = undefined;
          if (signal.aborted) return;
          started = true;
          flushSync(() => show(text));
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
