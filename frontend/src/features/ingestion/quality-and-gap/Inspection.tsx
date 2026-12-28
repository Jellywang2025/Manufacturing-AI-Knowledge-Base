import { BusinessTable } from '../../../components/BusinessTable';
import { Select } from 'antd';
import { Button, Panel } from '../../../components/Controls';
import { useOptionalSearch } from '../../../lib/use-optional-search';
import { tableName, type QualityIssue, type QualityRun } from './api';

export function Inspection({ run, onRegister }: { run: QualityRun | null; onRegister?: (issue: QualityIssue) => void }) {
  const [search, update] = useOptionalSearch();
  const dimension = search.get('issueDimension') ?? undefined;
  if (!run) return <section className="panel empty-panel"><p>执行质量体检后，可在此定位待核对单据。</p></section>;
  const tested = run.dimensions.some((item) => item.total_count > 0);
  return <Panel title="异常定位">
    {run.issues.length ? <div className="table-scroll quality-issue-table" tabIndex={0} aria-label="异常定位表">
      <BusinessTable id="qualityIssues" rows={dimension ? run.issues.filter((issue) => issue.dimension === dimension) : run.issues}
        rowKey="id" toolbar={[<Select key="dimension" aria-label="检查维度" value={dimension} placeholder="检查维度" allowClear
          options={run.dimensions.map((item) => ({ value: item.code, label: item.name }))}
          onChange={(value) => update('issueDimension', value)} />]} columns={[
        { title: '检查维度', dataIndex: 'dimension',
          render: (_, issue) => run.dimensions.find((item) => item.code === issue.dimension)?.name },
        { title: '业务台账', dataIndex: 'table_name', render: (_, issue) => tableName(issue.table_name) },
        { title: '原始单号', dataIndex: 'raw_doc_no', copyable: true, ellipsis: true, onCell: () => ({ className: 'tabular' }) },
        { title: '异常说明', dataIndex: 'plain_summary', ellipsis: true },
        { title: '操作', key: 'actions', fixed: 'right', hideInTable: !onRegister, render: (_, issue) =>
          onRegister && <Button onClick={() => onRegister(issue)}>登记缺口</Button> },
      ]} />
    </div> : <p className="muted">{tested ? '本次体检未发现异常。' : '暂无异常定位记录。'}</p>}
  </Panel>;
}
