"use client";
// The visitor's usage meter (DV-075 panel layout, DV-077 header layout and capacity states).
// Shape cues as well as color (DESIGN-BRIEF rule 4): ok = plain fill, near the cap = striped fill
// and ▲, at capacity = full fill in the withdrawn color and ■. Gold stays with ghosts (rule 2).
import { formatUsd, USAGE_LABEL, usageFraction } from "./format";
import { reopensIn, useUsageLoading, useVisitorUsage, type VisitorUsage } from "./usage";
import styles from "./health.module.css";

const GLYPH = { ok: "", near_cap: "▲", at_capacity: "■" } as const;

/** The short state label: "within budget", "near the cap", "at capacity", "demo at capacity". */
export function meterLabel(meter: VisitorUsage): string {
  return meter.capScope === "global" ? "demo at capacity" : USAGE_LABEL[meter.state];
}

/** One sentence with the numbers, for the header's tooltip and screen readers. */
export function meterDetail(meter: VisitorUsage, now = Date.now()): string {
  const { usage } = meter;
  if (!usage) return "Usage: nothing spent yet. The meter moves as the demo reads your messages.";
  const parts = [`${formatUsd(usage.used_usd)} of ${formatUsd(usage.limit_usd)} this visit`];
  if (meter.capScope === "global") parts.push(`the demo is at capacity for today; new messages open again ${reopensIn(meter.reopensAt, now)}`);
  else if (meter.capScope === "session") parts.push("this visit is at capacity; exploring and reviewing still work");
  else if (meter.state === "near_cap") parts.push("near the cap");
  if (meter.state !== "at_capacity" && usage.messages_remaining_estimate !== undefined) {
    parts.push(`about ${usage.messages_remaining_estimate} messages left`);
  }
  return `Usage: ${parts.join(", ")}.`;
}

function Track({ meter, className }: { meter: VisitorUsage; className: string }) {
  const pct = meter.usage ? Math.round(usageFraction(meter.usage) * 100) : 0;
  return (
    <span
      className={className}
      role="meter"
      aria-label="Session usage"
      aria-valuemin={0}
      aria-valuemax={100}
      aria-valuenow={pct}
      aria-valuetext={`${pct}%, ${meterLabel(meter)}`}
    >
      <span className={styles.fill} style={{ inlineSize: `${pct}%` }} />
    </span>
  );
}

/** The meter's layouts: `panel` inside the health panel, `header` in the header's usage-meter slot. */
export function UsageMeter({ meter, variant = "panel" }: { meter: VisitorUsage; variant?: "panel" | "header" }) {
  const { usage, state } = meter;
  if (variant === "header") {
    const pct = usage ? Math.round(usageFraction(usage) * 100) : 0;
    return (
      <span className={styles.chip} data-testid="usage-meter" data-state={state} title={meterDetail(meter)}>
        <span className={styles.chipLabel}>Usage</span>
        <Track meter={meter} className={`${styles.track} ${styles.chipTrack}`} />
        <span className={styles.num}>{pct}%</span>
        {state !== "ok" && (
          <span className={styles.chipState} data-testid="usage-meter-state">
            <span aria-hidden="true">{GLYPH[state]} </span>
            {meterLabel(meter)}
          </span>
        )}
      </span>
    );
  }
  if (!usage) {
    return (
      <div className={styles.meter} data-testid="health-usage">
        <span className={styles.muted}>Usage appears after your first message.</span>
      </div>
    );
  }
  return (
    <div className={styles.meter} data-testid="health-usage" data-state={state}>
      <div className={styles.meterHead}>
        <span>Your usage</span>
        <span className={styles.num}>
          {formatUsd(usage.used_usd)} of {formatUsd(usage.limit_usd)}
        </span>
      </div>
      <Track meter={meter} className={styles.track} />
      <div className={styles.meterFoot}>
        <span>{meterLabel(meter)}</span>
        {state !== "at_capacity" && usage.messages_remaining_estimate !== undefined && (
          <span className={styles.num}>about {usage.messages_remaining_estimate} messages left</span>
        )}
      </div>
      {meter.capScope === "global" && (
        <p className={styles.note}>
          The demo has reached today&apos;s budget for everyone. New messages open again {reopensIn(meter.reopensAt)}.
        </p>
      )}
      {meter.capScope === "session" && (
        <p className={styles.note}>This visit has used its budget. You can still explore and review.</p>
      )}
    </div>
  );
}

/** The header's meter (DV-077): loads GET /usage itself and follows usage.updated. */
export function HeaderUsageMeter() {
  useUsageLoading();
  return <UsageMeter meter={useVisitorUsage()} variant="header" />;
}
