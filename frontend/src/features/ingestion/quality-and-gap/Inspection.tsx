import { Panel } from '../../../components/ui';
import { countText, percent, tableName, type QualityRun } from './api';

export function Inspection({ run }: { run: QualityRun | null }) {
  if (!run) return <section className="panel empty-panel"><p>执行质量体检后，即可查看合格率和待核对单据。</p></section>;
  const tested = run.dimensions.some((item) => item.total_count > 0);
  return <>
    <Panel title="六维合格率">
      {!tested && <p className="muted">当前工作空间暂无可体检的落仓记录。</p>}
      <ul className="quality-dimensions">
        {run.dimensions.map((dimension) => <li key={dimension.code} className="quality-dimension">
          <div className="quality-dimension-heading">
            <h3>{dimension.name}</h3>
            <span className="tabular">{dimension.total_count ? percent(dimension.pass_rate) : '暂无检查项'}</span>
          </div>
          <progress max={100} value={dimension.pass_rate} aria-label={dimension.name}
            data-warning={dimension.issue_count > 0} />
          <p className="muted tabular">{countText(dimension.total_count)} 项检查 · {countText(dimension.issue_count)} 项异常</p>
        </li>)}
      </ul>
    </Panel>
    <Panel title="异常定位">
      {run.issues.length ? <div className="table-scroll quality-issue-table" tabIndex={0} aria-label="异常定位表">
        <table>
          <thead><tr><th>检查维度</th><th>业务台账</th><th>原始单号</th><th>异常说明</th></tr></thead>
          <tbody>{run.issues.map((issue) => <tr key={issue.id}>
            <td>{run.dimensions.find((item) => item.code === issue.dimension)?.name}</td>
            <td>{tableName(issue.table_name)}</td>
            <td><code className="quality-doc tabular">{issue.raw_doc_no}</code></td>
            <td>{issue.plain_summary}</td>
          </tr>)}</tbody>
        </table>
      </div> : <p className="muted">{tested ? '本次体检未发现异常。' : '暂无异常定位记录。'}</p>}
    </Panel>
  </>;
}
