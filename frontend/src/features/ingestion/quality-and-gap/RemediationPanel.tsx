import { useState } from 'react';
import { Link } from 'react-router-dom';
import { BusinessTable } from '../../../components/BusinessTable';
import { Button, Panel, ResourceState } from '../../../components/Controls';
import { WorkbenchDrawer } from '../../../components/WorkbenchDrawer';
import type { Api } from '../../../lib/api';
import { useResource } from '../../../lib/use-resource';
import { paths } from '../../../routes/registry';
import { DocumentExport } from '../../analytics/reports/DocumentExport';
import type { IngestionTransfer } from '../extract-and-load/api';
import { countText, download, quality, tableName } from './api';

type Quantification = {
  undecidable_order_count: number; order_count_complete: boolean; risk_amount: string | null;
  known_risk_amount: string | null; unknown_amount_order_nos: string[]; reasons: string[];
};
type RemediationItem = Quantification & {
  gap_id: number; title: string; owner_name: string; department_name: string | null;
  evidence: { issue_id: number; table_name: string; raw_doc_no: string; field_name: string; sales_order_nos: string[] }[];
};
type Remediation = Quantification & { check_id: number; items: RemediationItem[] };

function amount(value: Quantification) {
  if (value.risk_amount !== null) return `${value.risk_amount} 元`;
  return value.known_risk_amount !== null ? `可核对 ${value.known_risk_amount} 元，合计待核对` : '待核对';
}

export function RemediationPanel({ api, transfer, runId, canOpenSources, signal }: {
  api: Api; transfer: IngestionTransfer; runId?: number; canOpenSources: boolean; signal?: AbortSignal;
}) {
  const [revision, setRevision] = useState(0);
  const [selected, setSelected] = useState<number>();
  const result = useResource<Remediation>(api, runId === undefined ? null : `${quality}/remediation?check_id=${runId}`, revision, false, true);
  if (runId === undefined) return <Panel title="源头整改建议单">
    <p>尚无体检结果。落仓后执行体检，即可生成整改建议单。</p>
    {canOpenSources && <Link to={paths.sources}>查看数据源与落仓</Link>}
  </Panel>;
  return <Panel title="源头整改建议单">
    <ResourceState state={result}>{(value) => {
      const item = value.items.find((entry) => entry.gap_id === selected);
      return <>
        <dl className="quality-kpis">
          <div><dt>无法判定的订单</dt><dd>{value.order_count_complete ? '' : '至少 '}{countText(value.undecidable_order_count)}</dd></div>
          <div><dt>涉及金额</dt><dd>{amount(value)}</dd></div>
        </dl>
        {value.reasons.length > 0 && <ul>{value.reasons.map((reason) => <li key={reason}>{reason}</li>)}</ul>}
        <BusinessTable id="remediation" rows={value.items} rowKey="gap_id" empty="本次体检暂无登记的整改项"
          onRefresh={() => setRevision((index) => index + 1)} toolbar={[
            <DocumentExport key="download" formats={['pdf', 'docx']} label="导出整改建议单" download={(format) =>
              download(transfer, `/quality/remediation/export?format=${format}&check_id=${value.check_id}`,
                `源头整改建议单-${value.check_id}.${format}`, signal)} />,
          ]} columns={[
            { title: '缺口', dataIndex: 'title', render: (_, row) => <Button onClick={() => setSelected(row.gap_id)}>{row.title}</Button> },
            { title: '责任部门', dataIndex: 'department_name', render: (_, row) => row.department_name ?? '待确认' },
            { title: '责任人', dataIndex: 'owner_name' },
            { title: '不可判定订单数', key: 'orders', render: (_, row) =>
              `${row.order_count_complete ? '' : '至少 '}${countText(row.undecidable_order_count)}` },
            { title: '涉及金额', key: 'amount', render: (_, row) => amount(row) },
          ]} />
        {item && <WorkbenchDrawer title={item.title} onDismiss={() => setSelected(undefined)}>
          <p>涉及金额 {amount(item)}</p>
          {item.reasons.length > 0 && <ul>{item.reasons.map((reason) => <li key={reason}>{reason}</li>)}</ul>}
          <BusinessTable id="remediationEvidence" rows={item.evidence} rowKey="issue_id" columns={[
            { title: '业务台账', dataIndex: 'table_name', render: (_, row) => tableName(row.table_name) },
            { title: '原始单号', dataIndex: 'raw_doc_no', copyable: true, ellipsis: true },
            { title: '异常字段', dataIndex: 'field_name' },
            { title: '相关订单', key: 'orders', render: (_, row) => row.sales_order_nos.join('、') || '待核对' },
          ]} />
        </WorkbenchDrawer>}
      </>;
    }}</ResourceState>
    {result.errorStatus === 409 && <Button onClick={() => setRevision((index) => index + 1)}>重新生成预览</Button>}
  </Panel>;
}
