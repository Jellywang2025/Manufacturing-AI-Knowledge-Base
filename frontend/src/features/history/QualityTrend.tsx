import { Alert, Spin } from 'antd';
import { LineChart } from 'echarts/charts';
import { GridComponent, TooltipComponent } from 'echarts/components';
import { init, use as registerECharts } from 'echarts/core';
import { SVGRenderer } from 'echarts/renderers';
import { useEffect, useRef } from 'react';
import type { Api } from '../../lib/api';
import { useResource } from '../../lib/use-resource';
import { historyDate } from './catalog';

registerECharts([LineChart, GridComponent, TooltipComponent, SVGRenderer]);
type Run = { id: number; created_at: string; alignment_rate: number };

export function QualityTrend({ api, revision }: { api: Api; revision: number }) {
  const history = useResource<Run[]>(api, '/ingestion/quality/checks?limit=30', revision);
  const chartRef = useRef<HTMLDivElement>(null);
  const points = history.value;
  useEffect(() => {
    if (!chartRef.current || !points?.length) return;
    const chart = init(chartRef.current, undefined, { renderer: 'svg' });
    const records = [...points].reverse();
    chart.setOption({
      animation: false,
      color: ['#1668b0'], grid: { left: 44, right: 18, top: 26, bottom: 32 },
      tooltip: { trigger: 'axis', valueFormatter: (value: unknown) => String(value) + '%' },
      xAxis: { type: 'category', data: records.map((run) => historyDate(run.created_at)),
        axisLabel: { hideOverlap: true, formatter: (at: string) => at.split(' ')[0] } },
      yAxis: { type: 'value', name: '%', min: 0, max: 100 },
      series: [{ name: '对齐率', type: 'line', data: records.map((run) => run.alignment_rate) }],
    });
    const observer = typeof ResizeObserver !== 'undefined' ? new ResizeObserver(() => chart.resize()) : null;
    observer?.observe(chartRef.current);
    return () => { observer?.disconnect(); chart.dispose(); };
  }, [points]);
  return <section className="history-trend">
    <h2>最近 30 次体检对齐率</h2>
    {history.pending && <Spin aria-label="正在读取体检趋势" />}
    {history.error && <Alert type="error" showIcon message={history.error} />}
    {points?.length ? <div ref={chartRef} className="history-trend-plot" role="img"
      aria-label={points.slice().reverse().map((run) => historyDate(run.created_at) + ' ' + run.alignment_rate + '%').join('，')} />
      : points && <p>暂无体检记录</p>}
  </section>;
}
