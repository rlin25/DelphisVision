"use client";

import type { ReactNode } from "react";
import { useDecisionDetail } from "../../lib/detail";
import { useDecisionVersions, useSelectedDecision, useSelectedVersion } from "../../lib/store";
import { EvidencePanel } from "./EvidencePanel";
import { STATE_LABEL, TEAM_LABEL, versionState } from "./format";
import { PeoplePanel } from "./PeoplePanel";
import styles from "./panels.module.css";
import { SupersessionPanel } from "./SupersessionPanel";

/**
 * The right drawer: the selected decision's header, then evidence, people and the supersession
 * chain. Everything follows the store's selection; GET /decisions/{id} adds people and quotes.
 * `badge` is a slot above the title (the "new version available" badge).
 */
export function DecisionDrawer({ badge }: { badge?: ReactNode }) {
  const decision = useSelectedDecision();
  const version = useSelectedVersion();
  const versions = useDecisionVersions(decision?.decision_id);
  const detail = useDecisionDetail(decision?.decision_id, decision?.current_version);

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
      <div className={styles.tags}>
        <span className={styles.tag} style={{ color: `var(--dv-team-${decision.team})` }}>
          {TEAM_LABEL[decision.team]}
        </span>
        <span className={`${styles.tag} ${styles[`tag_${state}`]}`}>
          {STATE_LABEL[state]} · <span className={styles.num}>v{version.version}</span>
        </span>
      </div>
      <h2 className={`${styles.title} ${state === "withdrawn" ? styles.struck : ""}`}>{decision.title}</h2>
      <p className={styles.meta}>
        <span className={styles.num}>{decision.decision_id}</span> · {versions.length}{" "}
        {versions.length === 1 ? "version" : "versions"}
        {owner ? ` · owner ${owner}` : ""}
      </p>
      <p className={styles.versionText}>{version.text}</p>
      <EvidencePanel detail={detail} />
      <PeoplePanel detail={detail} />
      <SupersessionPanel />
    </div>
  );
}
