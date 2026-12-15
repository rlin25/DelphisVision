"use client";

import { Handle, Position, type Node, type NodeProps } from "@xyflow/react";
import type { CSSProperties } from "react";
import { isActive, useFilter, useView } from "../../lib/view";
import { matchLine } from "../hindsight/text";
import type { AxisNodeData, GhostNodeData, LaneNodeData, VersionNodeData } from "./layout";

export type VersionFlowNode = Node<VersionNodeData, "version">;
export type GhostFlowNode = Node<GhostNodeData, "ghost">;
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

const percent = (confidence: number) => `${Math.round(confidence * 100)}%`;

/** Confidence bar (DESIGN-BRIEF: on the active version, and on ghosts in gold). */
function ConfidenceBar({ value }: { value: number }) {
  const fill = { "--dv-conf-fill": percent(value) } as CSSProperties;
  return (
    <span className="dv-conf" role="meter" aria-valuemin={0} aria-valuemax={100} aria-valuenow={Math.round(value * 100)} aria-label="confidence">
      <i style={fill} />
    </span>
  );
}

/**
 * One decision version. Every state has a shape cue besides its color (DESIGN-BRIEF rule 4):
 * active = solid outline (+ confidence bar when known), superseded = thin outline, faded text and
 * a "replaced by" note, withdrawn = struck-through title and a "withdrawn" label.
 */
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
        {note && <span className="dv-node__note">· {note}</span>}
      </div>
      {state === "active" && version.confidence != null && <ConfidenceBar value={version.confidence} />}
      <Handle type="source" position={Position.Right} className="dv-handle" isConnectable={false} />
    </div>
  );
}

const GHOST_NOTE: Record<GhostNodeData["ghost"]["kind"], string> = {
  revision: "proposed revision",
  cancellation: "proposed withdrawal",
  new_decision: "proposed decision",
};

/**
 * A pending ghost: dashed gold outline, translucent fill, slow breathing pulse (none under
 * reduced motion), a "v4 ?" badge and a gold confidence bar. A cancellation also strikes its
 * title with a dashed line; competing ghosts carry a "competing 1 of 2" marker. Once the adversary
 * has challenged the proposal (DV-070) the meta line says so and the tooltip carries the challenge.
 * Below the meta line, how Hindsight found the target (DV-078, neutral, never gold).
 */
export function GhostNode({ data }: NodeProps<GhostFlowNode>) {
  const { ghost, title, proposedVersion, competing, targetVersions } = data;
  const note = GHOST_NOTE[ghost.kind];
  const target = ghost.target_decision_id ? ` of ${ghost.target_decision_id} v${ghost.base_version}` : "";
  const rivals = competing ? `, competing with ${competing.with.length} other proposal${competing.with.length > 1 ? "s" : ""}` : "";
  const challenge = ghost.adversary_challenge ?? null;
  const why = matchLine(ghost, targetVersions ?? 0);
  const classes = ["dv-node", "dv-ghost", `dv-ghost--${ghost.kind}`, competing ? "dv-ghost--competing" : ""];
  return (
    <div
      className={classes.join(" ").trim()}
      title={`${note}${target}: ${ghost.proposed_text} (confidence ${percent(ghost.confidence)})${why ? `\n${why}` : ""}${challenge ? `\nChallenge: ${challenge}` : ""}`}
      aria-label={`${title}, ${note}${target}, version ${proposedVersion} pending${rivals}${why ? `, ${why}` : ""}${challenge ? `, challenged: ${challenge}` : ""}`}
    >
      <Handle type="target" position={Position.Left} className="dv-handle" isConnectable={false} />
      <div className="dv-node__title">{title}</div>
      <div className="dv-node__meta">
        <span className="dv-node__ver dv-ghost__ver">v{proposedVersion} ?</span>
        <span>· {competing ? "competing" : note.replace("proposed ", "")}</span>
        {challenge && <span className="dv-ghost__challenged">· challenged</span>}
      </div>
      {why && (
        <div className="dv-ghost__why" data-testid="ghost-match-line">
          {why}
        </div>
      )}
      {competing && (
        <span className="dv-ghost__compete" aria-hidden="true">
          ⇄ {competing.index}/{competing.total}
        </span>
      )}
      <ConfidenceBar value={ghost.confidence} />
    </div>
  );
}

/** A team lane band behind the version nodes, labeled at the left. */
export function LaneNode({ data }: NodeProps<LaneFlowNode>) {
  const filter = useFilter();
  const toggle = useView((s) => s.toggleFilter);
  const team = { kind: "team", team: data.team } as const;
  const on = isActive(filter, team);
  return (
    <div className="dv-lane" style={{ "--dv-lane-color": `var(--dv-team-${data.team})` } as CSSProperties}>
      <button
        type="button"
        className="dv-lane__label nodrag nopan"
        aria-pressed={on}
        title={on ? "Clear the highlight" : `Highlight ${TEAM_LABEL[data.team]} decisions`}
        onClick={() => toggle(team)}
      >
        {TEAM_LABEL[data.team]}
      </button>
    </div>
  );
}

/** Time axis label above a column. */
export function AxisNode({ data }: NodeProps<AxisFlowNode>) {
  return <div className={data.proposed ? "dv-axis dv-axis--proposed" : "dv-axis"}>{data.label}</div>;
}

export const nodeTypes = { version: VersionNode, ghost: GhostNode, lane: LaneNode, axis: AxisNode };
