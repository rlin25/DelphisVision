"use client";

import { useCallback, useEffect, useMemo, useState } from "react";
import { ReactFlow, type Edge as FlowEdge, type Node as FlowNode, type NodeMouseHandler } from "@xyflow/react";
import "@xyflow/react/dist/base.css";
import type { GraphSnapshot } from "../../lib/api/client";
import { layoutGraph, versionNodeId, type GraphLayout, type VersionNodeData } from "./layout";
import { nodeTypes } from "./nodes";

function toFlow(layout: GraphLayout): { nodes: FlowNode[]; edges: FlowEdge[] } {
  const background = [...layout.lanes, ...layout.axis].map((n) => ({
    id: n.id,
    type: n.type,
    position: { x: n.x, y: n.y },
    data: n.data,
    width: n.width,
    height: n.height,
    style: { width: n.width, height: n.height },
    zIndex: -1,
    selectable: false,
    draggable: false,
    focusable: false,
  }));
  const versions = [...layout.versions, ...layout.ghosts].map((n) => ({
    id: n.id,
    type: n.type,
    position: { x: n.x, y: n.y },
    data: n.data,
    width: n.width,
    height: n.height,
    style: { width: n.width, height: n.height },
    draggable: false,
  }));
  const edges = layout.edges.map((e) => ({
    id: e.id,
    source: e.source,
    target: e.target,
    type: e.kind === "chain" ? "straight" : "default",
    zIndex: e.kind === "ghost" ? 1 : 0,
    className: `dv-edge dv-edge--${e.kind}`,
    focusable: false,
    selectable: false,
  }));
  return { nodes: [...background, ...versions], edges };
}

export interface GraphSelection {
  decisionId: string;
  version: number;
}

/**
 * The decision graph: one node per version, version chains left to right, cross edges.
 * `selection` marks the selected version node; clicking a version node calls `onSelectVersion`.
 */
export function DecisionGraph({
  snapshot,
  selection = null,
  onSelectVersion,
}: {
  snapshot: GraphSnapshot;
  selection?: GraphSelection | null;
  onSelectVersion?: (decisionId: string, version: number) => void;
}) {
  const [flow, setFlow] = useState<{ nodes: FlowNode[]; edges: FlowEdge[] } | null>(null);

  useEffect(() => {
    let live = true;
    layoutGraph(snapshot).then((layout) => live && setFlow(toFlow(layout)));
    return () => {
      live = false;
    };
  }, [snapshot]);

  // Selection is applied on top of the laid-out nodes, so selecting never re-runs ELK.
  const selectedId = selection ? versionNodeId(selection.decisionId, selection.version) : null;
  const nodes = useMemo(
    () => flow?.nodes.map((n) => (n.type === "version" ? { ...n, selected: n.id === selectedId } : n)) ?? [],
    [flow, selectedId],
  );

  const onNodeClick = useCallback<NodeMouseHandler>(
    (_event, node) => {
      if (node.type !== "version" || !onSelectVersion) return;
      const data = node.data as VersionNodeData;
      onSelectVersion(data.decision.decision_id, data.version.version);
    },
    [onSelectVersion],
  );

  if (!flow) return <div className="dv-graph dv-graph--loading">Laying out the graph…</div>;
  return (
    <div className="dv-graph" data-testid="decision-graph">
      <ReactFlow
        nodes={nodes}
        edges={flow.edges}
        nodeTypes={nodeTypes}
        onNodeClick={onNodeClick}
        colorMode="dark"
        fitView
        fitViewOptions={{ padding: 0.04 }}
        minZoom={0.3}
        maxZoom={1.5}
        nodesDraggable={false}
        nodesConnectable={false}
        edgesFocusable={false}
        proOptions={{ hideAttribution: false }}
      />
    </div>
  );
}
