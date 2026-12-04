import {
  Background, Controls, Handle, Position, ReactFlow, useUpdateNodeInternals,
  type Connection, type Edge, type Node, type NodeProps,
} from '@xyflow/react';
import { Box, Database, FileSpreadsheet } from 'lucide-react';
import { useEffect, useRef, useState } from 'react';
import {
  batchLabel, bindingLabels, joinId,
  type BindingKind, type BusinessObject, type Draft, type Join, type Source,
} from './types';
import type { SourceColumns } from './use-source-columns';
import '@xyflow/react/dist/style.css';

type CanvasMode = 'binding' | 'join';
type Row = { code: string; label: string; missing?: boolean };
type CanvasCard = Node<{
  type: 'object' | 'source'; label: string; subtitle?: string; kind?: BindingKind;
  rows: Row[]; onSelect: () => void; selected: boolean; mode: CanvasMode;
  editable: boolean; canBind: boolean;
}, 'mappingCard'>;

const colors = { main: '#3d66bf', detail: '#548294', bridge: '#7450a4' };

function Card({ id, data }: NodeProps<CanvasCard>) {
  const { rows, type, mode, selected, editable } = data;
  const updateNode = useUpdateNodeInternals();
  const portIds = JSON.stringify(rows.map((row) => row.code));
  useEffect(() => { updateNode(id); }, [id, portIds, mode, updateNode]);
  const isObject = type === 'object';
  const Icon = isObject ? Box : data.subtitle ? FileSpreadsheet : Database;
  return <article className="mapping-card" data-selected={selected}>
    <button type="button" className="mapping-card-select nodrag" onClick={data.onSelect} aria-pressed={selected}>
      <Icon size={16} aria-hidden="true" />
      <span className="mapping-card-label">
        <span>{data.label}</span>
        {data.subtitle && <small title={data.subtitle}>{data.subtitle}</small>}
      </span>
      {data.kind && <span className={`mapping-tag mapping-tag-${data.kind}`}>{bindingLabels[data.kind]}</span>}
    </button>
    {mode === 'binding' && <Handle id="table" type={isObject ? 'source' : 'target'}
      isConnectable={editable && data.canBind} position={isObject ? Position.Right : Position.Left}
      aria-label={`${data.label}绑定表连接点`} style={{ top: 24 }} />}
    {rows.length > 0 && <ul className="mapping-port-list">
      {rows.map((row) => <li key={row.code} className="mapping-port">
        <span title={row.label} className={row.missing ? 'mapping-pending' : undefined}>{row.label}</span>
        <Handle id={`column:${row.code}`} type={isObject ? 'source' : 'target'}
          isConnectable={editable && data.canBind}
          position={isObject || mode === 'join' ? Position.Right : Position.Left}
          aria-label={`${data.label} ${row.label} ${isObject ? '字段' : '目标'}连接点`} />
        {mode === 'join' && <Handle id={`column:${row.code}`} type="source"
          isConnectable={editable && data.canBind} position={Position.Left}
          aria-label={`${data.label} ${row.label} 对单起点`} />}
      </li>)}
    </ul>}
  </article>;
}

const nodeTypes = { mappingCard: Card };
const objectId = (code: string) => `object:${code}`;
const sourceId = (table: string) => `table:${table}`;

function connectionJoin(connection: Connection | Edge): Join {
  return {
    from_table: connection.source.slice('table:'.length),
    from_column: connection.sourceHandle?.slice('column:'.length) ?? '',
    to_table: connection.target.slice('table:'.length),
    to_column: connection.targetHandle?.slice('column:'.length) ?? '',
  };
}

export default function MappingCanvas({ objects, sources, sourceColumns, draft, mode, editable, object, table, onObject,
  onTable, onBind, onField, onJoin, onRemoveJoin }: {
  objects: BusinessObject[]; sources: Source[]; sourceColumns: SourceColumns;
  draft: Draft; mode: CanvasMode; editable: boolean;
  object: string; table: string; onObject: (code: string) => void; onTable: (name: string) => void;
  onBind: (code: string, name: string) => void;
  onField: (code: string, name: string, field: string, column: string) => void;
  onJoin: (join: Join) => void; onRemoveJoin: (id: string) => void;
}) {
  const [openJoinTables, setOpenJoinTables] = useState<string[]>([]);
  const [selectedJoin, setSelectedJoin] = useState('');
  const graph = useRef<HTMLDivElement>(null);
  const [width, setWidth] = useState(760);
  useEffect(() => {
    const element = graph.current;
    if (!element) return;
    function resize() {
      if (element?.clientWidth) setWidth(element.clientWidth);
    }
    resize();
    const observer = new ResizeObserver(resize);
    observer.observe(element);
    return () => observer.disconnect();
  }, []);
  const compact = width < 710;
  const objectWidth = compact ? Math.max(112, Math.min(203, Math.floor(width * 0.36))) : 203;
  const sourceWidth = compact ? Math.max(120, Math.min(250, Math.floor(width * 0.43))) : 250;
  const sourceX = compact ? width - sourceWidth - 20 : 415;
  const nodes: CanvasCard[] = [];
  const bindings = draft.bindings;
  const boundTables = new Set(bindings.map((binding) => binding.source.table_name));
  const activeBinding = bindings.find((binding) => binding.object === object && binding.source.table_name === table);
  const activeColumns = activeBinding && sourceColumns.forBinding(activeBinding.source);
  const shownSources = mode === 'binding' ? sources : sources.filter((source) => boundTables.has(source.table_name));
  let y = 18;
  if (mode === 'binding') for (const item of objects) {
    const selected = item.code === object;
    const kind = item.kind === 'bridge' ? 'bridge' : undefined;
    const rows = selected ? (item.fields ?? []).map((field) => {
      const column = activeBinding?.fields[field.code];
      const missing = Boolean(column && activeColumns && !activeColumns.pending && !activeColumns.error
        && !activeColumns.columns.includes(column));
      return { code: field.code, label: missing ? `${field.name} · 列已缺失` : field.name, missing };
    }) : [];
    nodes.push({
      id: objectId(item.code), type: 'mappingCard', position: { x: compact ? 13 : 24, y },
      initialWidth: objectWidth, initialHeight: 46 + rows.length * 26,
      style: { width: objectWidth },
      data: {
        type: 'object', label: item.name, kind, rows, mode, editable, selected,
        canBind: item.kind !== 'bridge' || draft.enabled_paths.includes('merged'),
        onSelect: () => onObject(item.code),
      },
    });
    y += 62 + rows.length * 26;
  }
  y = 18;
  for (const source of shownSources) {
    const selected = mode === 'join' ? openJoinTables.includes(source.table_name) : table === source.table_name;
    const lookup = mode === 'join' ? sourceColumns.forJoin(source.table_name)
      : selected && activeColumns ? activeColumns : { columns: source.columns };
    const rows = selected ? lookup.columns.map((column) => ({ code: column, label: column })) : [];
    const batches = source.batches ?? source.excel_sources;
    const batch = selected && mode === 'binding' && activeBinding?.source.batch_id != null
      ? batches.find((entry) => entry.batch_id === activeBinding.source.batch_id) : undefined;
    const subtitle = batch ? batchLabel(batch) : batches[0]?.filename ?? batches[0]?.source_system;
    nodes.push({
      id: sourceId(source.table_name), type: 'mappingCard',
      position: { x: mode === 'binding' ? sourceX : Math.max(30, (width - sourceWidth) / 2), y },
      initialWidth: sourceWidth, initialHeight: 46 + rows.length * 26,
      style: { width: sourceWidth },
      data: {
        type: 'source', label: source.table_name, subtitle: subtitle ?? undefined,
        rows, mode, editable, selected, canBind: true,
        onSelect: () => {
          if (mode === 'binding') onTable(source.table_name);
          else setOpenJoinTables((current) => selected
            ? current.filter((item) => item !== source.table_name) : [...current, source.table_name]);
        },
      },
    });
    y += 68 + rows.length * 26;
  }

  const edges: Edge[] = mode === 'binding' ? bindings.flatMap((binding) => {
    const target = sourceId(binding.source.table_name);
    const source = objectId(binding.object);
    const marked = binding.object === object && binding.source.table_name === table;
    const style = {
      stroke: colors[binding.kind], strokeWidth: marked ? 2.5 : 1.7,
      strokeDasharray: binding.kind === 'detail' ? '6 4' : undefined,
    };
    return [
      { id: `${source}-${target}`, source, target, sourceHandle: 'table', targetHandle: 'table', style,
        label: bindingLabels[binding.kind], type: 'smoothstep' },
      ...(marked ? Object.entries(binding.fields).filter(([, column]) => activeColumns?.columns.includes(column))
        .map(([field, column]) => ({
          id: `${source}-${target}-${field}`, source, target,
          sourceHandle: `column:${field}`, targetHandle: `column:${column}`, style, type: 'smoothstep',
        })) : []),
    ];
  }) : draft.joins.filter((join) => openJoinTables.includes(join.from_table) && openJoinTables.includes(join.to_table)
    && (join.path ? sourceColumns.standardPaths(join).includes(join.path)
      : sourceColumns.forJoin(join.from_table).columns.includes(join.from_column)
        && sourceColumns.forJoin(join.to_table).columns.includes(join.to_column)))
    .map((join) => ({
      id: joinId(join), source: sourceId(join.from_table), target: sourceId(join.to_table),
      sourceHandle: `column:${join.from_column}`, targetHandle: `column:${join.to_column}`,
      type: 'smoothstep', style: { stroke: colors.bridge, strokeWidth: selectedJoin === joinId(join) ? 3.5 : 2 },
    }));

  function isValid(connection: Connection | Edge) {
    if (!editable || !connection.sourceHandle || !connection.targetHandle) return false;
    if (mode === 'join') {
      const join = connectionJoin(connection);
      const start = sourceColumns.forJoin(join.from_table);
      const end = sourceColumns.forJoin(join.to_table);
      const distinct = connection.source !== connection.target || connection.sourceHandle !== connection.targetHandle;
      return start.columns.includes(join.from_column) && end.columns.includes(join.to_column)
        && (sourceColumns.standardPaths(join).length > 0
          || (distinct && start.manualColumns.includes(join.from_column) && end.manualColumns.includes(join.to_column)));
    }
    if (connection.sourceHandle === 'table') return connection.targetHandle === 'table';
    return Boolean(activeColumns && connection.source === objectId(object) && connection.target === sourceId(table)
      && activeColumns.columns.includes(connection.targetHandle.slice('column:'.length)));
  }

  function connect(connection: Connection) {
    const { source, target, sourceHandle, targetHandle } = connection;
    if (!isValid(connection) || !sourceHandle || !targetHandle) return;
    const targetName = target.slice('table:'.length);
    if (mode === 'join') {
      onJoin(connectionJoin(connection));
    } else if (sourceHandle === 'table') {
      onBind(source.slice('object:'.length), targetName);
    } else {
      onField(object, table, sourceHandle.slice('column:'.length), targetHandle.slice('column:'.length));
    }
  }

  return <div ref={graph} className="mapping-graph" aria-label={mode === 'binding' ? '对象与表映射画布' : '对单键画布'}>
    <ReactFlow
      nodes={nodes} nodeTypes={nodeTypes} edges={edges} nodesDraggable={false} nodesConnectable={editable}
      edgesReconnectable={false} onConnect={connect} isValidConnection={isValid}
      deleteKeyCode={null} onEdgeClick={(_, edge) => { if (mode === 'join') setSelectedJoin(edge.id); }}
      panOnScroll zoomOnScroll={false} minZoom={0.3} maxZoom={1.5}
      ariaLabelConfig={{
        'controls.ariaLabel': '画布缩放', 'controls.zoomIn.ariaLabel': '放大',
        'controls.zoomOut.ariaLabel': '缩小', 'controls.fitView.ariaLabel': '查看全图',
      }}
      proOptions={{ hideAttribution: true }}
    >
      <Background gap={24} color="#cfd7e4" />
      <Controls position="bottom-right" showInteractive={false} />
    </ReactFlow>
    {mode === 'join' && editable && draft.joins.some((join) => joinId(join) === selectedJoin) &&
      <button type="button" className="button mapping-remove-edge" onClick={() => onRemoveJoin(selectedJoin)}>
        删除所选对单键
      </button>}
  </div>;
}
