import 'echarts/lib/chart/custom';
import 'echarts/lib/component/grid';
import 'echarts/lib/component/tooltip';
import { init, use as registerCharts, type ComposeOption } from 'echarts/core';
import type { CustomSeriesOption } from 'echarts/charts';
import type { GridComponentOption, TooltipComponentOption } from 'echarts/components';
import { SVGRenderer } from 'echarts/renderers';
import { useLayoutEffect, useRef } from 'react';
import type { ChartItem } from './exploration-api';

registerCharts([SVGRenderer]);

type Option = ComposeOption<CustomSeriesOption | GridComponentOption | TooltipComponentOption>;
const components = [
  { code: 'revenue', label: '收入', sign: 1 },
  { code: 'cost', label: '成本', sign: -1 },
  { code: 'expedite', label: '加急费', sign: -1 },
  { code: 'discount', label: '折让', sign: -1 },
];

export default function ExplorationWaterfall({ items, margin }: { items: ChartItem[]; margin: string }) {
  const ref = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    const element = ref.current;
    if (!element) return;
    let balance = 0;
    const values = components.flatMap(({ code, label, sign }) => {
      const raw = items.find((item) => item.code === code)?.value;
      if (raw == null || !Number.isFinite(Number(raw))) return [];
      const start = balance;
      balance += Number(raw) * sign;
      return [{ label, start, end: balance, raw, sign }];
    });
    values.push({ label: '毛利', start: 0, end: Number(margin), raw: margin, sign: 0 });
    const chart = init(element, undefined, { renderer: 'svg', height: 230, width: element.clientWidth || 320 });
    const option: Option = {
      animation: false,
      grid: { left: '4%', right: '5%', top: 28, bottom: 12, outerBoundsMode: 'same' },
      xAxis: { type: 'category', data: values.map(({ label }) => label) },
      yAxis: { type: 'value', name: '元' },
      tooltip: {
        trigger: 'axis', renderMode: 'richText',
        formatter: (input) => {
          const point = Array.isArray(input) ? input[0] : input;
          const item = values[point?.dataIndex ?? -1];
          return item ? `${item.label} ${item.raw} 元` : '';
        },
      },
      series: [{
        type: 'custom', clip: true,
        encode: { x: 0, y: [1, 2] },
        data: values.map((item, index) => [index, item.start, item.end]),
        renderItem: (params, api) => {
          const from = api.coord([api.value(0), api.value(1)]);
          const to = api.coord([api.value(0), api.value(2)]);
          return { type: 'rect', shape: {
            x: from[0] - 12, y: Math.min(from[1], to[1]), width: 24, height: Math.abs(from[1] - to[1]),
          }, style: {
            fill: ['#a64e15', '#3658b5', '#087f77'][values[params.dataIndex].sign + 1],
          } };
        },
      }],
    };
    chart.setOption(option);
    const observer = typeof ResizeObserver === 'undefined' ? undefined : new ResizeObserver(() => chart.resize());
    observer?.observe(element);
    return () => { observer?.disconnect(); chart.dispose(); };
  }, [items, margin]);
  return <div className="analysis-chart-canvas" ref={ref} role="img" aria-label="毛利构成瀑布图" />;
}
