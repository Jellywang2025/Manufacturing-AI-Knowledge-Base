import { useMemo, useState } from 'react';
import { EmptyJourney, NextStepLink, type NextStep } from '../../../components/empty/EmptyJourney';
import { ConfirmDialog } from '../../../components/WorkbenchDrawer';
import { Button, Feedback, Panel, ResourceState } from '../../../components/Controls';
import { ApiError, type Api } from '../../../lib/api';
import { useMutation, useResource } from '../../../lib/use-resource';
import { readinessPath, setPublication, type GapWarning, type Light, type Readiness, type RepairCode } from '../api';
import { CallAudit, EnterpriseAccess } from '../enterprise/EnterpriseAccess';
import './publication.css';

const lights: Record<Light, string> = { red: '红灯', yellow: '黄灯', green: '绿灯' };
const toolLights: Record<Light, string> = { red: '阻断', yellow: '有数据缺口', green: '就绪' };
const lightDescription: Record<Light, string> = {
  red: '请处理阻断项后再发布。',
  yellow: '管理员确认后可发布。每次调用附带以下缺口和限制。',
  green: '数据映射和交付口径已就绪。',
};

type RepairLink = (code: RepairCode, target: { gapId: number } | { repairRef: string }, name: string) => NextStep | undefined;

function warningLinks(state: Readiness, code: string, repair: RepairLink) {
  const groups = state.repair_targets?.filter((item) => item.code === code);
  if (groups?.length !== 1) return [];
  const [group] = groups;
  const links = group.gap_ids.flatMap((gapId) => {
    const gap = state.gap_basis?.find((item) => item.id === gapId);
    const link = gap && repair(group.code, { gapId }, gap.title + ' · 缺口编号 ' + gapId);
    return link ? [link] : [];
  });
  for (const fact of group.facts) {
    const label = 'shipment_no' in fact
      ? '订单 ' + fact.sales_order_no + ' · 出库单 ' + fact.shipment_no : '合产工单 ' + fact.work_order_no;
    const link = repair(group.code, { repairRef: fact.ref }, label);
    if (link) links.push(link);
  }
  return links;
}

function Warnings({ warnings, showMessage = true, repair }: {
  warnings: GapWarning[]; showMessage?: boolean; repair?: (code: string) => NextStep[];
}) {
  return <ul className="mcp-findings">{warnings.map((warning) => <li key={warning.code}>
    {showMessage && <p>{warning.message}</p>}<p className="muted">{warning.limitation}</p>
    {repair?.(warning.code).map((action) => <p key={action.to}><NextStepLink action={action} /></p>)}
  </li>)}</ul>;
}

type Props = {
  api: Api; hasWorkspace: boolean; canPublish: boolean; canAudit: boolean; canManageTokens: boolean;
  authorityKey?: string; repair?: { mapping?: NextStep; ruling?: NextStep; gap?: RepairLink };
};

export function McpPublication(props: Props) {
  const { api, authorityKey } = props;
  const scope = useMemo(() => ({ key: authorityKey, api: ((path, options) => api(path, options)) as Api }), [api, authorityKey]);
  return <PublicationSession key={scope.key} {...props} api={scope.api} />;
}

function PublicationSession({ api, hasWorkspace, canPublish, canAudit, canManageTokens, repair }: Props) {
  const [inspection, setInspection] = useState(0);
  const [confirm, setConfirm] = useState<Readiness>();
  const mutation = useMutation();
  const repairGap = repair?.gap;
  const revision = inspection + mutation.revision;
  const readiness = useResource<Readiness>(api, hasWorkspace && canPublish ? readinessPath : null, revision, false, true);

  function publish(published: boolean, warningRevision?: string) {
    setConfirm(undefined);
    void mutation.run(async () => {
      try {
        await setPublication(api, published, warningRevision);
      } catch (error) {
        if (error instanceof ApiError && error.status === 409) setInspection((value) => value + 1);
        throw error;
      }
    }, published ? '企业服务发布成功' : '企业服务已停止发布');
  }

  return <div className="page-stack mcp-page">
    <div className="page-heading"><h1>MCP 服务发布</h1>
      {hasWorkspace && (canPublish || canAudit) && <Button onClick={() => setInspection((value) => value + 1)}>重新检查</Button>}
    </div>
    {!hasWorkspace ? <EmptyJourney description="请选择要管理的企业工作空间。" /> : <>
      <Feedback {...mutation.result} />
      <div className="mcp-publication-grid">
        {canPublish ? <Panel title="发布就绪">
          <ResourceState state={readiness}>{(state) => <>
            <div className="mcp-summary">
              <span className={`mcp-light mcp-light-${state.status}`}>{lights[state.status]}</span>
              <span className="mcp-published">{state.published ? '已发布' : state.enabled ? '发布已暂停' : '未发布'}</span>
            </div>
            <p className="muted">{lightDescription[state.status]}</p>
            {state.blockers.length > 0 && <ul className="mcp-findings">{state.blockers.map((blocker) => {
              const action = blocker.code === 'unconfirmed_ruling' ? repair?.ruling
                : ['missing_mapping', 'broken_primary_keys'].includes(blocker.code) ? repair?.mapping : undefined;
              return <li key={blocker.code}><p>{blocker.message}</p>{action && <NextStepLink action={action} />}</li>;
            })}</ul>}
            {state.warnings.length > 0 && <Warnings warnings={state.warnings}
              repair={repairGap ? (code) => warningLinks(state, code, repairGap) : undefined} />}
            {!!state.gap_basis?.length && <details className="mcp-gap-basis">
              <summary>查看缺口台账详情</summary>
              <ul className="mcp-findings">{state.gap_basis.map((gap) => <li key={gap.id}>
                <p>{gap.title}</p><p className="muted">{gap.affected_scope}</p>
                <p className="muted">{gap.degradation_strategy}</p>
              </li>)}</ul>
            </details>}
            <ul className="mcp-tools" aria-label="企业只读工具">{state.tools.map((tool) => <li key={tool.name}>
              <span>{tool.label}</span><span className={`mcp-light mcp-light-${tool.status}`}>{toolLights[tool.status]}</span>
            </li>)}</ul>
            <div className="form-actions mcp-action">
              {!state.published && <Button variant="primary" disabled={state.status === 'red' || mutation.pending || (state.status === 'yellow' && !state.warning_revision)}
                onClick={() => state.status === 'yellow' ? setConfirm(state) : publish(true)}>发布企业 MCP</Button>}
              {(state.enabled ?? state.published) && <Button disabled={mutation.pending} onClick={() => publish(false)}>停止发布</Button>}
            </div>
          </>}</ResourceState>
        </Panel> : <Panel title="发布就绪"><p className="muted">请联系具有发布权限的工作空间管理员查看。</p></Panel>}
        <EnterpriseAccess canManageTokens={canManageTokens} />
      </div>
      {canAudit && <CallAudit api={api} revision={revision} />}
    </>}
    {canPublish && confirm && !readiness.error && readiness.value?.warning_revision === confirm.warning_revision
      && <ConfirmDialog title="确认黄灯发布" onDismiss={() => setConfirm(undefined)}>
      <p>每次调用都会带上数据缺口与以下限制。</p>
      <Warnings warnings={confirm.warnings} showMessage={false} />
      <div className="form-actions"><Button onClick={() => setConfirm(undefined)}>取消</Button>
        <Button variant="primary" disabled={!confirm.warning_revision}
          onClick={() => publish(true, confirm.warning_revision ?? undefined)}>确认发布</Button></div>
    </ConfirmDialog>}
  </div>;
}
