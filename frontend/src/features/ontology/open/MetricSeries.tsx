import { Alert, Descriptions, Empty, Skeleton, Space } from 'antd';
import { lazy, Suspense, useMemo } from 'react';
import type { MetricSeries as Series } from './metricTypes';

const Chart = lazy(() => import('../../analytics/playbook/ChartPlot'));

export function MetricSeries({ series }: { series: Series[] }) {
  const chart = useMemo(() => {
    const days = [...new Set(series.flatMap((item) => item.points.map((point) => point.date)))].sort();
    return { title: '指标趋势', unit: series[0]?.unit ?? '', categories: days, series: series.map((item) => {
      const values = new Map(item.points.map((point) => [point.date, point.value]));
      return { name: `${item.name} · ${item.definition}`, data: days.map((day) => values.get(day) ?? null) };
    }) };
  }, [series]);
  return <section aria-label="指标趋势结果">
    {chart.categories.length ? <div className="ontology-metric-chart">
      <Suspense fallback={<Skeleton active />}><Chart data={chart} trend /></Suspense>
    </div> : <Empty description="指定期间暂无可绘制的指标事实" />}
    <Space direction="vertical" size="middle" style={{ width: '100%' }}>
      {series.map((item) => <div key={item.card_id}>
        <Descriptions title={`${item.name}（${item.unit}）`} size="small" column={2} items={[
          { key: 'definition', label: '口径', children: item.definition },
          { key: 'period', label: '比较期间', children: `${item.start_on} 至 ${item.end_on}` },
          { key: 'date', label: '日期字段', children: item.date_field_label ?? item.date_field },
          { key: 'cutoff', label: '数据截止', children: item.data_cutoff ? new Date(item.data_cutoff).toLocaleString('zh-CN') : '暂无数据' },
          { key: 'version', label: '生效版本', children: item.version ? `版本 ${item.version} · ${item.effective_on}` : '候选试算' },
          { key: 'sources', label: '来源批次', children: item.sources.map((source) =>
            `${source.filename ?? source.source_system}（批次 ${source.batch_id}）`).join('、') || '对象补录' },
        ]} />
        {item.missing_rows > 0 && <Alert type="warning" showIcon message={`${item.missing_rows} 条事实缺少计算依据`} />}
      </div>)}
    </Space>
  </section>;
}
