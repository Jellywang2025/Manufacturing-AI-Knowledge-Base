import { useState } from 'react';
import { Button, Field, ResourceState } from '../../../components/Controls';
import type { Api } from '../../../lib/api';
import { useResource } from '../../../lib/use-resource';
import { phaseNames, riskNames, rulesPath, type GuideStep, type Risk } from '../../rule-assets/api';

type PublishedGuide = { asset_id: number; version: number; title: string; steps: GuideStep[] };

export function GuidePrompts({ api, insert }: { api: Api; insert: (text: string) => void }) {
  const [risk, setRisk] = useState<Risk | ''>('');
  const guides = useResource<PublishedGuide[]>(api, risk ? rulesPath + '/guides?object_type=' + risk : null, 0, false, true);
  return <details>
    <summary>按场景指导书提问</summary>
    <Field label="业务对象"><select value={risk} onChange={(event) => setRisk(event.target.value as Risk | '')}>
      <option value="">请选择</option>
      {Object.entries(riskNames).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
    </select></Field>
    {risk && <ResourceState state={guides}>{(items) => items.length === 0
      ? <p>该对象暂无已启用的指导书。</p>
      : items.map((guide) => <section key={guide.asset_id}>
        <h3>{guide.title} · 第 {guide.version} 版</h3>
        <ol>{guide.steps.map((step, i) => <li key={i}>
          <strong>{phaseNames[step.phase]} · {step.title}</strong>
          <p>{step.instruction}</p>
          <Button onClick={() => insert(step.skill_template)}>插入提问模板</Button>
        </li>)}</ol>
      </section>)}</ResourceState>}
  </details>;
}
