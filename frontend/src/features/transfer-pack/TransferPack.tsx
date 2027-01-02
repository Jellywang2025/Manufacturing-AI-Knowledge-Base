import type { ProColumns } from '@ant-design/pro-components';
import { Alert, Button, Card, Checkbox, Descriptions, Result, Space, Spin, Tag, Upload } from 'antd';
import { useImperativeHandle, useState, type Ref } from 'react';
import ReactDiffViewer from 'react-diff-viewer-continued';
import { BusinessTable } from '../../components/BusinessTable';
import { WorkbenchDrawer, useDiscardChanges } from '../../components/WorkbenchDrawer';
import { ApiError, errorMessage, type Api } from '../../lib/api';
import { useOptionalSearch } from '../../lib/use-optional-search';
import { useMutation, useResource } from '../../lib/use-resource';
import { useWorkbenchLeaveGuard } from '../../lib/workbench-navigation';
import { AssetLedger } from '../rule-assets/AssetLedger';
import { root, sections, statuses, type Change, type Detail, type History, type Preview, type Receipt, type Section } from './api';
import { TransferConnectors } from './TransferConnectors';
import { TransferLocalReview } from './TransferLocalReview';

const sectionKeys = Object.keys(sections) as Section[];
const options = sectionKeys.map((value) => ({ value, label: sections[value] }));
const columns: ProColumns<Change>[] = [
  { title: '配置段', render: (_, row) => sections[row.section] },
  { title: '配置编号', dataIndex: 'code' },
  { title: '结果', render: (_, row) => row.action === 'conflict' ? <Tag color="red">已有配置冲突</Tag>
    : row.needs_local_review ? <Tag color="gold">待本地补齐</Tag> : <Tag color="blue">新增</Tag> },
];

async function download(api: Api, id: number) {
  const file = await api<Blob>(root + '/exports/' + id + '/download', {
    blob: { mediaType: 'application/json', errorMessage: '无法下载当前配置包，请重取导出记录' },
  });
  const url = URL.createObjectURL(file);
  const link = document.createElement('a');
  link.href = url;
  link.download = '脱敏迁厂配置包-' + id + '.json';
  document.body.append(link);
  link.click();
  link.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 30000);
}

export type TransferHandle = { requestLeave: (action: () => void, stay?: () => void) => void };

export function TransferPack({ api, workspaceId, ref }: { api: Api; workspaceId: number; ref?: Ref<TransferHandle> }) {
  const [params, setQuery, write] = useOptionalSearch();
  const [revision, setRevision] = useState(0);
  const [prepare, setPrepare] = useState(false);
  const [selection, setSelection] = useState<Section[]>(sectionKeys);
  const [file, setFile] = useState<File>();
  const [local, setStaged] = useState<Preview>();
  const [expired, setExpired] = useState(false);
  const [verified, setVerified] = useState(false);
  const [error, setError] = useState<string>();
  const [difference, setDifference] = useState<Change>();
  const exportAction = useMutation();
  const importAction = useMutation();
  const discard = useDiscardChanges();
  const previewKey = 'transfer.preview.' + workspaceId;
  const historyKey = 'transfer.record.' + workspaceId;
  const active = Number(params.get(historyKey));
  const resumeId = Number(params.get(previewKey));
  const resume = useResource<Preview>(api, !local && resumeId > 0 ? root + '/previews/' + resumeId : null, revision);
  const staged = local ?? resume.value;
  const history = useResource<Detail>(api, active > 0 ? root + '/history/' + active : null, revision);
  const previewDetails = useResource<Detail>(api, difference && staged
    ? root + '/history/' + staged.id : null, revision);
  const refresh = () => setRevision((current) => current + 1);

  function restore(id: number, record: boolean) {
    const next = new URLSearchParams(params);
    next.delete(previewKey);
    next.delete(historyKey);
    next.set(record ? historyKey : previewKey, String(id));
    write(next);
  }

  const unsaved = Boolean(file && !staged);
  function requestLeave(action: () => void, stay?: () => void) {
    if (importAction.pending) stay?.();
    else discard(unsaved, action, stay);
  }
  useWorkbenchLeaveGuard(unsaved || importAction.pending, requestLeave);
  useImperativeHandle(ref, () => ({ requestLeave }));

  function close() {
    requestLeave(() => {
      setPrepare(false); setStaged(undefined); setFile(undefined); setVerified(false); setExpired(false);
      setError(undefined); setDifference(undefined);
      setQuery(previewKey);
    });
  }

  async function exportFile() {
    await exportAction.run(async () => {
      const result = await api<Receipt>(root + '/exports', { method: 'POST', body: { sections: selection } });
      refresh();
      await download(api, result.id);
    }, '配置包已导出');
  }

  async function upload() {
    if (!file) return;
    setError(undefined);
    await importAction.run(async () => {
      const body = new FormData();
      body.append('file', file, file.name);
      const saved = await api<Preview>(root + '/previews', { method: 'POST', body });
      setStaged(saved);
      restore(saved.id, false);
      setExpired(false);
      setVerified(false);
      setDifference(undefined);
      refresh();
    }, '');
  }

  async function apply() {
    if (!staged || !verified || expired || staged.status !== 'preview') return;
    setError(undefined);
    await importAction.run(async () => {
      try {
        setStaged(await api<Preview>(root + '/previews/' + staged.id + '/apply', {
          method: 'POST', body: { version: staged.version },
        }));
        refresh();
      } catch (failure) {
        setError(errorMessage(failure));
        if (failure instanceof ApiError && [401, 403, 404, 409].includes(failure.status)) {
          setExpired(true);
          setVerified(false);
        }
        throw failure;
      }
    }, '');
  }

  const finished = staged?.status === 'applied' || staged?.status === 'unchanged';
  return <div className="page-stack">
    <Card size="small" title="导出当前工厂配置">
      <Space direction="vertical">
        <Checkbox.Group options={options} value={selection} onChange={setSelection} />
        <Space wrap>
          <Button type="primary" loading={exportAction.pending} disabled={!selection.length} onClick={() => void exportFile()}>下载脱敏配置包</Button>
          <Button onClick={() => { setQuery(historyKey); setPrepare(true); }}>导入到当前工厂</Button>
        </Space>
        {exportAction.result.error && <Alert type="error" showIcon message={exportAction.result.error} />}
        {exportAction.result.message && <Alert type="success" showIcon message={exportAction.result.message} />}
      </Space>
    </Card>
    <TransferLocalReview api={api} workspaceId={workspaceId} revision={revision} refresh={refresh} />
    <TransferConnectors api={api} workspaceId={workspaceId} revision={revision} refresh={refresh} />
    <Card size="small" title="迁厂历史">
      <AssetLedger<History> api={api} name="transfer-history" path={root + '/history'} workspaceId={workspaceId}
        revision={revision} refresh={refresh} statuses={Object.keys(statuses)} columns={[
          { title: '类型', render: (_, row) => <Button type="link" onClick={() => restore(row.id, true)}>
            {row.kind === 'export' ? '导出' : '导入'}配置
          </Button> },
          { title: '状态', render: (_, row) => <Tag>{statuses[row.status]}</Tag> },
          { title: '配置段', render: (_, row) => row.sections.map((key) => sections[key]).join('、') },
          { title: '更新时间', render: (_, row) => new Date(row.updated_at || row.created_at).toLocaleString('zh-CN') },
        ]} />
    </Card>
    {active > 0 && <WorkbenchDrawer title="迁厂详情" size="compare" onDismiss={() => setQuery(historyKey)}>
      {history.error ? <Alert type="error" showIcon message={history.error} /> : history.value ? <Space direction="vertical" style={{ width: '100%' }}>
        <Descriptions column={2} items={[
          { key: 'status', label: '状态', children: statuses[history.value.status] },
          { key: 'actor', label: '操作人编号', children: history.value.actor_id },
        ]} />
        {history.value.kind === 'export' && <Button loading={exportAction.pending} onClick={() => {
          void exportAction.run(() => download(api, active), '配置包已下载');
        }}>重新下载</Button>}
        {history.value.status === 'preview' && <Button type="primary" onClick={() => {
          setStaged(undefined); setVerified(false); setExpired(false); restore(active, false);
        }}>继续预览</Button>}
        {exportAction.result.error && <Alert type="error" message={exportAction.result.error} />}
        {history.value.diff.length > 0 && <DifferenceTable id="transfer-history-changes" rows={history.value.diff} />}
      </Space> : <Spin />}
    </WorkbenchDrawer>}
    {(prepare || resumeId > 0) && <WorkbenchDrawer title="导入到当前工厂" size="compare" onDismiss={close}>
      {finished ? <Result status="success" title={staged.status === 'applied' ? '配置已应用' : '配置一致'}
        subTitle={staged.changes.some((row) => row.needs_local_review)
          ? '待补项目已加入本地复核，补齐并完成核验后可关联目标配置。' : undefined}
        extra={<Button type="primary" onClick={close}>完成</Button>} /> : <Space direction="vertical" style={{ width: '100%' }}>
        <Upload accept=".json,application/json" maxCount={1} disabled={importAction.pending}
          onRemove={() => {
            setFile(undefined); setStaged(undefined); setError(undefined); setVerified(false);
            setExpired(false); setDifference(undefined);
            setQuery(previewKey);
          }}
          beforeUpload={(chosen) => {
            setPrepare(true); setFile(chosen); setStaged(undefined); setError(undefined); setVerified(false);
            setQuery(previewKey);
            setDifference(undefined); return false;
          }}>
          <Button>选择配置包</Button>
        </Upload>
        <Button type={staged ? 'default' : 'primary'} disabled={!file} loading={importAction.pending && !staged}
          onClick={() => void upload()}>{staged ? '重新预览' : '预览差异'}</Button>
        {(error || importAction.result.error) && <Alert type="error" showIcon message={error || importAction.result.error} />}
        {resume.error && <Alert type="error" showIcon message={resume.error} />}
        {staged?.status === 'expired' && <Alert type="warning" showIcon message="预览已过期，请重新上传并核对差异" />}
        {staged && <>
          <Alert type={staged.conflicts.length ? 'warning' : 'info'} showIcon
            message={staged.conflicts.length ? '目标厂已有同编号配置，请先核对冲突' : '已生成差异预览'}
            description={staged.changes.filter((row) => !row.needs_local_review).length + ' 项可应用 · '
              + staged.changes.filter((row) => row.needs_local_review).length + ' 项待本地补齐 · '
              + staged.conflicts.length + ' 项冲突'} />
          <BusinessTable<Change> id="transfer-preview" rowKey={(item) => item.section + ':' + item.code}
            rows={[...staged.conflicts, ...staged.changes]} columns={[...columns,
              { title: '字段', render: (_, row) => <Button type="link" onClick={() => setDifference(row)}>查看差异</Button> },
            ]} compact />
          {difference && (previewDetails.error ? <Alert type="error" showIcon message={previewDetails.error} />
            : previewDetails.value ? <Difference selected={difference} rows={previewDetails.value.diff} /> : <Spin />)}
          {!staged.conflicts.length && !expired && staged.status === 'preview' && <>
            <Checkbox checked={verified} onChange={(event) => setVerified(event.target.checked)}>我已核对目标工厂与配置差异</Checkbox>
            <Button type="primary" loading={importAction.pending} disabled={!verified} onClick={() => void apply()}>确认应用配置</Button>
          </>}
        </>}
      </Space>}
    </WorkbenchDrawer>}
  </div>;
}

function DifferenceTable({ id, rows }: { id: string; rows: Detail['diff'] }) {
  const [selected, setSelected] = useState<Change>();
  return <>
    <BusinessTable<Change> id={id} rowKey={(item) => item.section + ':' + item.code} rows={rows}
      compact columns={[...columns,
        { title: '字段', render: (_, row) => <Button type="link" onClick={() => setSelected(row)}>查看差异</Button> },
      ]} />
    {selected && <Difference selected={selected} rows={rows} />}
  </>;
}

function Difference({ selected, rows }: { selected: Change; rows: Detail['diff'] }) {
  const row = rows.find((item) => item.section === selected.section && item.code === selected.code);
  if (!row) return <Alert type="info" message="此配置项无可回读差异" />;
  return <Card title={sections[row.section] + ' · ' + row.code} size="small">
    <ReactDiffViewer oldValue={JSON.stringify(row.before ?? {}, null, 2)}
      newValue={JSON.stringify(row.after, null, 2)} splitView leftTitle="目标厂现有配置" rightTitle="包内配置" />
  </Card>;
}
