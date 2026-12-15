"use client";

import type { ReactNode } from "react";
import { HindsightBelief } from "../hindsight/HindsightBelief";
import { useDecisionDetail } from "../../lib/detail";
import { useDecisionVersions, useSelectedDecision, useSelectedVersion } from "../../lib/store";
import { isActive, useFilter, useView } from "../../lib/view";
import { BackLink } from "./navigation";
import { EvidencePanel } from "./EvidencePanel";
import { STATE_LABEL, TEAM_LABEL, versionState } from "./format";
import { PeoplePanel } from "./PeoplePanel";
import { ProvenancePanel } from "./ProvenancePanel";
import styles from "./panels.module.css";

/**
 * The right drawer: the selected decision's header, then evidence, people and the provenance
 * chain. Everything follows the store's selection; GET /decisions/{id} adds people and quotes.
 * `badge` is a slot above the title (the "new version available" badge).
 */
/** The drawer's confidence bar: gold, one of the few places gold may appear (DESIGN-BRIEF rule 2). */
function ConfidenceBar({ value }: { value: number }) {
  const pct = Math.round(value * 100);
  return (
    <span
      className="mt-[calc(var(--dv-s1)*1.5)] block h-s1 w-30 overflow-hidden rounded-full bg-line"
      role="meter"
      aria-label="confidence"
      aria-valuemin={0}
      aria-valuemax={100}
      aria-valuenow={pct}
      title={`confidence ${pct}%`}
    >
      <i className="block h-full rounded-full bg-gold" style={{ width: `${pct}%` }} />
    </span>
  );
}

export function DecisionDrawer({ badge }: { badge?: ReactNode }) {
  const decision = useSelectedDecision();
  const version = useSelectedVersion();
  const versions = useDecisionVersions(decision?.decision_id);
  const detail = useDecisionDetail(decision?.decision_id, decision?.current_version);
  const filter = useFilter();
  const toggle = useView((s) => s.toggleFilter);

  if (!decision || !version) {
    return (
      <div className={styles.drawer} data-testid="decision-drawer">
        {badge}
        <p className={styles.empty}>Select a decision in the graph to see its evidence, people and history.</p>
      </div>
    );
  }
  const state = versionState(decision, version);
  const owner = detail.detail?.people?.find((p) => p.involvement === "owner")?.name;
  return (
    <div className={styles.drawer} data-testid="decision-drawer" data-decision-id={decision.decision_id}>
      {badge}
      <BackLink />
      <div className={styles.tags}>
        <button
          type="button"
          className={`${styles.tag} ${styles.tagButton}`}
          style={{ color: `var(--dv-team-${decision.team})` }}
          aria-pressed={isActive(filter, { kind: "team", team: decision.team })}
          title={`Highlight ${TEAM_LABEL[decision.team]} decisions`}
          onClick={() => toggle({ kind: "team", team: decision.team })}
        >
          {TEAM_LABEL[decision.team]}
        </button>
        <span className={`${styles.tag} ${styles[`tag_${state}`]}`}>
          {STATE_LABEL[state]} · <span className={styles.num}>v{version.version}</span>
        </span>
      </div>
      <h2 className={`${styles.title} ${state === "withdrawn" ? styles.struck : ""}`}>{decision.title}</h2>
      <p className={styles.meta}>
        <span className={styles.num}>{decision.decision_id}</span> · {versions.length}{" "}
        {versions.length === 1 ? "version" : "versions"}
        {owner ? ` · owner ${owner}` : ""}
        {version.confidence != null ? " · confidence" : ""}
      </p>
      {version.confidence != null && <ConfidenceBar value={version.confidence} />}
      <p className={styles.versionText}>{version.text}</p>
      <EvidencePanel detail={detail} />
      <PeoplePanel detail={detail} />
      <ProvenancePanel detail={detail} />
      <HindsightBelief />
    </div>
  );
}
