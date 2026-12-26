import { ArrowUpRight, ShieldCheck } from 'lucide-react';
import type { ReactNode } from 'react';
import { Link } from 'react-router-dom';
import { ConfirmDialog } from '../../components/WorkbenchDrawer';
import { Button, Feedback } from '../../components/Controls';
import { paths } from '../../layout/navigation';
import type { Api } from '../../lib/api';
import { useMutation } from '../../lib/use-resource';
import type { Workspace } from '../system/types';
import type { AttachmentTransfer } from './api';
import './fde.css';

export type FdePageProps = { api: Api; transfer: AttachmentTransfer; workspace?: Workspace };

export const toolLinks = [
  { path: paths.organization, label: '组织与权限' },
  { path: paths.dataSources, label: '数据源与落仓' },
  { path: paths.dataQuality, label: '体检与 Data Gap' },
  { path: paths.dataMapping, label: '对象与表映射' },
  { path: paths.dataMetrics, label: '指标口径裁决' },
  { path: paths.mcpServices, label: 'MCP 服务发布' },
];

const dateFormat = new Intl.DateTimeFormat('zh-CN', {
  year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit',
});

export function Timestamp({ value }: { value: string }) {
  return <time className="tabular" dateTime={value}>{dateFormat.format(new Date(value))}</time>;
}

export function ToolLink({ path }: { path: string | null }) {
  const target = toolLinks.find((tool) => tool.path === path);
  if (!target) return null;
  return <Link className="fde-tool-link" to={target.path}>
    {target.label}<ArrowUpRight size={13} aria-hidden="true" />
  </Link>;
}

export function ArchiveBoundary() {
  return <div className="fde-boundary">
    <ShieldCheck size={16} aria-hidden="true" />
    <p>内部过程档案 · 默认绝不进入企业员工问答与 MCP 检索</p>
  </div>;
}

export function NoWorkspace() {
  return <section className="panel empty-panel fde-empty">
    <p>建立企业工作空间后即可开始记录入企过程。</p>
    <Link className="button button-default" to={paths.organization}>前往组织与权限</Link>
  </section>;
}

export function FdeResourceState<T>({ data, retry, children }: {
  data: { value?: T; error?: string }; retry: () => void; children: (value: T) => ReactNode;
}) {
  return <>
    {data.error && <div className="fde-load-error">
      <Feedback error={data.error} /><Button onClick={retry}>重试</Button>
    </div>}
    {data.value === undefined
      ? !data.error && <p className="muted" role="status">正在加载…</p>
      : children(data.value)}
  </>;
}

export function ConfirmDelete({ title, children, onCancel, onConfirm }: {
  title: string; children: ReactNode; onCancel: () => void; onConfirm: () => Promise<void>;
}) {
  const { pending, result, run } = useMutation();
  return <ConfirmDialog title={title} onDismiss={pending ? undefined : onCancel}>
    <p className="fde-wrap">{children}</p>
    <Feedback error={result.error} />
    <div className="form-actions">
      <Button onClick={onCancel} disabled={pending}>取消</Button>
      <Button variant="danger" onClick={() => void run(onConfirm, '')} disabled={pending}>
        {pending ? '正在删除…' : '确认删除'}
      </Button>
    </div>
  </ConfirmDialog>;
}
