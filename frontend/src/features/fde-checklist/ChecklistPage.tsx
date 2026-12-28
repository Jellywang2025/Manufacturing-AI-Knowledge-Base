import { ChevronRight, MessageSquare, Paperclip, Plus } from 'lucide-react';
import { useId, useRef, useState } from 'react';
import { FormDrawer } from '../../components/WorkbenchDrawer';
import { Button, Feedback, Field } from '../../components/Controls';
import { useMutation } from '../../lib/use-resource';
import {
  fdePaths, type Checklist, type ChecklistItem, type ItemInput, type ItemStatus, type Stage, useFdeResource,
} from './api';
import { ProcessDrawer, type ProcessDrawerHandle } from './ProcessDrawer';
import { ConfirmDelete, FdeResourceState, NoWorkspace, Timestamp, ToolLink, toolLinks, type FdePageProps } from './shared';

type ItemEditor = { item?: ChecklistItem; stage: string };

export function ChecklistPage({ api, transfer, workspace }: FdePageProps) {
  return <div className="page-stack fde-page">
    <div className="page-heading"><h1>FDE 入企治理里程碑核对表</h1>{workspace && <p>{workspace.name}</p>}</div>
    {workspace ? <WorkspaceChecklist api={api} transfer={transfer} /> : <NoWorkspace />}
  </div>;
}

function WorkspaceChecklist({ api, transfer }: Omit<FdePageProps, 'workspace'>) {
  const [stageFilter, setStageFilter] = useState<string>();
  const [selected, setSelected] = useState<number>();
  const [editor, setEditor] = useState<ItemEditor>();
  const [deleting, setDeleting] = useState<ChecklistItem>();
  const [revision, setRevision] = useState(0);
  const drawerId = useId();
  const process = useRef<ProcessDrawerHandle>(null);
  const opener = useRef<{ itemId: number; button: HTMLButtonElement }>(null);
  const checklist = useFdeResource<Checklist>(api, fdePaths.checklist, revision);
  const changes = useMutation();

  function refresh() {
    setRevision((value) => value + 1);
  }

  function closeDrawer() {
    const trigger = opener.current?.itemId === selected ? opener.current?.button
      : document.getElementById(`${drawerId}-title-${selected}`);
    trigger?.focus();
    opener.current = null;
    setSelected(undefined);
  }

  function toggleDrawer(itemId: number, button: HTMLButtonElement) {
    leaveProcess(() => {
      if (itemId === selected) {
        closeDrawer();
      } else {
        opener.current = { itemId, button };
        setSelected(itemId);
      }
    });
  }

  function leaveProcess(action: () => void) {
    if (process.current) process.current.requestClose(action);
    else action();
  }

  async function saveItem(form: ItemInput, item?: ChecklistItem) {
    const path = item ? `${fdePaths.items}/${item.id}` : fdePaths.items;
    const saved = await api<ChecklistItem>(path, { method: item ? 'PATCH' : 'POST', body: form });
    setEditor(undefined);
    if (stageFilter) setStageFilter(saved.stage_code);
    setSelected(saved.id);
    refresh();
  }

  function setStatus(item: ChecklistItem, status: ItemStatus) {
    void changes.run(async () => {
      await api(`${fdePaths.items}/${item.id}`, { method: 'PATCH', body: { status } });
      refresh();
    }, { COMPLETED: '已标记完成', PENDING: '已恢复待办', SKIPPED: '已标记本厂跳过' }[status]);
  }

  async function deleteItem(item: ChecklistItem) {
    try {
      await api(`${fdePaths.items}/${item.id}`, { method: 'DELETE' });
      if (selected === item.id) setSelected(undefined);
      setDeleting(undefined);
    } finally {
      refresh();
    }
  }

  return <FdeResourceState data={checklist} retry={refresh}>{({ items, summary }) => {
    const selectedItem = items.find((item) => item.id === selected && (!stageFilter || item.stage_code === stageFilter));
    const stages = summary.stages.filter((stage) => !stageFilter || stage.stage_code === stageFilter);
    return <>
      <Overview summary={summary} stageFilter={stageFilter}
        onFilter={(stage) => leaveProcess(() => { closeDrawer(); setStageFilter(stage); })} />
      {!editor && !deleting && <Feedback {...changes.result} />}
      <div className={`fde-checklist-grid${selectedItem ? ' fde-with-drawer' : ''}`}>
        <section className="panel fde-checklist" aria-label="核对项清单">
          <div className="fde-list-heading">
            <h2>核对项清单</h2>
            <div className="fde-actions">
              {stageFilter && <Button onClick={() => setStageFilter(undefined)}>全部阶段</Button>}
              <Button className="fde-primary" disabled={changes.pending}
                onClick={() => leaveProcess(() => {
                  closeDrawer();
                  setEditor({ stage: stageFilter ?? summary.stages[0].stage_code });
                })}>
                <Plus size={16} aria-hidden="true" />新增核对项
              </Button>
            </div>
          </div>
          {stages.map((stage) => {
            const stageItems = items.filter((item) => item.stage_code === stage.stage_code);
            return <section className="fde-stage-group" key={stage.stage_code} aria-label={stage.stage_name}>
              <h3>{stage.stage_name}</h3>
              {stageItems.length ? <ul>{stageItems.map((item) =>
                <ItemRow key={item.id} item={item} selected={item.id === selected} pending={changes.pending}
                  drawerId={drawerId} onSelect={(button) => toggleDrawer(item.id, button)}
                  onStatus={(status) => setStatus(item, status)}
                  onEdit={() => leaveProcess(() => {
                    closeDrawer();
                    setEditor({ item, stage: item.stage_code });
                  })}
                  onDelete={() => selected === item.id
                    ? leaveProcess(() => { closeDrawer(); setDeleting(item); })
                    : setDeleting(item)} />,
              )}</ul> : <p className="muted fde-empty-stage">这个阶段还没有核对项。</p>}
            </section>;
          })}
        </section>
        {selectedItem && <ProcessDrawer key={selectedItem.id} ref={process} drawerId={drawerId} item={selectedItem}
          api={api} transfer={transfer} onClose={closeDrawer} onChange={refresh} />}
      </div>
      {editor && <EditItem editor={editor} stages={summary.stages}
        onClose={() => setEditor(undefined)} onSave={(form) => saveItem(form, editor.item)} />}
      {deleting && <ConfirmDelete title="删除核对项" onCancel={() => setDeleting(undefined)} onConfirm={() => deleteItem(deleting)}>
        确认删除「{deleting.title}」及其过程备注和附件？
      </ConfirmDelete>}
    </>;
  }}</FdeResourceState>;
}

const stageLabels = { done: '已完成', active: '进行中', waiting: '待开始' };

function Overview({ summary, stageFilter, onFilter }: {
  summary: Checklist['summary']; stageFilter?: string; onFilter: (code?: string) => void;
}) {
  const currentStage = summary.stages.find((stage) => stage.total > stage.completed + stage.skipped)?.stage_code;
  return <section className="panel fde-overview" aria-label="里程碑进度">
    <div className="fde-overview-heading">
      <div><h2>总体进度</h2><p className="muted tabular">已完成 {summary.completed} / {summary.total - summary.skipped} 项
        {summary.skipped > 0 && ` · 已跳过 ${summary.skipped} 项`}</p></div>
      <span className="fde-percent tabular">{summary.progress}%</span>
    </div>
    <progress className="fde-progress" max={100} value={summary.progress} aria-label="总体进度" />
    <div className="fde-stage-steps" role="group" aria-label="按阶段筛选">
      {summary.stages.map((stage, index) => {
        let state: keyof typeof stageLabels = 'waiting';
        if (stage.total > 0 && stage.total === stage.completed + stage.skipped) state = 'done';
        if (stage.stage_code === currentStage) state = 'active';
        return <button key={stage.stage_code} type="button" className={`fde-step fde-step-${state}`}
          aria-pressed={stageFilter === stage.stage_code}
          onClick={() => onFilter(stageFilter === stage.stage_code ? undefined : stage.stage_code)}>
          <span className="fde-step-index tabular">{String(index + 1).padStart(2, '0')}</span>
          <span className="fde-step-name">{stage.stage_name}</span>
          <span className="fde-step-state"><span aria-hidden="true" />{stageLabels[state]}</span>
        </button>;
      })}
    </div>
  </section>;
}

function ItemRow({ item, selected, pending, drawerId, onSelect, onStatus, onEdit, onDelete }: {
  item: ChecklistItem; selected: boolean; pending: boolean; drawerId: string;
  onSelect: (button: HTMLButtonElement) => void;
  onStatus: (status: ItemStatus) => void; onEdit: () => void; onDelete: () => void;
}) {
  const complete = item.status === 'COMPLETED';
  const canChange = !pending && !item.deletion_pending;
  return <li className={`fde-item${selected ? ' fde-item-selected' : ''}`}>
    <input type="checkbox" aria-label={`${complete ? '撤销完成' : '标记完成'} ${item.title}`}
      checked={complete} disabled={!canChange} onChange={() => onStatus(complete ? 'PENDING' : 'COMPLETED')} />
    <div className="fde-item-content">
      <button id={`${drawerId}-title-${item.id}`} type="button" className="fde-item-title" aria-expanded={selected}
        aria-controls={selected ? drawerId : undefined} onClick={(event) => onSelect(event.currentTarget)}>{item.title}</button>
      <ItemRecord item={item} />
      <div className="fde-item-tools">
        <ToolLink path={item.tool_path} />
        <button type="button" className="fde-record-open" aria-expanded={selected}
          aria-controls={selected ? drawerId : undefined}
          aria-label={`过程留痕 ${item.title}`} onClick={(event) => onSelect(event.currentTarget)}>
          <MessageSquare size={13} aria-hidden="true" /><span className="tabular">备注 {item.note_count}</span>
          <Paperclip size={13} aria-hidden="true" /><span className="tabular">附件 {item.attachment_count}</span>
          <ChevronRight size={14} aria-hidden="true" />
        </button>
      </div>
      <div className="fde-actions fde-item-actions">
        {item.deletion_pending ? <Button disabled={pending} onClick={onDelete}>重试删除</Button> : <>
          <Button disabled={!canChange} onClick={onEdit}>编辑</Button>
          <Button disabled={!canChange} onClick={() => onStatus(item.status === 'SKIPPED' ? 'PENDING' : 'SKIPPED')}>
            {item.status === 'SKIPPED' ? '恢复待办' : '本厂跳过'}
          </Button>
          <Button disabled={!canChange} onClick={onDelete}>删除</Button>
        </>}
      </div>
    </div>
  </li>;
}

function ItemRecord({ item }: { item: ChecklistItem }) {
  if (item.deletion_pending) return <div className="fde-meta fde-warn">待完成删除</div>;
  if (item.status === 'SKIPPED') return <div className="fde-meta fde-warn">本厂跳过</div>;
  if (item.status !== 'COMPLETED') return null;
  const actor = item.completed_by_name ?? (item.completed_by === null ? '' : `用户 ${item.completed_by}`);
  return <div className="fde-meta">
    <span className="quiet-status"><span />已完成{actor && ` · ${actor}`}</span>
    {item.completed_at && <Timestamp value={item.completed_at} />}
  </div>;
}

function EditItem({ editor, stages, onClose, onSave }: {
  editor: ItemEditor; stages: Stage[]; onClose: () => void; onSave: (form: ItemInput) => Promise<void>;
}) {
  const { pending, result, run } = useMutation();
  const [form, setForm] = useState<ItemInput>(() => ({
    stage_code: editor.stage, title: editor.item?.title ?? '', guide: editor.item?.guide ?? '',
    tool_path: editor.item?.tool_path ?? null, sort_order: editor.item?.sort_order ?? 100,
  }));
  return <FormDrawer title={editor.item ? '编辑核对项' : '新增核对项'} onDismiss={pending ? undefined : onClose}>
    <form className="form-stack" onSubmit={(event) => {
      event.preventDefault();
      if (!pending && form.title.trim()) void run(() => onSave({ ...form, title: form.title.trim() }), '');
    }}>
      <Field label="阶段"><select value={form.stage_code} required
        onChange={(event) => setForm({ ...form, stage_code: event.target.value })}>
        {stages.map((stage) => <option key={stage.stage_code} value={stage.stage_code}>{stage.stage_name}</option>)}
      </select></Field>
      <Field label="核对项标题"><input value={form.title} required maxLength={240}
        onChange={(event) => setForm({ ...form, title: event.target.value })} /></Field>
      <Field label="操作指引与沟通话术"><textarea value={form.guide} maxLength={16000} rows={4}
        onChange={(event) => setForm({ ...form, guide: event.target.value })} /></Field>
      <Field label="快捷工具"><select value={form.tool_path ?? ''}
        onChange={(event) => setForm({ ...form, tool_path: event.target.value || null })}>
        <option value="">无</option>
        {toolLinks.map((link) => <option key={link.path} value={link.path}>{link.label}</option>)}
      </select></Field>
      <Feedback error={result.error} />
      <div className="form-actions">
        <Button data-drawer-dismiss onClick={onClose} disabled={pending}>取消</Button>
        <Button type="submit" className="fde-primary" disabled={pending || !form.title.trim()}>保存核对项</Button>
      </div>
    </form>
  </FormDrawer>;
}
