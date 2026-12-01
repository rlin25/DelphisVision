"use client";
// The unlisted /live page (DECISIONS.md, DEPLOY.md, ACCEPTANCE.md Script B): the owner's
// Slack-fed sandbox, read-only. Same graph, drawer, timeline and new-version badge as the public
// page, with no chat and no review buttons (reviews happen in Slack). It reads GET /live/graph,
// /live/events and /live/decisions/{id}; it never starts a session and never spends budget.
import { useMemo } from "react";
import { createApiClient, LIVE_EVENTS_URL, type ApiClient } from "../../lib/api/client";
import { DetailSourceProvider, type DetailSource } from "../../lib/detail";
import type { ConnectOptions, EventSourceFactory } from "../../lib/store";
import { GraphPanel } from "../graph/GraphPanel";
import { DecisionDrawer } from "../panels/DecisionDrawer";
import { NewVersionBadge } from "../panels/NewVersionBadge";
import { TimelinePanel } from "../panels/TimelinePanel";
import { Workspace } from "../panels/Workspace";

type LiveApi = Pick<ApiClient, "getLiveGraph" | "getLiveDecision">;

/** Connector options for the owner sandbox: live snapshot and stream, no session on restart. */
export function liveConnectOptions(api: LiveApi, eventSource?: EventSourceFactory): ConnectOptions {
  return {
    eventsUrl: LIVE_EVENTS_URL,
    fetchSnapshot: (signal) => api.getLiveGraph(signal),
    // A 404 here means make reset-live is running; the backoff retries until it is ready.
    beforeRestart: async () => undefined,
    ...(eventSource ? { eventSource } : {}),
  };
}

export function liveDetailSource(api: LiveApi): DetailSource {
  return (decisionId, signal) => api.getLiveDecision(decisionId, signal);
}

export function LiveWorkspace({ api, eventSource }: { api?: LiveApi; eventSource?: EventSourceFactory }) {
  const client = useMemo<LiveApi>(() => api ?? createApiClient(), [api]);
  const connection = useMemo(() => liveConnectOptions(client, eventSource), [client, eventSource]);
  const detail = useMemo(() => liveDetailSource(client), [client]);
  return (
    <DetailSourceProvider source={detail}>
      <Workspace
        graph={<GraphPanel connection={connection} />}
        drawer={<DecisionDrawer badge={<NewVersionBadge />} />}
        timeline={<TimelinePanel />}
      />
    </DetailSourceProvider>
  );
}
