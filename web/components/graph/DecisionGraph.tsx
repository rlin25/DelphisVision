"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ReactFlow, useReactFlow, useStore, type Edge as FlowEdge, type Node as FlowNode, type NodeMouseHandler } from "@xyflow/react";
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

/** A revision-sequence run on top of the graph (DV-069): the version it animates and the phase. */
export interface GraphSequence {
  decisionId: string;
  version: number;
  previousVersion: number | null;
  phase: string;
}

/** Adds the sequence's phase classes to the animated version, its predecessor and the chain edge. */
export function withSequence(flow: { nodes: FlowNode[]; edges: FlowEdge[] }, seq: GraphSequence | null) {
  if (!seq) return flow;
  const target = versionNodeId(seq.decisionId, seq.version);
  const prev = seq.previousVersion != null ? versionNodeId(seq.decisionId, seq.previousVersion) : null;
  const holding = seq.phase === "ghost";
  const nodes = flow.nodes.map((n) => {
    if (n.id === target) return { ...n, className: `dv-seq dv-seq--${seq.phase}` };
    if (holding && n.id === prev) return { ...n, className: "dv-seq-prev" };
    return n;
  });
  const edges = flow.edges.map((e) =>
    e.target === target && e.source === prev ? { ...e, className: `${e.className ?? ""} dv-seq-edge--${seq.phase}` } : e,
  );
  return { nodes, edges };
}

export interface GraphFocus extends GraphSelection {
  /** Grows with every request, so the same node can be focused again. */
  seq: number;
}

/** Duration of a token like `--dv-t-reroute` in ms (0 under prefers-reduced-motion). */
function tokenMs(name: string): number {
  if (typeof window === "undefined") return 0;
  const raw = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  const n = parseFloat(raw);
  return Number.isFinite(n) ? (raw.endsWith("ms") ? n : n * 1000) : 0;
}

/** Pans and zooms to the focused version once its node exists (layout runs async after events). */
function FocusView({ focus, nodes }: { focus: GraphFocus | null; nodes: FlowNode[] }) {
  const { fitView } = useReactFlow();
  const done = useRef(0);
  useEffect(() => {
    if (!focus || focus.seq <= done.current) return;
    const id = versionNodeId(focus.decisionId, focus.version);
    if (!nodes.some((n) => n.id === id)) return;
    done.current = focus.seq;
    void fitView({ nodes: [{ id }], duration: tokenMs("--dv-t-reroute"), maxZoom: 1, padding: 0.6 });
  }, [focus, nodes, fitView]);
  return null;
}

/**
 * Re-fits the whole graph when its pane changes size (a window resize, a phone rotating, the
 * header or banner changing height). `fitView` on <ReactFlow> only runs once, at first render, so
 * without this a resized window kept the old zoom and the graph spilled out of or floated in it.
 */
function FitOnResize() {
  const { fitView } = useReactFlow();
  const width = useStore((s) => s.width);
  const height = useStore((s) => s.height);
  const first = useRef(true);
  useEffect(() => {
    if (!width || !height) return;
    if (first.current) {
      first.current = false;
      return;
    }
    const frame = requestAnimationFrame(() => void fitView({ padding: 0.04 }));
    return () => cancelAnimationFrame(frame);
  }, [width, height, fitView]);
  return null;
}

/**
 * The decision graph: one node per version, version chains left to right, cross edges.
 * `selection` marks the selected version node; clicking a version node calls `onSelectVersion`;
 * a new `focus` moves the view to that version.
 */
export function DecisionGraph({
  snapshot,
  selection = null,
  onSelectVersion,
  focus = null,
  sequence = null,
}: {
  snapshot: GraphSnapshot;
  selection?: GraphSelection | null;
  focus?: GraphFocus | null;
  /** The revision sequence in progress, if any (DV-069). */
  sequence?: GraphSequence | null;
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
  const seqFlow = useMemo(() => (flow ? withSequence(flow, sequence) : null), [flow, sequence]);
  const nodes = useMemo(
    () => seqFlow?.nodes.map((n) => (n.type === "version" ? { ...n, selected: n.id === selectedId } : n)) ?? [],
    [seqFlow, selectedId],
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
        edges={seqFlow?.edges ?? flow.edges}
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
      >
        <FocusView focus={focus} nodes={nodes} />
        <FitOnResize />
      </ReactFlow>
    </div>
  );
}
