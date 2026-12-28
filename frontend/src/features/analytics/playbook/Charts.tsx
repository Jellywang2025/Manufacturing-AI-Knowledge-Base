import { lazy, useEffect, useState } from 'react';
import type { ChartData } from './api';

const ChartPlot = lazy(() => import('./ChartPlot'));

export default function Chart({ data, trend = false }: { data: ChartData; trend?: boolean }) {
  const empty = data.categories.length === 0;
  const [showEmpty, setShowEmpty] = useState(false);
  useEffect(() => {
    if (!empty) return;
    // 空图没有异步绘图步骤，首帧先交付正文和依据。离开报告时取消未提交的空态。
    const frame = requestAnimationFrame(() => setShowEmpty(true));
    return () => cancelAnimationFrame(frame);
  }, [empty]);
  if (empty && !showEmpty) {
    return trend ? null : <p role="status" className="muted">正在加载图表…</p>;
  }
  return <figure className="analysis-chart">
    <figcaption>{data.title}</figcaption>
    {empty ? <p className="muted">所选范围暂无可绘制的记录。</p>
      : <ChartPlot data={data} trend={trend} />}
  </figure>;
}
