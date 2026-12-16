"use client";

import { useState, type CSSProperties } from "react";
import { isActive, PEOPLE, personById, STATES, TEAMS, useFilter, useView, type Filter, type Person } from "../../lib/view";
import { useFilterUrlSync } from "../../lib/view/url";
import { STATE_LABEL, TEAM_LABEL } from "../panels/format";

/** The chip's dot and active outline: a team color, a state color, or neutral. */
const chipColor = (color: string): CSSProperties => ({ "--dv-chip": color }) as CSSProperties;
const teamColor = (team: Person["team"]) => (team ? `var(--dv-team-${team})` : "var(--dv-text-2)");

/** What the active filter is called ("Product", "Elena Rossi", "Elena Rossi as owner", "Active versions"). */
export function filterLabel(filter: Filter): string {
  if (filter.kind === "team") return TEAM_LABEL[filter.team];
  if (filter.kind === "state") return `${STATE_LABEL[filter.state]} versions`;
  const name = personById(filter.personId)?.name ?? filter.personId;
  return filter.role ? `${name} as ${filter.role}` : name;
}

function Chip({
  filter,
  label,
  fullName,
  title,
  color,
}: {
  filter: Filter;
  label: string;
  /** The accessible name when `label` is shortened (a first name in the desktop row). */
  fullName?: string;
  title?: string;
  /** A CSS color for the dot and active outline. */
  color: string;
}) {
  const current = useFilter();
  const toggle = useView((s) => s.toggleFilter);
  const on = isActive(current, filter);
  return (
    <button
      type="button"
      aria-pressed={on}
      aria-label={fullName}
      title={title}
      style={chipColor(color)}
      className={`shrink-0 rounded-full border px-s3 py-s1 text-xs whitespace-nowrap transition-colors ${
        on
          ? "border-[var(--dv-chip)] bg-surface-2 text-text"
          : "border-line-soft text-text-2 hover:border-line hover:text-text"
      }`}
      onClick={() => toggle(filter)}
    >
      <span aria-hidden="true" className="mr-s1 inline-block size-s2 rounded-full bg-[var(--dv-chip)]" />
      {label}
    </button>
  );
}

function Chips({ wrap }: { wrap?: boolean }) {
  return (
    <>
      <div role="group" aria-label="Teams" className={wrap ? "flex flex-wrap gap-s2" : "contents"}>
        {TEAMS.map((team) => (
          <Chip key={team} filter={{ kind: "team", team }} label={TEAM_LABEL[team]} color={teamColor(team)} />
        ))}
      </div>
      <span aria-hidden="true" className={wrap ? "hidden" : "mx-s1 h-s5 w-px shrink-0 bg-line"} />
      <div role="group" aria-label="People" className={wrap ? "flex flex-wrap gap-s2" : "contents"}>
        {PEOPLE.map((p) => (
          <Chip
            key={p.person_id}
            filter={{ kind: "person", personId: p.person_id }}
            // The desktop row fits beside the graph with first names; the sheet has room for both.
            label={wrap ? p.name : p.name.split(" ")[0]}
            fullName={wrap ? undefined : p.name}
            title={`${p.name}, ${p.role}`}
            color={teamColor(p.team)}
          />
        ))}
      </div>
      <span aria-hidden="true" className={wrap ? "hidden" : "mx-s1 h-s5 w-px shrink-0 bg-line"} />
      <div role="group" aria-label="Status" className={wrap ? "flex flex-wrap gap-s2" : "contents"}>
        {STATES.map((state) => (
          <Chip
            key={state}
            filter={{ kind: "state", state }}
            label={STATE_LABEL[state]}
            title={`Every ${STATE_LABEL[state].toLowerCase()} version`}
            color={`var(--dv-${state})`}
          />
        ))}
      </div>
    </>
  );
}

function ClearButton() {
  const setFilter = useView((s) => s.setFilter);
  return (
    <button
      type="button"
      className="shrink-0 rounded-dv-sm px-s2 py-s1 text-xs text-text-2 underline-offset-2 hover:text-text hover:underline"
      onClick={() => setFilter(null)}
    >
      Clear
    </button>
  );
}

/**
 * Highlight by team or person, above the graph. One filter at a time: a new pick replaces the
 * old one, picking the active one again (or Clear) turns it off. Matching decisions stay lit,
 * the rest dim. Below 900 wide the chips move behind a "Filter" button into a sheet.
 */
export function FilterBar() {
  useFilterUrlSync();
  const filter = useFilter();
  const [sheetOpen, setSheetOpen] = useState(false);
  return (
    <div className="shrink-0 border-b border-line-soft" data-testid="filter-bar" data-filter={filter ? filterLabel(filter) : undefined}>
      {/* Desktop: teams then people, wrapping onto a second line when the graph column is narrow. */}
      <div className="hidden flex-wrap items-center gap-s2 px-s4 py-s2 desk:flex" role="toolbar" aria-label="Highlight">
        <span className="mr-s1 shrink-0 text-xs font-medium tracking-wide text-text-3 uppercase">Highlight</span>
        <Chips />
        {/* A person-in-role filter (from the People panel) has no chip of its own: name it. */}
        {filter?.kind === "person" && filter.role && (
          <span className="shrink-0 text-xs text-text-2">
            Highlighting <span className="text-text">{filterLabel(filter)}</span>
          </span>
        )}
        {filter && <ClearButton />}
      </div>

      {/* Phone and tablet: a Filter button, the active filter, and a sheet with every chip. */}
      <div className="flex items-center gap-s2 px-s3 py-s2 desk:hidden">
        <button
          type="button"
          className="rounded-full border border-line bg-surface px-s3 py-s1 text-sm text-text"
          aria-expanded={sheetOpen}
          aria-controls="dv-filter-sheet"
          onClick={() => setSheetOpen(true)}
        >
          Filter
        </button>
        {filter && (
          <>
            <span className="min-w-0 truncate text-sm text-text-2">
              Highlighting <span className="text-text">{filterLabel(filter)}</span>
            </span>
            <ClearButton />
          </>
        )}
      </div>
      {sheetOpen && (
        <div className="fixed inset-0 z-40 flex flex-col justify-end bg-bg/70 desk:hidden" onClick={() => setSheetOpen(false)}>
          <div
            id="dv-filter-sheet"
            role="dialog"
            aria-label="Highlight by team, person or status"
            className="flex max-h-[80dvh] flex-col gap-s4 overflow-auto rounded-t-dv border-t border-line bg-surface-2 p-s4"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-center justify-between">
              <span className="text-sm font-medium text-text">Highlight</span>
              <div className="flex items-center gap-s2">
                {filter && <ClearButton />}
                <button
                  type="button"
                  className="rounded-dv-sm border border-line px-s3 py-s1 text-sm text-text"
                  onClick={() => setSheetOpen(false)}
                >
                  Done
                </button>
              </div>
            </div>
            <Chips wrap />
          </div>
        </div>
      )}
    </div>
  );
}
