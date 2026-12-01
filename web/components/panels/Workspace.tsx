"use client";
import { useState, type ReactNode } from "react";
import { useRevisionFlash } from "../../lib/revision";
import "../revision/revision.css";

/**
 * The graph-dominant layout (design/DESIGN-BRIEF.md "Layout", design/reference-mock.html).
 *
 * Desktop (900 and wider): chat 300 on the left, the graph in the middle, the decision drawer
 * 340 on the right, the 92-high timeline strip below. Below 900 the graph fills the screen and
 * is the only thing visible by default: the drawer becomes a bottom sheet (a handle that opens
 * it), the chat a full-screen layer behind a "Chat" button, and the timeline is left out (the
 * drawer's supersession chain carries the same versions). Every slot stays mounted at every
 * width, so chat drafts and selections survive opening and closing the layers.
 *
 * Without `chat` (the read-only /live page) there is no chat column, layer or button: the graph
 * takes the chat's width.
 */
export function Workspace({
  chat,
  graph,
  drawer,
  timeline,
}: {
  chat?: ReactNode;
  graph: ReactNode;
  drawer: ReactNode;
  timeline: ReactNode;
}) {
  const [chatOpen, setChatOpen] = useState(false);
  const [sheetOpen, setSheetOpen] = useState(false);
  // Step 4 of the revision sequence (DV-069): drawer, timeline and chat flash a gold inset.
  const flash = useRevisionFlash() || undefined;
  const hasChat = chat !== undefined && chat !== null;
  const columns = hasChat
    ? "desk:grid-cols-[18.75rem_minmax(0,1fr)_21.25rem] desk:[grid-template-areas:'chat_graph_drawer'_'timeline_timeline_timeline']"
    : "desk:grid-cols-[minmax(0,1fr)_21.25rem] desk:[grid-template-areas:'graph_drawer'_'timeline_timeline']";
  return (
    <div
      className={`relative grid h-full min-h-0 grid-cols-[minmax(0,1fr)] grid-rows-[minmax(0,1fr)] pb-12 desk:grid-rows-[minmax(0,1fr)_5.75rem] desk:pb-0 ${columns}`}
      data-testid="workspace"
      data-chat-open={chatOpen || undefined}
      data-sheet-open={sheetOpen || undefined}
    >
      {hasChat && (
      <aside
        className={`${chatOpen ? "fixed inset-0 z-30 block" : "hidden"} min-h-0 overflow-auto border-line-soft bg-surface desk:static desk:z-auto desk:block desk:border-r desk:[grid-area:chat]`}
        aria-label="Chat"
        data-slot="chat"
        data-revision-flash={flash}
      >
        {chat}
        <button
          type="button"
          className="absolute top-s3 right-s3 rounded-dv-sm border border-line bg-surface px-s3 py-s1 text-sm text-text-2 desk:hidden"
          onClick={() => setChatOpen(false)}
        >
          Close chat
        </button>
      </aside>
      )}

      <section
        className="min-h-0 min-w-0 bg-[radial-gradient(ellipse_at_60%_40%,var(--dv-surface)_0%,var(--dv-bg)_70%)] desk:[grid-area:graph]"
        aria-label="Decision graph"
        data-slot="graph"
      >
        {graph}
      </section>

      <aside
        className={`fixed inset-x-0 bottom-0 z-20 flex flex-col overflow-hidden rounded-t-dv border-t border-line bg-surface-2 ${sheetOpen ? "max-h-[70dvh]" : "max-h-12"} desk:static desk:z-auto desk:max-h-none desk:rounded-none desk:border-t-0 desk:border-l desk:border-line-soft desk:[grid-area:drawer]`}
        aria-label="Selected decision"
        data-slot="drawer"
        data-revision-flash={flash}
      >
        <button
          type="button"
          className="flex h-12 shrink-0 items-center justify-center gap-s2 border-b border-line-soft text-sm text-text-2 desk:hidden"
          aria-expanded={sheetOpen}
          onClick={() => setSheetOpen((open) => !open)}
        >
          <span aria-hidden="true">{sheetOpen ? "▾" : "▴"}</span>
          {sheetOpen ? "Hide details" : "Selected decision"}
        </button>
        <div className="min-h-0 flex-1 overflow-auto">{drawer}</div>
      </aside>

      <footer
        className="hidden min-w-0 border-t border-line-soft bg-surface desk:block desk:[grid-area:timeline]"
        aria-label="Timeline"
        data-slot="timeline"
        data-revision-flash={flash}
      >
        {timeline}
      </footer>

      {hasChat && !chatOpen && (
        <button
          type="button"
          className="fixed right-s4 bottom-16 z-10 rounded-full border border-line bg-surface px-s4 py-s2 text-sm font-medium text-text shadow-[0_0_var(--dv-s3)_var(--dv-bg)] desk:hidden"
          onClick={() => setChatOpen(true)}
        >
          Chat
        </button>
      )}
    </div>
  );
}
