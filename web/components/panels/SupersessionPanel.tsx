"use client";

import { useMemo } from "react";
import { useDecisionVersions, useGraphActions, useGraphStore, useSelectedDecision, useSelection } from "../../lib/store";
import { shortDate, STATE_LABEL, versionState } from "./format";
import styles from "./panels.module.css";

/**
 * The selected decision's supersession chain: its versions newest first, then the decisions it
 * supersedes or that supersede it. Every entry selects what it names.
 */
export function SupersessionPanel() {
  const decision = useSelectedDecision();
  const selection = useSelection();
  const versions = useDecisionVersions(decision?.decision_id);
  const edges = useGraphStore((s) => s.edges);
  const decisions = useGraphStore((s) => s.decisions);
  const { select } = useGraphActions();

  const links = useMemo(() => {
    if (!decision) return [];
    const id = decision.decision_id;
    return edges
      .filter((e) => e.kind === "supersedes" && (e.from === id || e.to === id))
      .map((e) => ({
        other: e.from === id ? e.to : e.from,
        label: e.from === id ? "Supersedes" : "Superseded by",
      }));
  }, [decision, edges]);

  if (!decision) return null;
  const newestFirst = [...versions].reverse();
  return (
    <section className={styles.section} data-testid="supersession-panel" data-decision-id={decision.decision_id} aria-label="Supersession chain">
      <h3 className={styles.heading}>Supersession chain</h3>
      <ol className={styles.chain}>
        {newestFirst.map((v, i) => {
          const state = versionState(decision, v);
          const previous = newestFirst[i + 1];
          const current = selection?.version === v.version;
          return (
            <li key={v.version} className={`${styles.chainLink} ${styles[`chain_${state}`]}`}>
              <button
                type="button"
                className={styles.linkButton}
                aria-current={current ? "true" : undefined}
                onClick={() => select(decision.decision_id, v.version)}
              >
                <span className={styles.chainHead}>
                  <span className={styles.num}>v{v.version}</span> · {shortDate(v.created_at)} · {STATE_LABEL[state]}
                </span>
                <span className={styles.chainText}>{v.text}</span>
                <span className={styles.meta}>
                  {v.kind === "created" ? "created" : previous ? `replaces v${previous.version}` : v.kind}
                </span>
              </button>
            </li>
          );
        })}
      </ol>
      {links.length > 0 && (
        <ul className={styles.related}>
          {links.map((l) => (
            <li key={`${l.label}:${l.other}`}>
              <span className={styles.meta}>{l.label} </span>
              <button type="button" className={styles.inlineButton} onClick={() => select(l.other)}>
                {decisions[l.other]?.title ?? l.other} <span className={styles.num}>({l.other})</span>
              </button>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
