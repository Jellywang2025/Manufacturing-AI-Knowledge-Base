import { Alert, Card, Descriptions, Spin } from 'antd';
import type { Api } from '../../lib/api';
import { useResource } from '../../lib/use-resource';
import { root } from './api';

type Slot = 'chat' | 'vision' | 'embedding';
type Observation = { days: number; scope: 'deployment';
  items: { kind: Slot; calls: number; latency_ms: number | null; tokens: number | null; available: boolean }[] };
const labels: Record<Slot, string> = { chat: '对话推理', vision: '视觉识别', embedding: '向量检索' };
export function ModelObservation({ api }: { api: Api }) {
  const { value, error } = useResource<Observation>(api, root + '/model-observation', 0, false, true);
  return <Card size="small" title="近七天模型服务观测（本部署）">
    {error ? <Alert type="error" message={error} showIcon /> : value?.items ? <Descriptions column={{ xs: 1, sm: 3 }}
      items={value.items.map((item) => ({
        key: item.kind, label: labels[item.kind], children: !item.available ? '观测暂未接入' : <div>
          <div>{item.calls} 次调用</div>
          <div>平均延迟 {item.latency_ms == null ? '—' : item.latency_ms + ' ms'}</div>
          <div>Token {item.tokens == null ? '—' : item.tokens.toLocaleString('zh-CN')}</div>
        </div>,
      }))} /> : <Spin />}
  </Card>;
}
