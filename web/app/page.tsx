import { ChatPanel } from "../components/chat/ChatPanel";
import { GraphPanel } from "../components/graph/GraphPanel";
import { HealthToggle } from "../components/health/HealthToggle";
import { HeaderUsageMeter } from "../components/health/UsageMeter";
import { RestingBanner } from "../components/health/RestingBanner";
import { DecisionDrawer } from "../components/panels/DecisionDrawer";
import { NewVersionBadge } from "../components/panels/NewVersionBadge";
import { TimelinePanel } from "../components/panels/TimelinePanel";
import { Workspace } from "../components/panels/Workspace";
import { ReplayButton } from "../components/revision";
import { AppHeader, StatusBadge } from "../components/shell/AppHeader";

// Rendered per request so the API status is live, not frozen at build time.
export const dynamic = "force-dynamic";

const HEALTHZ_PATH = "/delphisvision/api/healthz";

async function apiStatus(): Promise<{ ok: boolean; label: string }> {
  if (process.env.NEXT_PUBLIC_DV_FIXTURE === "1") return { ok: true, label: "fixture" };
  const base = process.env.API_INTERNAL_URL;
  if (!base) return { ok: false, label: "not configured" };
  try {
    const res = await fetch(`${base}${HEALTHZ_PATH}`, {
      cache: "no-store",
      signal: AbortSignal.timeout(2000),
    });
    if (!res.ok) return { ok: false, label: `HTTP ${res.status}` };
    const body = (await res.json()) as { status?: unknown };
    return body.status === "ok" ? { ok: true, label: "ok" } : { ok: false, label: "unexpected reply" };
  } catch {
    return { ok: false, label: "unreachable" };
  }
}

export default async function Home() {
  const api = await apiStatus();
  return (
    <div className="grid h-dvh grid-rows-[auto_auto_minmax(0,1fr)] overflow-hidden">
      <AppHeader
        status={<StatusBadge name="API" ok={api.ok} label={api.label} />}
        usageMeter={<HeaderUsageMeter />}
        replay={<ReplayButton />}
      />
      <RestingBanner />
      <main className="min-h-0">
        <Workspace
          chat={<ChatPanel />}
          graph={<GraphPanel />}
          drawer={
            <DecisionDrawer
              badge={
                <>
                  <HealthToggle />
                  <NewVersionBadge />
                </>
              }
            />
          }
          timeline={<TimelinePanel />}
        />
      </main>
    </div>
  );
}
