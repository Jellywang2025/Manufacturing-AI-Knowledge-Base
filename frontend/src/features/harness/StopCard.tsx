import { DrawerForm, ProFormDatePicker, ProFormDateTimePicker, ProFormSelect, ProFormSwitch,
  ProFormTextArea } from '@ant-design/pro-components';
import { Alert, Button, Card, Space, Tag } from 'antd';
import { useRef, useState } from 'react';
import { workbenchDrawerWidth } from '../../components/WorkbenchDrawer';
import { ApiError, errorMessage, type Api } from '../../lib/api';
import { useResource } from '../../lib/use-resource';
import { decisionPath, riskLabels, statusLabels, type Action, type DecisionReceipt, type Proposal } from './api';
import './harness.css';

const actionLabels: Record<Action, string> = {
  approve: '批准', reject: '驳回重算', exception: '本单特批', transfer: '转交', snooze: '暂缓提醒',
};

type FormData = { reason?: string; expires_on?: string; propose_rule?: boolean; target_user_id?: number; remind_at?: string };
type Recipient = { id: number; name: string };

function Details({ values }: { values: Record<string, unknown> }) {
  const visible = Object.entries(values).filter(([, value]) => typeof value === 'string'
    || typeof value === 'number' || typeof value === 'boolean');
  return <dl className="harness-details">
    {visible.map(([name, value]) => <div key={name}>
      <dt>{name}</dt><dd>{typeof value === 'boolean' ? (value ? '是' : '否') : String(value)}</dd>
    </div>)}
  </dl>;
}

export function StopCard({ api, card, channel, onReceipt, onRefresh }: {
  api: Api; card: Proposal; channel: 'web' | 'assistant'; onReceipt: (message: string) => void; onRefresh?: () => void;
}) {
  const [action, setAction] = useState<Action>();
  const [pending, setPending] = useState(false);
  const [failed, setFailed] = useState<string>();
  const [blocked, setBlocked] = useState(false);
  const running = useRef(false);
  const resource = useResource<Recipient[]>(api, action === 'transfer' ? `/harness/proposals/${card.proposal_id}/recipients` : null);
  const { summary, 原单: source, ...details } = card.facts;

  async function submit(chosen: Action, data: FormData = {}) {
    if (running.current || blocked) return false;
    running.current = true;
    setPending(true);
    setFailed(undefined);
    try {
      const reply = await api<DecisionReceipt>(decisionPath(card.proposal_id, channel), {
        method: 'POST', body: { action: chosen, version: card.version, fact_version: card.fact_version, ...data },
      });
      setBlocked(true);
      setAction(undefined);
      onReceipt(reply.message);
      return true;
    } catch (error) {
      setFailed(errorMessage(error));
      if (error instanceof ApiError && [401, 403, 404, 409].includes(error.status)) {
        setBlocked(true);
        setAction(undefined);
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
            disabled={pending} onClick={() => candidate === 'approve' ? void submit(candidate) : setAction(candidate)}>
            {actionLabels[candidate]}
          </Button>)}
      </Space>}
    </section>
    {action && <DrawerForm<FormData> title={actionLabels[action]} open width={workbenchDrawerWidth('form')}
      onOpenChange={(open) => { if (!open && !pending) { setAction(undefined); setFailed(undefined); } }}
      drawerProps={{ destroyOnHidden: true, maskClosable: !pending }}
      submitter={{ searchConfig: { submitText: '确认提交' }, submitButtonProps: { loading: pending } }}
      onFinish={(value) => {
        const { reason, expires_on, target_user_id, remind_at, propose_rule } = value;
        if (action === 'reject') return submit(action, { reason });
        if (action === 'exception') return submit(action, { reason: reason?.trim() || undefined, expires_on,
          propose_rule: propose_rule ?? false });
        if (action === 'transfer') return submit(action, { target_user_id });
        return submit(action, { remind_at: remind_at ? new Date(remind_at).toISOString() : undefined });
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
