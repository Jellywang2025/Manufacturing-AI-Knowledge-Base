import { Link } from 'react-router-dom';
import { Panel, ResourceState } from '../../../components/ui';
import { paths } from '../../../layout/navigation';
import type { Api } from '../../../lib/api';
import { useResource } from '../../../lib/use-resource';
import { auditPath, enterpriseSsePath, type AuditEvent } from '../api';

export function EnterpriseAccess({ canManageTokens }: { canManageTokens: boolean }) {
  return <Panel title="接入企业服务">
    <p>请使用当前企业工作空间签发的企业受限令牌。调用按绑定员工或岗位的权限读取，令牌吊销后立即失效。</p>
    {canManageTokens && <p>在<Link className="mcp-link" to={paths.organization}>组织与权限</Link>的「MCP 令牌」栏目签发或吊销令牌。</p>}
    <dl className="mcp-connection">
      <div><dt>内网 HTTP/SSE</dt><dd><code>{window.location.origin}{enterpriseSsePath}</code></dd>
        <dd>在客户端的 Authorization 请求头中使用 Bearer 令牌。</dd></div>
      <div><dt>本地 stdio</dt><dd><code>python -m app.modules.mcp_server.transport</code></dd>
        <dd>在已配置应用运行环境的客户端进程中，通过 <code>MAKB_MCP_TOKEN</code> 提供令牌。</dd></div>
    </dl>
  </Panel>;
}

const labels: Record<string, string> = {
  query_orders: '订单跟进',
  query_receivables: '回款催收',
  query_metrics: '经营指标',
  search_documents: '企业资料检索',
  analyze_otc: '场景归因',
  supplement_settlement: '补充结算依据',
  fde_checklist_update: '治理操作',
  unknown: '其他请求',
};

export function CallAudit({ api, revision }: { api: Api; revision: number }) {
  const audit = useResource<AuditEvent[]>(api, auditPath, revision, true);
  return <Panel title="调用审计">
    <ResourceState state={audit}>{(entries) => {
      const calls = entries.flatMap((entry) => {
        const match = /^mcp\.call\.([a-z_]+)\.(allowed|denied)$/.exec(entry.action);
        return match ? [{ ...entry, tool: labels[match[1]] ?? labels.unknown, allowed: match[2] === 'allowed' }] : [];
      });
      if (!calls.length) return <p className="muted">暂无企业服务调用记录。</p>;
      return <div className="table-scroll"><table className="mcp-audit-table">
        <thead><tr><th>时间</th><th>工具</th><th>用户编号</th><th>令牌编号</th><th>调用结果</th></tr></thead>
        <tbody>{calls.map((row) => <tr key={row.id}>
          <td><time dateTime={row.created_at}>{new Date(row.created_at).toLocaleString('zh-CN', { hour12: false })}</time></td>
          <td>{row.tool}</td><td>{row.user_id ?? '—'}</td><td>{row.mcp_token_id ?? '—'}</td>
          <td><span className={`mcp-light mcp-light-${row.allowed ? 'green' : 'red'}`}>{row.allowed ? '成功' : '拒绝'}</span></td>
        </tr>)}</tbody>
      </table></div>;
    }}</ResourceState>
  </Panel>;
}
