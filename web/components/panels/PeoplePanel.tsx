"use client";

import type { DetailState } from "../../lib/detail";
import { useSelectedDecision, useSelectedVersion } from "../../lib/store";
import { isActive, useFilter, useView } from "../../lib/view";
import styles from "./panels.module.css";
import { TeamTag } from "./TeamTag";

const INVOLVEMENT_LABEL = { owner: "Owner", author: "Author", stakeholder: "Stakeholder" } as const;

/**
 * Who owns, wrote and has a stake in the selected decision (GET /decisions/{id} people). A name
 * highlights that person's decisions in the graph; their role (Owner, Author, Stakeholder) only the
 * decisions where they hold that role.
 */
export function PeoplePanel({ detail }: { detail: DetailState }) {
  const decision = useSelectedDecision();
  const version = useSelectedVersion();
  const filter = useFilter();
  const toggle = useView((s) => s.toggleFilter);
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
                <button
                  type="button"
                  className={styles.filterButton}
                  aria-pressed={isActive(filter, { kind: "person", personId: p.person_id })}
                  title={`Highlight ${p.name}'s decisions`}
                  onClick={() => toggle({ kind: "person", personId: p.person_id })}
                >
                  {p.name}
                </button>
                {version?.author_id === p.person_id && <span className={styles.meta}> · wrote v{version.version}</span>}
              </span>
              <span className={styles.meta}>
                {p.role}
                {p.involvement && (
                  <>
                    {" · "}
                    <button
                      type="button"
                      className={`${styles.filterButton} ${styles.roleButton}`}
                      aria-pressed={isActive(filter, { kind: "person", personId: p.person_id, role: p.involvement })}
                      title={`Highlight the decisions where ${p.name} is ${INVOLVEMENT_LABEL[p.involvement].toLowerCase()}`}
                      onClick={() => toggle({ kind: "person", personId: p.person_id, role: p.involvement })}
                    >
                      {INVOLVEMENT_LABEL[p.involvement]}
                    </button>
                  </>
                )}
              </span>
              {p.team && (
                <TeamTag team={p.team} />
              )}
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
