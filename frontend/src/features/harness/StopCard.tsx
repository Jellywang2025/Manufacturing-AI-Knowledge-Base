import { DrawerForm, ProFormDatePicker, ProFormDateTimePicker, ProFormSelect, ProFormSwitch,
  ProFormTextArea } from '@ant-design/pro-components';
import { Alert, Button, Card, Space, Tag } from 'antd';
import { useRef, useState } from 'react';
import { workbenchDrawerWidth } from '../../components/WorkbenchDrawer';
import { ApiError, errorMessage, type Api } from '../../lib/api';
import { useResource } from '../../lib/use-resource';
import { decisionPath, riskLabels, statusLabels, type Action, type DecisionReceipt, type Proposal } from './api';
import './harness.css';

const ruleActionLabels: Record<Action, string> = {
  approve: '批准', reject: '驳回重算', exception: '本单特批', transfer: '转交', snooze: '暂缓提醒',
};

type FormData = { reason?: string; expires_on?: string; propose_rule?: boolean; target_user_id?: number; remind_at?: string };
type Recipient = { id: number; name: string };
type Selection = Pick<Proposal, 'proposal_id' | 'version' | 'fact_version' | 'workspace_id'> & { action: Action };

function snapshot(card: Proposal, action: Action): Selection {
  return {
    action, proposal_id: card.proposal_id, version: card.version,
    fact_version: card.fact_version, workspace_id: card.workspace_id,
  };
}

function isCurrent(card: Proposal, target: Selection) {
  return target.workspace_id === card.workspace_id && target.proposal_id === card.proposal_id
    && target.version === card.version && target.fact_version === card.fact_version && card.actions.includes(target.action);
}

function Details({ values }: { values: Record<string, unknown> }) {
  const names: Record<string, string> = {
    order_no: '销售订单', amount: '金额（元）', reason: '拦截原因', actions: '待执行动作',
    contract_no: '合同编号', action_label: '申请事项', source: '来源', record_id: '原始记录',
    batch_id: '批次', mapping_version_id: '映射版本', scope: '执行范围', action: '动作',
  };
  const visible = Object.entries(values).filter(([, value]) => typeof value === 'string'
    || typeof value === 'number' || typeof value === 'boolean'
    || (Array.isArray(value) && value.every((entry) => typeof entry === 'string')));
  return <dl className="harness-details">
    {visible.map(([name, value]) => <div key={name}>
      <dt>{names[name] ?? name}</dt>
      <dd>{typeof value === 'boolean' ? (value ? '是' : '否') : Array.isArray(value) ? value.join('、') : String(value)}</dd>
    </div>)}
  </dl>;
}

export function StopCard({ api, card, channel, onReceipt, onRefresh }: {
  api: Api; card: Proposal; channel: 'web' | 'assistant'; onReceipt: (message: string) => void; onRefresh?: () => void;
}) {
  const [selection, setSelection] = useState<Selection>();
  const dialog = selection && isCurrent(card, selection) ? selection : undefined;
  const action = dialog?.action;
  const actionLabels = card.risk === 'receivable' || card.risk === 'commitment'
    ? ruleActionLabels : { ...ruleActionLabels, reject: '驳回' };
  const [pending, setPending] = useState(false);
  const [failed, setFailed] = useState<string>();
  const [blocked, setBlocked] = useState(false);
  const running = useRef(false);
  const resource = useResource<Recipient[]>(api, action === 'transfer' ? `/harness/proposals/${card.proposal_id}/recipients` : null);
  const { summary, 原单: source, ...details } = card.facts;

  async function submit(target: Selection, data: FormData = {}) {
    if (running.current || blocked || !isCurrent(card, target)) return false;
    running.current = true;
    setPending(true);
    setFailed(undefined);
    try {
      const reply = await api<DecisionReceipt>(decisionPath(target.proposal_id, channel), {
        method: 'POST', body: { action: target.action, version: target.version, fact_version: target.fact_version, ...data },
      });
      setBlocked(true);
      setSelection(undefined);
      onReceipt(reply.message);
      return true;
    } catch (error) {
      setFailed(errorMessage(error));
      if (error instanceof ApiError && [401, 403, 404, 409].includes(error.status)) {
        setBlocked(true);
        setSelection(undefined);
      }
      return false;
    } finally {
      running.current = false;
      setPending(false);
    }
  }

  return <Card className="harness-card" size="small" title={riskLabels[card.risk]} extra={<Space wrap>
    {card.level === 'high' && <Tag color="volcano">高危</Tag>}
    <Tag color={card.status === 'approved' ? 'success' : undefined}>{statusLabels[card.status] ?? card.status}</Tag>
  </Space>}>
    <section aria-label="事实与出处">
      <h3>事实与出处</h3>
      {typeof summary === 'string' && <p>{summary}</p>}
      <Details values={details} />
      {typeof source === 'string' && source.startsWith('/') && !source.startsWith('//')
        && <a href={source}>查看原单</a>}
    </section>
    <section aria-label="影响范围">
      <h3>影响范围</h3><Details values={card.impact} />
    </section>
    <section aria-label="建议方案">
      <h3>建议方案</h3><ol>{card.options.map((item) => <li key={item.action}>{item.label}</li>)}</ol>
    </section>
    <section aria-label="拍板处置">
      {failed && !action && <Alert type="error" showIcon message={failed} />}
      {blocked && failed && onRefresh && <Button onClick={onRefresh}>重新读取提案</Button>}
      {!blocked && <Space wrap>
        {card.actions.map((candidate) =>
          <Button key={candidate} type={candidate === 'approve' ? 'primary' : 'default'}
            disabled={pending} onClick={() => {
              const target = snapshot(card, candidate);
              if (candidate === 'approve') void submit(target);
              else setSelection(target);
            }}>
            {actionLabels[candidate]}
          </Button>)}
      </Space>}
    </section>
    {dialog && <DrawerForm<FormData> title={actionLabels[dialog.action]} open width={workbenchDrawerWidth('form')}
      onOpenChange={(open) => { if (!open && !pending) { setSelection(undefined); setFailed(undefined); } }}
      drawerProps={{ destroyOnHidden: true, maskClosable: !pending }}
      submitter={{ searchConfig: { submitText: '确认提交' }, submitButtonProps: { loading: pending } }}
      onFinish={(value) => {
        const { reason, expires_on, target_user_id, remind_at, propose_rule } = value;
        if (action === 'reject') return submit(dialog, { reason });
        if (action === 'exception') return submit(dialog, { reason: reason?.trim() || undefined, expires_on,
          propose_rule: propose_rule ?? false });
        if (action === 'transfer') return submit(dialog, { target_user_id });
        return submit(dialog, { remind_at: remind_at ? new Date(remind_at).toISOString() : undefined });
      }}>
      {failed && <Alert type="error" showIcon message={failed} />}
      {(action === 'reject' || action === 'exception') && <ProFormTextArea name="reason" label="理由"
        fieldProps={{ maxLength: 500, showCount: true }}
        rules={action === 'reject' ? [{ required: true, whitespace: true, message: '请填写驳回理由' }] : undefined} />}
      {action === 'exception' && <>
        <ProFormDatePicker name="expires_on" label="到期日（含当日）" rules={[{ required: true }]} />
        <ProFormSwitch name="propose_rule" label="申请沉淀为待老板审批的通用规则" />
      </>}
      {action === 'transfer' && <>
        {resource.error && <Alert type="error" message={resource.error} />}
        <ProFormSelect name="target_user_id" label="责任人" rules={[{ required: true }]}
          options={resource.value?.map((user) => ({ label: user.name, value: user.id })) ?? []} />
      </>}
      {action === 'snooze' && <ProFormDateTimePicker name="remind_at" label="提醒时间" rules={[{ required: true }]} />}
    </DrawerForm>}
  </Card>;
}
