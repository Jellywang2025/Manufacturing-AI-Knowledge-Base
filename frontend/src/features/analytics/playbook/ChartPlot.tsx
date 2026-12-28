// 使用 ECharts 公开的按需注册入口，冷加载时不解析其余图表与组件。
import 'echarts/lib/chart/bar';
import 'echarts/lib/chart/line';
import 'echarts/lib/component/grid';
import 'echarts/lib/component/legend';
import 'echarts/lib/component/tooltip';
import { init, use as registerCharts, type ComposeOption } from 'echarts/core';
import type { BarSeriesOption, LineSeriesOption } from 'echarts/charts';
import type { GridComponentOption, LegendComponentOption, TooltipComponentOption } from 'echarts/components';
import { SVGRenderer } from 'echarts/renderers';
import { useLayoutEffect, useRef } from 'react';
import type { ChartData } from './api';

registerCharts([SVGRenderer]);
type Option = ComposeOption<BarSeriesOption | LineSeriesOption | GridComponentOption | LegendComponentOption | TooltipComponentOption>;

export default function ChartPlot({ data, trend = false }: { data: ChartData; trend?: boolean }) {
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
  return <div className="analysis-chart-canvas" ref={ref} />;
}
