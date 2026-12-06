import { BarChart, LineChart } from 'echarts/charts';
import { GridComponent, LegendComponent, TooltipComponent } from 'echarts/components';
import { init, use as registerCharts, type ComposeOption } from 'echarts/core';
import type { BarSeriesOption, LineSeriesOption } from 'echarts/charts';
import type { GridComponentOption, LegendComponentOption, TooltipComponentOption } from 'echarts/components';
import { SVGRenderer } from 'echarts/renderers';
import { useLayoutEffect, useRef } from 'react';
import type { ChartData } from './api';

registerCharts([BarChart, LineChart, GridComponent, LegendComponent, TooltipComponent, SVGRenderer]);
type Option = ComposeOption<BarSeriesOption | LineSeriesOption | GridComponentOption | LegendComponentOption | TooltipComponentOption>;

export default function Chart({ data, trend = false }: { data: ChartData; trend?: boolean }) {
  const ref = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    const element = ref.current;
    if (!element || !data.categories.length) return;
    const chart = init(element, undefined, {
      renderer: 'svg', width: element.clientWidth || 360, height: element.clientHeight || 230,
    });
    const option: Option = {
      animation: false,
      color: ['#3658b5', '#087f77', '#a64e15', '#7a5096'],
      textStyle: { fontFamily: 'inherit', fontWeight: 400 },
      tooltip: {
        trigger: 'axis', renderMode: 'richText',
        formatter: (value) => {
          const points = Array.isArray(value) ? value : [value];
          const index = points[0]?.dataIndex;
          if (index === undefined) return '';
          return [data.categories[index], ...data.series.map((series) =>
            `${series.name} · ${series.data[index] ?? '暂无'} ${data.unit}`,
          )].join('\n');
        },
      },
      legend: trend && data.series.length > 1 ? { top: 0 } : undefined,
      grid: { left: 12, right: 16, top: trend ? 44 : 28, bottom: 8, outerBoundsMode: 'same' },
      xAxis: {
        type: 'category', data: data.categories,
        axisLabel: { hideOverlap: true, overflow: 'truncate', width: 74 },
      },
      yAxis: { type: 'value', name: data.unit, splitLine: { lineStyle: { color: '#e5eaf2' } } },
      series: data.series.map((series) => ({
        type: trend ? 'line' : 'bar', name: series.name,
        data: series.data.map((value) => value === null ? null : Number(value)),
        ...(trend ? { symbolSize: 7 } : { barMaxWidth: 28 }),
      })),
    };
    chart.setOption(option);
    const observer = typeof ResizeObserver === 'undefined' ? undefined : new ResizeObserver(() => {
      chart.resize({ width: element.clientWidth, height: element.clientHeight });
    });
    observer?.observe(element);
    return () => {
      observer?.disconnect();
      chart.dispose();
    };
  }, [data, trend]);
  return <figure className="analysis-chart">
    <figcaption>{data.title}</figcaption>
    {data.categories.length ? <div className="analysis-chart-canvas" ref={ref} />
      : <p className="muted">所选范围暂无可绘制的记录。</p>}
  </figure>;
}
