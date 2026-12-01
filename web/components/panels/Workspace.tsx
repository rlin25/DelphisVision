import type { ReactNode } from "react";
import styles from "./workspace.module.css";

/**
 * The graph-dominant layout (design/DESIGN-BRIEF.md "Layout"): chat on the left, the graph in
 * the middle, the decision drawer on the right, the timeline strip below. Each slot is a region
 * so the page reads well with a screen reader.
 */
export function Workspace({
  chat,
  graph,
  drawer,
  timeline,
}: {
  chat: ReactNode;
  graph: ReactNode;
  drawer: ReactNode;
  timeline: ReactNode;
}) {
  return (
    <div className={styles.workspace}>
      <aside className={styles.chat} aria-label="Chat">
        {chat}
      </aside>
      <section className={styles.graph} aria-label="Decision graph">
        {graph}
      </section>
      <aside className={styles.drawer} aria-label="Selected decision">
        {drawer}
      </aside>
      <footer className={styles.timeline} aria-label="Timeline">
        {timeline}
      </footer>
    </div>
  );
}
