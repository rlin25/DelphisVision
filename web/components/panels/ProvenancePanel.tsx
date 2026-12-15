"use client";

import { useMemo } from "react";
import type { DecisionVersion } from "../../lib/api/client";
import type { DetailState } from "../../lib/detail";
import {
  useDecisionVersions,
  useEvidence,
  useGraphStore,
  useSelectedDecision,
  useSelection,
} from "../../lib/store";
import { evidenceView, sourceRef, type EvidenceView, type HistoryEntry } from "./evidence";
import { shortDate, STATE_LABEL, versionState } from "./format";
import { useJump } from "./navigation";
import styles from "./panels.module.css";

/** "First recorded", "Changed from v3: …", "Withdrew v2": what a version changed from. */
function changedFrom(v: DecisionVersion, previous: DecisionVersion | undefined): string {
  if (v.kind === "created" || !previous) return v.kind === "withdrawn" ? "Withdrawn" : "First recorded";
  if (v.kind === "withdrawn") return `Withdrew v${previous.version}`;
  return `Changed from v${previous.version}: ${previous.text}`;
}

/** Hindsight's part of one link: gathering, unavailable, the reconciliation flag, its quotes. */
function LinkEvidence({ view, sourceQuote, speaker }: { view: EvidenceView; sourceQuote?: string | null; speaker: string }) {
  if (view.kind === "loading") return null;
  if (view.kind === "gathering") {
    return (
      <div className={styles.gathering} data-evidence="gathering" aria-busy="true">
        <div className={styles.skeleton} />
        <span className={styles.muted}>gathering evidence</span>
      </div>
    );
  }
  if (view.kind === "unavailable") {
    return (
      <span className={styles.meta} data-evidence="unavailable">
        evidence unavailable
      </span>
    );
  }
  // The version's own quote is already shown above; list what else the memory layer cites.
  const quotes = view.quotes.filter((q) => q.text && q.text !== sourceQuote);
  return (
    <div data-evidence="ready">
      {view.reconciled === false && (
        <p className={styles.flag} data-reconciliation="flag">
          ⚑ Not reconciled: Hindsight has not folded this version in
        </p>
      )}
      {quotes.length > 0 && (
        <ul className={styles.quotes}>
          {quotes.map((q, i) => (
            <li key={`${q.source_message_id ?? ""}:${i}`}>
              <q className={styles.quote}>{q.text}</q>
              <span className={styles.meta} title={q.source_message_id || undefined}>
                {speaker} · {sourceRef(q.source_message_id)}
              </span>
            </li>
          ))}
        </ul>
      )}
      {quotes.length === 0 && !sourceQuote && <span className={styles.meta}>No quotes recorded.</span>}
    </div>
  );
}

/**
 * The provenance chain (DESIGN-BRIEF rule 6): every version of the selected decision, newest first,
 * built from the Postgres versions in the store. Each link shows version, date, state, what it
 * changed from, its quote with speaker and source message, and the version's evidence from
 * GET /decisions/{id} or the live evidence events (gathering, unavailable, reconciliation flag).
 * Hindsight's observation history follows when there is one; supersedes edges close the panel.
 * Every version and related decision jumps to what it names: selects it, opens its details and
 * pans the graph there, with a "← Back to …" link in the drawer.
 */
export function ProvenancePanel({ detail }: { detail: DetailState }) {
  const decision = useSelectedDecision();
  const selection = useSelection();
  const versions = useDecisionVersions(decision?.decision_id);
  const live = useEvidence(decision?.decision_id);
  const edges = useGraphStore((s) => s.edges);
  const decisions = useGraphStore((s) => s.decisions);
  const jump = useJump();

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
  const people = detail.detail?.people ?? [];
  const nameOf = (id: string | null | undefined) =>
    people.find((p) => p.person_id === id)?.name ?? (detail.detail ? (id ?? "Unknown speaker") : "…");
  const chain = [...versions].reverse().map((v, i, all) => ({
    v,
    previous: all[i + 1],
    evidence: evidenceView(detail, live, v.version),
  }));
  const flagged = chain.filter((l) => l.evidence.kind === "ready" && l.evidence.reconciled === false);
  // Hindsight's observation as of the newest version whose evidence carries a history.
  const withHistory = chain.find((l) => l.evidence.kind === "ready" && l.evidence.history.length > 0);
  const history: HistoryEntry[] = withHistory?.evidence.kind === "ready" ? withHistory.evidence.history : [];

  return (
    <section className={styles.section} data-testid="provenance-panel" data-decision-id={decision.decision_id} aria-label="Provenance chain">
      <h3 className={styles.heading}>Provenance</h3>
      {flagged.length > 0 && (
        <p className={styles.flag} role="status" data-testid="reconciliation-flag">
          ⚑ Reconciliation flag: memory and records disagree on{" "}
          <span className={styles.num}>{flagged.map((l) => `v${l.v.version}`).join(", ")}</span>
        </p>
      )}
      <ol className={styles.chain}>
        {chain.map(({ v, previous, evidence }) => {
          const state = versionState(decision, v);
          const speaker = nameOf(v.author_id);
          return (
            <li key={v.version} className={`${styles.chainLink} ${styles[`chain_${state}`]}`} data-version={v.version}>
              <button
                type="button"
                className={styles.linkButton}
                aria-current={selection?.version === v.version ? "true" : undefined}
                onClick={() => jump(decision.decision_id, v.version)}
              >
                <span className={styles.chainHead}>
                  <span className={styles.num}>v{v.version}</span> · {shortDate(v.created_at)} · {STATE_LABEL[state]}
                </span>
                <span className={styles.chainText}>{v.text}</span>
              </button>
              <span className={styles.meta}>{changedFrom(v, previous)}</span>
              {v.source_quote && (
                <div className={styles.linkQuote}>
                  <q className={styles.quote}>{v.source_quote}</q>
                  <span className={styles.meta} title={v.source_message_id ?? undefined}>
                    {speaker} · {sourceRef(v.source_message_id)}
                  </span>
                </div>
              )}
              <LinkEvidence view={evidence} sourceQuote={v.source_quote} speaker={speaker} />
            </li>
          );
        })}
      </ol>
      {history.length > 0 && withHistory && (
        <div className={styles.hindsight} data-testid="hindsight-history">
          <h4 className={styles.subheading}>
            <span className={styles.hindsightLabel}>Hindsight</span> observation history · as of{" "}
            <span className={styles.num}>v{withHistory.v.version}</span>
          </h4>
          <ul className={styles.quotes}>
            {[...history].reverse().map((h, i) => (
              <li key={`${h.changed_at ?? ""}:${i}`}>
                <span className={styles.chainText}>{h.text}</span>
                {h.changed_at && <span className={styles.meta}> · {shortDate(h.changed_at)}</span>}
              </li>
            ))}
          </ul>
        </div>
      )}
      {links.length > 0 && (
        <ul className={styles.related}>
          {links.map((l) => (
            <li key={`${l.label}:${l.other}`}>
              <span className={styles.meta}>{l.label} </span>
              <button type="button" className={styles.inlineButton} onClick={() => jump(l.other)}>
                {decisions[l.other]?.title ?? l.other} <span className={styles.num}>({l.other})</span>
              </button>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
