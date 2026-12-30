import { BusinessTable } from '../../../components/BusinessTable';
import { Link } from 'react-router-dom';
import { Panel, ResourceState } from '../../../components/Controls';
import { paths } from '../../../layout/navigation';
import type { Api } from '../../../lib/api';
import { useResource } from '../../../lib/use-resource';
import { auditPath, enterpriseSsePath, type AuditEvent } from '../api';

export function EnterpriseAccess({ canManageTokens }: { canManageTokens: boolean }) {
  return <Panel title="接入企业服务">
    <p>请使用当前企业工作空间签发的企业受限令牌。调用按绑定员工或岗位的权限读取，令牌吊销后立即失效。</p>
    <p>获授权员工可起草待拍板提案。责任人须核对原单并确认，外部客户端无法直接执行或批准。</p>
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
  explore_business: '经营查证',
  query_margin: '授权订单毛利',
  draft_stop: '起草待拍板提案',
  supplement_settlement: '补充结算依据',
  fde_checklist_update: '治理操作',
  unknown: '其他请求',
};

const outcomes: Record<string, { label: string; color: string }> = {
  allowed: { label: '成功', color: 'green' },
  denied: { label: '拒绝', color: 'red' },
  cancelled: { label: '已取消', color: 'muted' },
  aborted: { label: '连接已中断', color: 'muted' },
};

export function CallAudit({ api, revision }: { api: Api; revision: number }) {
  const audit = useResource<AuditEvent[]>(api, auditPath, revision, true);
  return <Panel title="调用审计">
    <ResourceState state={audit}>{(entries) => {
      const calls = entries.flatMap((entry) => {
        const match = /^mcp\.call\.([a-z_]+)\.(allowed|denied|cancelled|aborted)$/.exec(entry.action);
        return match ? [{ ...entry, tool: labels[match[1]] ?? labels.unknown, outcome: outcomes[match[2]] }] : [];
      });
      if (!calls.length) return <p className="muted">暂无企业服务调用记录。</p>;
      return <div className="table-scroll"><BusinessTable id="mcpAudit" rows={calls} rowKey="id" className="mcp-audit-table" columns={[
        { title: '时间', dataIndex: 'created_at', render: (_, row) =>
          <time dateTime={row.created_at}>{new Date(row.created_at).toLocaleString('zh-CN', { hour12: false })}</time> },
        { title: '工具', dataIndex: 'tool', ellipsis: true },
        { title: '用户编号', dataIndex: 'user_id', align: 'right' },
        { title: '令牌编号', dataIndex: 'mcp_token_id', align: 'right' },
        { title: '调用结果', key: 'outcome',
          render: (_, row) => <span className={`mcp-light mcp-light-${row.outcome.color}`}>{row.outcome.label}</span> },
      ]} /></div>;
    }}</ResourceState>
  </Panel>;
}
