import { useState } from 'react';
import { Button, Field } from '../../../components/ui';
import { batchLabel, bindingLabels, fileBatches, joinId, standardJoinPath, type Binding, type BusinessObject, type Draft, type Join, type Source } from './types';

export function BindingEditor({ object, binding, siblings, source, sources, addingDetail, editable,
  singlePathLabel, declared, onDeclaration, onBind, onChoose, onDetail, onCancelDetail, onSource,
  onFields, onRemove }: {
  object: BusinessObject; binding?: Binding; siblings: Binding[]; source?: Source; sources: Source[];
  addingDetail: boolean; editable: boolean; onBind: (table: string) => void;
  singlePathLabel?: string; declared: boolean; onDeclaration: (checked: boolean) => void;
  onChoose: (table: string) => void; onDetail: () => void; onSource: (batchId?: number) => void;
  onCancelDetail: () => void;
  onFields: (fields: Record<string, string>) => void; onRemove: () => void;
}) {
  return <section className="mapping-editor" aria-label="字段绑定">
    <div className="mapping-editor-heading">
      <h2>{object.name}</h2>
      {addingDetail ? <Button onClick={onCancelDetail}>取消添加从表</Button> :
        editable && object.supports_detail && siblings.some((item) => item.kind === 'main')
        && <Button onClick={onDetail}>添加从表</Button>}
    </div>
    {siblings.length > 0 && <div className="mapping-actions">
      {siblings.map((item) => <Button key={item.source.table_name}
        aria-pressed={!addingDetail && binding === item} onClick={() => onChoose(item.source.table_name)}>
        <span className={`mapping-tag mapping-tag-${item.kind}`}>{bindingLabels[item.kind]}</span>
        {item.source.table_name}
      </Button>)}
    </div>}
    {((!binding && editable) || addingDetail) && <Field label={addingDetail ? '绑定从表' : '绑定落仓表'}>
      <select value="" onChange={(event) => { if (event.target.value) onBind(event.target.value); }}>
        <option value="">选择已落仓的表</option>
        {sources.filter((item) => !siblings.some((sibling) => sibling.source.table_name === item.table_name))
          .map((item) => <option key={item.table_name}>{item.table_name}</option>)}
      </select>
    </Field>}
    {!addingDetail && binding && <>
      {!source && <p role="alert">当前工作空间找不到已绑定的表 {binding.source.table_name}。</p>}
      {source && <>
        <div className="mapping-editor-heading">
          <Field label="落仓来源">
            <select disabled={!editable} value={binding.source.batch_id ?? ''}
              onChange={(event) => onSource(event.target.value ? Number(event.target.value) : undefined)}>
              <option value="">整张落仓表</option>
              {fileBatches(source).map((batch) => <option key={batch.batch_id}
                value={batch.batch_id}>{batchLabel(batch)}</option>)}
              {binding.source.batch_id && !fileBatches(source)
                .some((batch) => batch.batch_id === binding.source.batch_id)
                && <option value={binding.source.batch_id}>已失效批次 {binding.source.batch_id}</option>}
            </select>
          </Field>
          {editable && <Button onClick={() => {
            const matching = (object.fields ?? []).filter((field) =>
              !binding.fields[field.code] && source.columns.includes(field.code));
            onFields({ ...binding.fields, ...Object.fromEntries(matching.map((field) => [field.code, field.code])) });
          }}>匹配同名列</Button>}
        </div>
        {singlePathLabel && <label>
          <input type="checkbox" disabled={!editable} checked={declared}
            onChange={(event) => onDeclaration(event.target.checked)} />
          该来源的记录均为{singlePathLabel}
        </label>}
        <div className="mapping-field-grid">
          {(object.fields ?? []).map((field) => {
            const selected = binding.fields[field.code] ?? '';
            return <Field key={field.code} label={field.name}>
              <select disabled={!editable} value={selected} onChange={(event) => {
                const next = { ...binding.fields };
                if (event.target.value) next[field.code] = event.target.value;
                else delete next[field.code];
                onFields(next);
              }}>
                <option value="">未绑定</option>
                {selected && !source.columns.includes(selected) && <option value={selected}>{selected}（列已缺失）</option>}
                {source.columns.map((column) => <option key={column}>{column}</option>)}
              </select>
            </Field>;
          })}
        </div>
      </>}
      {editable && <Button onClick={onRemove}>解除{bindingLabels[binding.kind]}绑定</Button>}
    </>}
  </section>;
}

const blankJoin: Join = { from_table: '', from_column: '', to_table: '', to_column: '', path: null };
const joinPathLabels = { framework: '框架合同', make_to_order: '按单生产', merged: '合并生产' };

export function JoinEditor({ draft, sources, editable, onSave, onRemove }: {
  draft: Draft; sources: Source[]; editable: boolean;
  onSave: (join: Join, replace?: string) => void; onRemove: (id: string) => void;
}) {
  const [form, setForm] = useState<Join>(blankJoin);
  const [editing, setEditing] = useState('');
  const tables = sources.filter((source) =>
    draft.bindings.some((binding) => binding.source.table_name === source.table_name));
  const canSubmit = Boolean(form.from_table && form.from_column && form.to_table && form.to_column);
  const sourcePath = form.path ?? standardJoinPath(form, draft.bindings);

  return <section className="mapping-editor" aria-label="对单键设置">
    <h2>对单键</h2>
    {editable && <form className="mapping-join-form" onSubmit={(event) => {
      event.preventDefault();
      if (!canSubmit) return;
      onSave(form, editing);
      setEditing('');
      setForm(blankJoin);
    }}>
      {(['from', 'to'] as const).map((side) => {
        const tableKey = `${side}_table` as const;
        const columnKey = `${side}_column` as const;
        const table = tables.find((item) => item.table_name === form[tableKey]);
        const label = side === 'from' ? '起点' : '匹配';
        return <div className="mapping-join-side" key={side}>
          <Field label={`${label}表`}>
            <select value={form[tableKey]} onChange={(event) =>
              setForm({ ...form, [tableKey]: event.target.value, [columnKey]: '', path: null })} required>
              <option value="">选择表</option>
              {tables.map((item) => <option key={item.table_name}>{item.table_name}</option>)}
            </select>
          </Field>
          <Field label={`${label}列`}>
            <select disabled={!table} value={form[columnKey]} onChange={(event) =>
              setForm({ ...form, [columnKey]: event.target.value, path: null })} required>
              <option value="">选择列</option>
              {table?.columns.map((column) => <option key={column}>{column}</option>)}
            </select>
          </Field>
        </div>;
      })}
      {sourcePath && <Field label="适用路径">
        <select value={form.path ?? ''} onChange={(event) =>
          setForm({ ...form, path: event.target.value ? sourcePath : null })}>
          <option value="">所有记录</option>
          <option value={sourcePath}>仅{joinPathLabels[sourcePath]}</option>
        </select>
      </Field>}
      <Button type="submit" disabled={!canSubmit}>{editing ? '保存对单键' : '添加对单键'}</Button>
      {editing && <Button onClick={() => { setEditing(''); setForm(blankJoin); }}>取消</Button>}
    </form>}
    <ul className="mapping-joins">
      {draft.joins.map((join) => <li key={joinId(join)}>
        <div>
          <span>{join.from_table}.{join.from_column} → {join.to_table}.{join.to_column}</span>
          {' '}<small className="mapping-tag">{join.path ? `仅${joinPathLabels[join.path]}` : '所有记录'}</small>
        </div>
        {editable && <div className="mapping-actions">
          <Button onClick={() => { setEditing(joinId(join)); setForm(join); }}>修改</Button>
          <Button onClick={() => { onRemove(joinId(join)); if (editing === joinId(join)) {
            setEditing(''); setForm(blankJoin);
          } }}>删除</Button>
        </div>}
      </li>)}
    </ul>
  </section>;
}
