import { BusinessTable } from '../../../components/BusinessTable';
import { Panel } from '../../../components/Controls';
import { tableName, type QualityRun } from './api';

export function Inspection({ run }: { run: QualityRun | null }) {
  if (!run) return <section className="panel empty-panel"><p>执行质量体检后，可在此定位待核对单据。</p></section>;
  const tested = run.dimensions.some((item) => item.total_count > 0);
  return <Panel title="异常定位">
    {run.issues.length ? <div className="table-scroll quality-issue-table" tabIndex={0} aria-label="异常定位表">
      <BusinessTable id="qualityIssues" rows={run.issues} rowKey="id" columns={[
        { title: '检查维度', dataIndex: 'dimension',
          render: (_, issue) => run.dimensions.find((item) => item.code === issue.dimension)?.name },
        { title: '业务台账', dataIndex: 'table_name', render: (_, issue) => tableName(issue.table_name) },
        { title: '原始单号', dataIndex: 'raw_doc_no', copyable: true, ellipsis: true, onCell: () => ({ className: 'tabular' }) },
        { title: '异常说明', dataIndex: 'plain_summary', ellipsis: true },
      ]} />
    </div> : <p className="muted">{tested ? '本次体检未发现异常。' : '暂无异常定位记录。'}</p>}
  </Panel>;
}
