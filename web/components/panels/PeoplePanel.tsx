"use client";

import type { DetailState } from "../../lib/detail";
import { useSelectedDecision, useSelectedVersion } from "../../lib/store";
import { TEAM_LABEL } from "./format";
import styles from "./panels.module.css";

const INVOLVEMENT_LABEL = { owner: "Owner", author: "Author", stakeholder: "Stakeholder" } as const;

/** Who owns, wrote and has a stake in the selected decision (GET /decisions/{id} people). */
export function PeoplePanel({ detail }: { detail: DetailState }) {
  const decision = useSelectedDecision();
  const version = useSelectedVersion();
  if (!decision) return null;
  const people = detail.detail?.people ?? [];
  return (
    <section className={styles.section} data-testid="people-panel" data-decision-id={decision.decision_id} aria-label="People">
      <h3 className={styles.heading}>People</h3>
      {people.length === 0 ? (
        <p className={styles.muted}>
          {detail.status === "loading" ? "Loading people…" : detail.status === "error" ? "People unavailable." : "No one recorded."}
        </p>
      ) : (
        <ul className={styles.people}>
          {people.map((p) => (
            <li key={p.person_id} className={styles.person}>
              <span className={styles.personName}>
                {p.name}
                {version?.author_id === p.person_id && <span className={styles.meta}> · wrote v{version.version}</span>}
              </span>
              <span className={styles.meta}>
                {p.role}
                {p.involvement ? ` · ${INVOLVEMENT_LABEL[p.involvement]}` : ""}
              </span>
              {p.team && (
                <span className={styles.tag} style={{ color: `var(--dv-team-${p.team})` }}>
                  {TEAM_LABEL[p.team]}
                </span>
              )}
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
