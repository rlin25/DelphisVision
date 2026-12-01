"use client";

import { useHealth } from "../../lib/store";
import { COMPONENT_LABEL, formatAgo, formatLatency, LEVEL_LABEL } from "./format";
import { mergedLevel, useHealthPolling, useHealthState, type Level, type LiveComponent } from "./healthStore";
import { UsageMeter } from "./UsageMeter";
import { useVisitorUsage } from "./usage";
import styles from "./health.module.css";

/** A state with its shape cue (DESIGN-BRIEF rule 4): solid dot ok, half dot slow, hollow cross down. */
export function LevelMark({ level }: { level: Level | null }) {
  return (
    <span className={styles.level} data-level={level ?? "unknown"}>
      <span className={styles.mark} aria-hidden="true" />
      {level ? LEVEL_LABEL[level] : "not measured"}
    </span>
  );
}

function Row({ label, children, testId }: { label: string; children: React.ReactNode; testId: string }) {
  return (
    <div className={styles.row} data-testid={testId}>
      <dt className={styles.label}>{label}</dt>
      <dd className={styles.value}>{children}</dd>
    </div>
  );
}

/**
 * The in-app health panel (DV-075): queue depth, p95 latency, memory layer and model provider
 * states, Hindsight calls and recall latency, the last synthetic check (DV-076), and the visitor's
 * usage meter. Polls GET /health
 * every 15 s while mounted; `system.degraded` events win when they are newer than the poll.
 */
export function HealthPanel() {
  useHealthPolling();
  const health = useHealthState((s) => s);
  const live = useHealth() as Partial<Record<LiveComponent, Level>>;
  const meter = useVisitorUsage();
  const report = health.report;
  const queue = mergedLevel("queue", health, live);

  return (
    <section className={styles.panel} aria-label="System health" data-testid="health-panel">
      <header className={styles.head}>
        <h2 className={styles.title}>System health</h2>
        {report?.demo_state && (
          <span className={styles.demo} data-state={report.demo_state}>
            {report.demo_state === "live" ? "live" : "resting"}
          </span>
        )}
      </header>
      {health.unreachable && <p className={styles.note}>The API did not answer the last check.</p>}
      {!report && !health.unreachable && <p className={styles.muted}>Checking…</p>}
      <dl className={styles.list}>
        <Row label="Queue depth" testId="health-queue">
          <span className={styles.num}>{report?.queue_depth ?? "–"}</span>
          {queue && queue !== "ok" && <LevelMark level={queue} />}
        </Row>
        <Row label="p95 latency" testId="health-latency">
          <span className={styles.num}>
            {report?.p95_latency_ms !== undefined ? formatLatency(report.p95_latency_ms) : "no messages this hour"}
          </span>
        </Row>
        {(["memory_layer", "model_provider"] as const).map((c) => (
          <Row key={c} label={COMPONENT_LABEL[c]} testId={`health-${c.replace("_", "-")}`}>
            <LevelMark level={mergedLevel(c, health, live)} />
          </Row>
        ))}
        <Row label="Hindsight" testId="health-hindsight">
          <span className={styles.num}>
            {report?.hindsight_calls !== undefined ? `${report.hindsight_calls} calls this hour` : "–"}
            {report?.recall_p95_ms !== undefined && ` · recall p95 ${formatLatency(report.recall_p95_ms)}`}
          </span>
        </Row>
        <Row label="Synthetic check" testId="health-synthetic">
          {report?.last_synthetic_ok !== undefined ? (
            <>
              <LevelMark level={report.last_synthetic_ok ? "ok" : "down"} />
              {report.last_synthetic_check && (
                <span className={styles.num}> · {formatAgo(report.last_synthetic_check, health.polledAt)}</span>
              )}
            </>
          ) : (
            <span className={styles.muted}>not run yet</span>
          )}
        </Row>
        {report?.reconciliation_flags !== undefined && report.reconciliation_flags > 0 && (
          <Row label="Evidence flags" testId="health-flags">
            <span className={styles.num}>{report.reconciliation_flags}</span>
          </Row>
        )}
      </dl>
      <UsageMeter meter={meter} />
    </section>
  );
}
