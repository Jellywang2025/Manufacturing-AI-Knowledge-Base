import dagre from '@dagrejs/dagre';
import { Background, Controls, ReactFlow, type Edge, type Node, type ReactFlowInstance, useNodesState } from '@xyflow/react';
import { Button, Space } from 'antd';
import { useEffect, useId, useMemo, useRef, useState } from 'react';
import type { GraphObject } from './types';
import '@xyflow/react/dist/style.css';
import './open.css';

const nodeWidth = 172;
const nodeHeight = 44;

function makeEdges(objects: GraphObject[]): Edge[] {
  const codes = new Set(objects.map((object) => object.code));
  return objects.flatMap((object) => object.relations.filter((relation) => codes.has(relation.target))
    .map((relation) => ({
      id: `${object.code}:${relation.code}`, source: object.code, target: relation.target, label: relation.name,
    })));
}

function arrange(nodes: Node[], edges: Edge[]): Node[] {
  const graph = new dagre.graphlib.Graph({ multigraph: true });
  graph.setGraph({ rankdir: 'LR', nodesep: 28, ranksep: 90 });
  graph.setDefaultEdgeLabel(() => ({}));
  nodes.forEach((node) => graph.setNode(node.id, { width: nodeWidth, height: nodeHeight }));
  edges.forEach((edge) => graph.setEdge(edge.source, edge.target, {}, edge.id));
  dagre.layout(graph);
  return nodes.map((node) => {
    const { x, y } = graph.node(node.id);
    return { ...node, position: { x: x - nodeWidth / 2, y: y - nodeHeight / 2 } };
  });
}

export function ObjectCanvas({ objects, onSelect }: { objects: GraphObject[]; onSelect: (code: string) => void }) {
  const id = useId();
  const instance = useRef<ReactFlowInstance | null>(null);
  const edges = useMemo(() => makeEdges(objects), [objects]);
  const initial = useMemo(() => objects.map((object, index): Node => ({
    id: object.code, data: { label: object.name }, position: { x: index % 4 * 215, y: Math.floor(index / 4) * 76 },
    style: { width: nodeWidth, height: nodeHeight },
  })), [objects]);
  const [nodes, setNodes, onNodesChange] = useNodesState(initial);
  const [revision, setRevision] = useState(0);
  const [rendered, setRendered] = useState(0);
  const [layoutPositions, setLayoutPositions] = useState('');
  useEffect(() => {
    setNodes((previous) => {
      const positions = new Map(previous.map((node) => [node.id, node.position]));
      return initial.map((node) => ({ ...node, position: positions.get(node.id) ?? node.position }));
    });
  }, [initial, setNodes]);
  useEffect(() => {
    if (!revision) return;
    let afterPaint = 0;
    const beforePaint = requestAnimationFrame(() => {
      afterPaint = requestAnimationFrame(() => setRendered(revision));
    });
    return () => { cancelAnimationFrame(beforePaint); cancelAnimationFrame(afterPaint); };
  }, [revision]);
  return <section aria-labelledby={id} className="ontology-graph">
    <div className="ontology-section-top">
      <h2 id={id}>业务对象关系</h2>
      <Space><Button onClick={() => { void instance.current?.fitView(); }}>适合窗口</Button>
        <Button type="primary" disabled={nodes.length === 0} onClick={() => {
          const arranged = arrange(nodes, edges);
          setLayoutPositions(JSON.stringify(Object.fromEntries(arranged.map(({ id, position }) => [id, position]))));
          setNodes(arranged);
          setRevision((value) => value + 1);
        }}>自动排布</Button></Space>
    </div>
    <div className="ontology-flow" data-layout-revision={rendered} data-layout-positions={layoutPositions} aria-label="业务对象关系画布">
      <ReactFlow nodes={nodes} edges={edges} onNodesChange={onNodesChange} onInit={(value) => { instance.current = value; }}
        onNodeDoubleClick={(_, node) => onSelect(node.id)} nodesConnectable={false} fitView minZoom={0.08}>
        <Background gap={20} /><Controls showInteractive={false} />
      </ReactFlow>
    </div>
  </section>;
}
