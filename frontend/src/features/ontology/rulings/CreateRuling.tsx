import { useState } from 'react';
import { Button, Feedback, Field, Panel, ResourceState } from '../../../components/Controls';
import type { Api } from '../../../lib/api';
import { useMutation, useResource } from '../../../lib/use-resource';
import { rulingsPath, timeLabel, type Card, type CreationOptions } from './types';

export function CreateRuling({ api, onCancel, onCreated }: {
  api: Api; onCancel: () => void; onCreated: (card: Card) => void;
}) {
  const [revision, setRevision] = useState(0);
  const options = useResource<CreationOptions>(api, `${rulingsPath}/creation-options`, revision);
  const mutation = useMutation();

  return <Panel title="新建裁决卡">
    <ResourceState state={options}>{({ owners, departments, sources }) => {
      const ready = owners.length > 0 && departments.length >= 2 && sources.length > 0;
      return <form className="form-stack" onSubmit={(event) => {
        event.preventDefault();
        const fields = new FormData(event.currentTarget);
        const source = sources.find((item) => item.batch_id === Number(fields.get('source')));
        if (!source) return;
        void mutation.run(async () => {
          const card = await api<Card>(rulingsPath, {
            method: 'POST',
            body: {
              name: fields.get('name'), metric_code: 'delivered_quantity',
              owner_user_id: Number(fields.get('owner')),
              mapping_version_id: source.mapping_version_id, batch_id: source.batch_id,
              positions: [
                { department_id: Number(fields.get('shipping')), method: 'shipped_quantity' },
                { department_id: Number(fields.get('signing')), method: 'signed_quantity' },
              ],
            },
          });
          onCreated(card);
        }, '裁决卡已创建');
      }}>
        <div className="ruling-fields">
          <Field label="指标名称"><input name="name" required maxLength={120} defaultValue="客户交付数量" /></Field>
          <Field label="数据所有者">
            <select name="owner" required defaultValue="">
              <option value="" disabled>请选择数据所有者</option>
              {owners.map((owner) => <option key={owner.user_id} value={owner.user_id}>{owner.username}</option>)}
            </select>
          </Field>
          <Field label="落仓来源" hint={sources.length ? '按当前生效的对象与表映射选择单个台账批次。' : undefined}>
            <select name="source" required defaultValue="">
              <option value="" disabled>请选择落仓来源</option>
              {sources.map((source) => <option key={source.batch_id} value={source.batch_id}>
                {[`批次 ${source.batch_id}`, source.filename, source.sheet_name, source.source_system,
                  timeLabel(source.created_at)].filter(Boolean).join(' · ')}
              </option>)}
            </select>
          </Field>
          <DepartmentField label="主张按发货算的部门" name="shipping" departments={departments} />
          <DepartmentField label="主张按签收算的部门" name="signing" departments={departments} />
        </div>
        {!owners.length && <p className="muted">本企业尚无具备确认权限的数据所有者。</p>}
        {departments.length < 2 && <p className="muted">请先在组织与权限中登记参与裁决的两个部门。</p>}
        {!sources.length && <p className="muted">请先落仓发货与签收台账，并生效对应的字段映射。</p>}
        <Feedback {...mutation.result} />
        <div className="form-actions">
          <Button onClick={onCancel} disabled={mutation.pending}>取消</Button>
          <Button onClick={() => setRevision(revision + 1)} disabled={mutation.pending}>刷新选项</Button>
          <Button type="submit" variant="primary" disabled={!ready || mutation.pending}>创建裁决卡</Button>
        </div>
      </form>;
    }}</ResourceState>
    {options.value === undefined && <div className="form-actions">
      <Button onClick={onCancel}>取消</Button>
      {options.error && <Button onClick={() => setRevision(revision + 1)}>重试</Button>}
    </div>}
  </Panel>;
}

function DepartmentField({ label, name, departments }: {
  label: string; name: string; departments: CreationOptions['departments'];
}) {
  return <Field label={label}>
    <select name={name} required defaultValue="">
      <option value="" disabled>请选择部门</option>
      {departments.map((dept) => <option key={dept.id} value={dept.id}>{dept.name}</option>)}
    </select>
  </Field>;
}
