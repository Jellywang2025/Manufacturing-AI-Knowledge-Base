import { Download } from 'lucide-react';
import { useState } from 'react';
import { Button, Feedback, Field, Panel, ResourceState } from '../../../components/ui';
import type { Api } from '../../../lib/api';
import { useMutation, useResource } from '../../../lib/use-resource';
import { ingestionPath, roles, type Cde, type IngestionTransfer, type Role } from './api';

export function Catalog({ api, transfer }: { api: Api; transfer: IngestionTransfer }) {
  const [role, setRole] = useState<Role | ''>('');
  const catalog = useResource<Cde[]>(api, `${ingestionPath}/cde-list${role ? `?role=${role}` : ''}`);
  const download = useMutation();

  function exportFile(format: 'csv' | 'xlsx') {
    void download.run(async () => {
      const response = await transfer(`/cde-list/export?format=${format}${role ? `&role=${role}` : ''}`);
      const url = URL.createObjectURL(await response.blob());
      const link = document.createElement('a');
      link.href = url;
      link.download = `OTC最小取数清单-${role ? roles[role] : '全部'}.${format}`;
      document.body.append(link);
      link.click();
      link.remove();
      window.setTimeout(() => URL.revokeObjectURL(url), 1000);
    }, '已导出取数清单');
  }

  return <Panel title="OTC 最小取数清单">
    <div className="ingestion-toolbar">
      <Field label="经办岗位"><select value={role} onChange={(event) => setRole(event.target.value as Role | '')}>
        <option value="">全部岗位</option>
        {Object.entries(roles).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
      </select></Field>
      <div className="form-actions">
        <Button disabled={download.pending || !catalog.value?.length} onClick={() => exportFile('csv')}><Download size={14} aria-hidden="true" />导出 CSV</Button>
        <Button disabled={download.pending || !catalog.value?.length} onClick={() => exportFile('xlsx')}><Download size={14} aria-hidden="true" />导出 XLSX</Button>
      </div>
    </div>
    <Feedback {...download.result} />
    <ResourceState state={catalog}>{(items) => items.length ? <div className="ingestion-catalog">
      {items.map((item) => <article key={`${item.role}/${item.table_code}`} className="ingestion-cde-item">
        <header className="ingestion-item-title">
          <h3>{item.table_name}</h3><span className="muted">{roles[item.role]}</span><code>{item.table_code}</code>
        </header>
        <p>{item.plain_guide}</p>
        <dl className="ingestion-facts">
          <div><dt>必需字段</dt><dd>{item.required_fields.map((field) => field.field_name).join('、')}</dd></div>
          <div><dt>脱敏边界</dt><dd>{item.masking_boundary}</dd></div>
        </dl>
        <details>
          <summary>查看 {item.sample_rows.length} 条样例</summary>
          <div className="table-scroll" tabIndex={0} aria-label={`${item.table_name}样例`}>
            <table><thead><tr>{item.required_fields.map((field) => <th key={field.field_code} scope="col">
              {field.field_name}<code>{field.field_code}</code>
            </th>)}</tr></thead>
              <tbody>{item.sample_rows.map((row, index) => <tr key={index}>
                {item.required_fields.map((field) => <td className="tabular" key={field.field_code}>{row[field.field_code] ?? '—'}</td>)}
              </tr>)}</tbody>
            </table>
          </div>
        </details>
      </article>)}
    </div> : <p className="muted">当前岗位没有取数清单。</p>}</ResourceState>
  </Panel>;
}
