import { Button, Feedback, Field, Panel, ResourceState } from '../../../components/ui';
import type { Api } from '../../../lib/api';
import { useMutation, useResource } from '../../../lib/use-resource';
import { methods, timeLabel, type MethodLog, type Snapshot, type Version } from './types';

export function History({ api, path, versions, canCreate }: {
  api: Api; path: string; versions: Version[]; canCreate: boolean;
}) {
  const mutation = useMutation();
  const results = useResource<Snapshot[]>(api, `${path}/snapshots`, mutation.revision);
  const confirmedMethods = [...new Set(versions.map((item) => item.method))];

  return <div className="ruling-history">
    <Panel title="历史结果">
      {canCreate && versions.length > 0
        ? <form className="form-stack" onSubmit={(event) => {
          event.preventDefault();
          const fields = new FormData(event.currentTarget);
          const selected = fields.get('method');
          const body = selected
            ? { business_date: fields.get('date'), mode: 'recalculated', method: selected }
            : { business_date: fields.get('date'), mode: 'published' };
          void mutation.run(async () => {
            await api<Snapshot>(`${path}/snapshots`, { method: 'POST', body });
          }, selected ? '已保存重算结果' : '已取得原发布结果');
        }}>
          <div className="ruling-fields">
            <Field label="业务日期"><input type="date" name="date" required /></Field>
            <Field label="结果口径">
              <select name="method" defaultValue="">
                <option value="">按业务日期发布或查看原结果</option>
                {confirmedMethods.map((method) => <option key={method} value={method}>
                  重算 · {methods[method]}
                </option>)}
              </select>
            </Field>
          </div>
          <div className="form-actions">
            <Button type="submit" variant="primary" disabled={mutation.pending}>取得结果</Button>
          </div>
          <Feedback {...mutation.result} />
        </form>
        : <p className="muted">{versions.length ? '查看已发布的结果与重算记录。' : '确认计算方法后可生成结果。'}</p>}
    </Panel>
    <ResourceState state={results}>{(items) => <div className="ruling-history-grid">
      <Panel title="原发布结果"><ResultRows items={items.filter((item) => item.mode === 'published')} versions={versions} /></Panel>
      <Panel title="重算结果"><ResultRows items={items.filter((item) => item.mode === 'recalculated')} versions={versions} /></Panel>
    </div>}</ResourceState>
  </div>;
}

function ResultRows({ items, versions }: { items: Snapshot[]; versions: Version[] }) {
  if (!items.length) return <p className="muted">暂无结果。</p>;
  return <ul className="ruling-results">
    {items.map((item) => {
      const version = versions.find((row) => row.id === item.version_id);
      return <li key={item.id}>
        <div><time dateTime={item.business_date}>{item.business_date}</time><strong>{item.value} {item.unit}</strong></div>
        <p>{item.definition}</p>
        {version && <small>第 {version.version} 版 · 生效日期 {version.effective_on}</small>}
      </li>;
    })}
  </ul>;
}

export function AuditLogs({ api, path, revision }: { api: Api; path: string; revision: number }) {
  const logs = useResource<MethodLog[]>(api, `${path}/audit-logs`, revision);
  return <Panel title="数据日志">
    <ResourceState state={logs}>{(items) => items.length
      ? <div className="table-scroll"><table>
        <thead><tr><th>变更项</th><th>原方法</th><th>新方法</th><th>确认人</th><th>确认时间</th><th>生效日期</th></tr></thead>
        <tbody>{items.map((item) => <tr key={item.effective_on}>
          <td>计算方法</td><td>{item.old_value ?? '首次确认'}</td><td>{item.new_value}</td>
          <td>{item.confirmed_by_name}</td><td>{timeLabel(item.confirmed_at)}</td><td>{item.effective_on}</td>
        </tr>)}</tbody>
      </table></div>
      : <p className="muted">暂无确认记录。</p>}
    </ResourceState>
  </Panel>;
}
