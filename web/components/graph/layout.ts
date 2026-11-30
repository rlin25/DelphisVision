// Graph layout: one node per decision version, chained left to right by time, in team lanes.
//
// ELK (layered, direction RIGHT) assigns every version to a column. Versions are partitioned
// into fixed time buckets, so a column never holds anything older than a column to its left,
// and chain edges push a later version of the same decision into a later column even inside
// one bucket. Rows inside each team lane are then packed so one decision's chain stays on
// one row. Cross-decision edges are drawn but do not influence the layout.
import ELK from "elkjs/lib/elk.bundled.js";
import type { ElkNode } from "elkjs/lib/elk-api";
import type { Decision, DecisionVersion, Edge, GraphSnapshot, Team } from "../../lib/api/client";

/** Layout geometry in flow units (React Flow scales these with zoom; not CSS sizes). */
export const GEOMETRY = {
  nodeWidth: 176,
  nodeHeight: 60,
  columnGap: 44,
  rowGap: 14,
  laneLabelWidth: 128,
  lanePadY: 18,
  laneGap: 10,
  axisHeight: 36,
} as const;

/** Days per time bucket (ELK partition). Six months of seed history gives about six columns. */
export const BUCKET_DAYS = 30;
const DAY_MS = 86_400_000;

/** Lane order, top to bottom (design/reference-mock.html). */
export const LANES: readonly Team[] = ["engineering", "product", "marketing", "finance"];

export type VersionState = "active" | "superseded" | "withdrawn";

export interface VersionNodeData extends Record<string, unknown> {
  decision: Decision;
  version: DecisionVersion;
  isCurrent: boolean;
  state: VersionState;
  /** Decision that replaced this one (a `supersedes` edge), shown on its current version. */
  replacedBy: string | null;
}

export interface LaneNodeData extends Record<string, unknown> {
  team: Team;
}

export interface AxisNodeData extends Record<string, unknown> {
  label: string;
}

export interface PositionedNode<T, K extends string> {
  id: string;
  type: K;
  x: number;
  y: number;
  width: number;
  height: number;
  data: T;
}

export type EdgeKind = "chain" | Edge["kind"];

export interface GraphEdgeModel {
  id: string;
  source: string;
  target: string;
  kind: EdgeKind;
}

export interface GraphLayout {
  versions: PositionedNode<VersionNodeData, "version">[];
  lanes: PositionedNode<LaneNodeData, "lane">[];
  axis: PositionedNode<AxisNodeData, "axis">[];
  edges: GraphEdgeModel[];
  width: number;
  height: number;
}

export const versionNodeId = (decisionId: string, version: number) => `${decisionId}@v${version}`;

function versionState(decision: Decision, isCurrent: boolean): VersionState {
  if (!isCurrent || decision.status === "superseded") return "superseded";
  return decision.status === "withdrawn" ? "withdrawn" : "active";
}

const shortDate = (ms: number) =>
  new Date(ms).toLocaleDateString("en-US", { month: "short", day: "numeric", timeZone: "UTC" });

const elk = new ELK();

export async function layoutGraph(snapshot: GraphSnapshot): Promise<GraphLayout> {
  const g = GEOMETRY;
  const decisions = new Map(snapshot.decisions.map((d) => [d.decision_id, d]));
  const chains = new Map<string, DecisionVersion[]>();
  for (const v of snapshot.versions) {
    if (!decisions.has(v.decision_id)) continue;
    const chain = chains.get(v.decision_id) ?? [];
    chain.push(v);
    chains.set(v.decision_id, chain);
  }
  for (const chain of chains.values()) chain.sort((a, b) => a.version - b.version);

  const time = (v: DecisionVersion) => Date.parse(v.created_at);
  const allTimes = snapshot.versions.map(time);
  const t0 = allTimes.length ? Math.min(...allTimes) : 0;
  const bucket = (v: DecisionVersion) => Math.floor((time(v) - t0) / (BUCKET_DAYS * DAY_MS));

  const replacedBy = new Map<string, string>();
  for (const e of snapshot.edges) if (e.kind === "supersedes") replacedBy.set(e.to, e.from);

  // 1. ELK: columns by time bucket, chains strictly left to right.
  const chainEdges: GraphEdgeModel[] = [];
  const elkNodes: ElkNode[] = [];
  for (const [id, chain] of chains) {
    chain.forEach((v, i) => {
      elkNodes.push({
        id: versionNodeId(id, v.version),
        width: g.nodeWidth,
        height: g.nodeHeight,
        layoutOptions: { "elk.partitioning.partition": String(bucket(v)) },
      });
      if (i > 0) {
        const prev = chain[i - 1];
        chainEdges.push({
          id: `chain:${id}:${prev.version}-${v.version}`,
          source: versionNodeId(id, prev.version),
          target: versionNodeId(id, v.version),
          kind: "chain",
        });
      }
    });
  }
  const laid = await elk.layout({
    id: "root",
    layoutOptions: {
      "elk.algorithm": "layered",
      "elk.direction": "RIGHT",
      "elk.partitioning.activate": "true",
      // Keep disconnected decisions in one layering so columns line up across the graph.
      "elk.separateConnectedComponents": "false",
      "elk.layered.spacing.nodeNodeBetweenLayers": String(g.columnGap),
      "elk.spacing.nodeNode": String(g.rowGap),
    },
    children: elkNodes,
    edges: chainEdges.map((e) => ({ id: e.id, sources: [e.source], targets: [e.target] })),
  });
  const elkPos = new Map((laid.children ?? []).map((n) => [n.id, { x: n.x ?? 0, y: n.y ?? 0 }]));

  // Column x positions, compacted so the leftmost column starts after the lane labels.
  const xs = [...new Set([...elkPos.values()].map((p) => p.x))].sort((a, b) => a - b);
  const columnX = new Map(xs.map((x, i) => [x, g.laneLabelWidth + i * (g.nodeWidth + g.columnGap)]));
  const width = g.laneLabelWidth + xs.length * (g.nodeWidth + g.columnGap) - g.columnGap;

  // 2. Lanes: pack each lane's chains into rows (first fit by start column, ELK order breaks ties).
  const versions: GraphLayout["versions"] = [];
  const lanes: GraphLayout["lanes"] = [];
  let y = g.axisHeight;
  for (const team of LANES) {
    const laneChains = [...chains.entries()]
      .filter(([id]) => decisions.get(id)?.team === team)
      .map(([id, chain]) => {
        const pos = chain.map((v) => elkPos.get(versionNodeId(id, v.version)) ?? { x: 0, y: 0 });
        return { id, chain, xs: pos.map((p) => columnX.get(p.x) ?? 0), order: pos[0].y };
      })
      .sort((a, b) => a.xs[0] - b.xs[0] || a.order - b.order);
    if (laneChains.length === 0) continue;

    const rowEnds: number[] = [];
    const laneTop = y;
    for (const c of laneChains) {
      const start = c.xs[0];
      let row = rowEnds.findIndex((end) => end + g.columnGap <= start);
      if (row === -1) row = rowEnds.push(0) - 1;
      rowEnds[row] = c.xs[c.xs.length - 1] + g.nodeWidth;
      const decision = decisions.get(c.id)!;
      c.chain.forEach((v, i) => {
        const isCurrent = i === c.chain.length - 1;
        versions.push({
          id: versionNodeId(c.id, v.version),
          type: "version",
          x: c.xs[i],
          y: laneTop + g.lanePadY + row * (g.nodeHeight + g.rowGap),
          width: g.nodeWidth,
          height: g.nodeHeight,
          data: {
            decision,
            version: v,
            isCurrent,
            state: versionState(decision, isCurrent),
            replacedBy: isCurrent ? (replacedBy.get(c.id) ?? null) : null,
          },
        });
      });
    }
    const height = 2 * g.lanePadY + rowEnds.length * (g.nodeHeight + g.rowGap) - g.rowGap;
    lanes.push({ id: `lane:${team}`, type: "lane", x: 0, y: laneTop, width, height, data: { team } });
    y += height + g.laneGap;
  }

  // 3. Time axis: one label per column, the date of the oldest version in it.
  const axis: GraphLayout["axis"] = xs.map((ex, i) => {
    const inColumn = [...elkPos.entries()].filter(([, p]) => p.x === ex).map(([id]) => id);
    const oldest = Math.min(
      ...versions.filter((n) => inColumn.includes(n.id)).map((n) => time(n.data.version)),
    );
    return {
      id: `axis:${i}`,
      type: "axis",
      x: columnX.get(ex) ?? 0,
      y: 0,
      width: g.nodeWidth,
      height: g.axisHeight,
      data: { label: shortDate(oldest) },
    };
  });

  // Cross-decision edges join the two lineages' current versions, drawn older to newer.
  const current = new Map(versions.filter((n) => n.data.isCurrent).map((n) => [n.data.decision.decision_id, n]));
  const crossEdges: GraphEdgeModel[] = [];
  for (const e of snapshot.edges) {
    const a = current.get(e.from);
    const b = current.get(e.to);
    if (!a || !b) continue;
    const [src, dst] = a.x <= b.x ? [a, b] : [b, a];
    crossEdges.push({ id: `${e.kind}:${e.from}-${e.to}`, source: src.id, target: dst.id, kind: e.kind });
  }

  return { versions, lanes, axis, edges: [...chainEdges, ...crossEdges], width, height: y - g.laneGap };
}
