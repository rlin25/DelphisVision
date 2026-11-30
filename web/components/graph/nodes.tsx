"use client";

import { Handle, Position, type Node, type NodeProps } from "@xyflow/react";
import type { AxisNodeData, LaneNodeData, VersionNodeData } from "./layout";

export type VersionFlowNode = Node<VersionNodeData, "version">;
export type LaneFlowNode = Node<LaneNodeData, "lane">;
export type AxisFlowNode = Node<AxisNodeData, "axis">;

const TEAM_LABEL: Record<LaneNodeData["team"], string> = {
  engineering: "Engineering",
  product: "Product",
  marketing: "Marketing",
  finance: "Finance",
};

const shortDate = (iso: string) =>
  new Date(iso).toLocaleDateString("en-US", { month: "short", day: "numeric", timeZone: "UTC" });

/** One decision version. Minimal state cues here; full node styling is DV-061. */
export function VersionNode({ data }: NodeProps<VersionFlowNode>) {
  const { decision, version, state, replacedBy } = data;
  const note =
    state === "withdrawn"
      ? "withdrawn"
      : replacedBy
        ? `replaced by ${replacedBy}`
        : state === "active"
          ? "active"
          : null;
  return (
    <div
      className={`dv-node dv-node--${state}`}
      title={`${decision.title} (${decision.decision_id} v${version.version}): ${version.text}`}
      aria-label={`${decision.title}, version ${version.version}, ${state}`}
    >
      <Handle type="target" position={Position.Left} className="dv-handle" isConnectable={false} />
      <div className="dv-node__title">{decision.title}</div>
      <div className="dv-node__meta">
        <span className="dv-node__ver">v{version.version}</span>
        {/* A "replaced by" note takes the date's place so it fits the card. */}
        {!replacedBy && <span>{shortDate(version.created_at)}</span>}
        {note && <span>· {note}</span>}
      </div>
      <Handle type="source" position={Position.Right} className="dv-handle" isConnectable={false} />
    </div>
  );
}

/** A team lane band behind the version nodes, labeled at the left. */
export function LaneNode({ data }: NodeProps<LaneFlowNode>) {
  return (
    <div className="dv-lane">
      <span className="dv-lane__label">{TEAM_LABEL[data.team]}</span>
    </div>
  );
}

/** Time axis label above a column. */
export function AxisNode({ data }: NodeProps<AxisFlowNode>) {
  return <div className="dv-axis">{data.label}</div>;
}

export const nodeTypes = { version: VersionNode, lane: LaneNode, axis: AxisNode };
