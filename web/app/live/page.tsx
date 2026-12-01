import type { Metadata } from "next";
import { LiveWorkspace } from "../../components/live/LiveWorkspace";
import { ReplayButton } from "../../components/revision";
import { AppHeader } from "../../components/shell/AppHeader";

// Unlisted (config.yaml app.owner_demo_path): nothing links here, and search engines must not
// index it. The owner's Slack-fed sandbox, read-only; reviews happen in Slack (ACCEPTANCE Script B).
export const metadata: Metadata = {
  title: "Delphi's Vision · live",
  robots: { index: false, follow: false, nocache: true, googleBot: { index: false, follow: false } },
};

export const dynamic = "force-dynamic";

export default function LivePage() {
  return (
    <div className="grid h-dvh grid-rows-[auto_minmax(0,1fr)] overflow-hidden">
      <AppHeader replay={<ReplayButton />} note="live · Slack-fed owner sandbox · review in Slack" />
      <main className="min-h-0">
        <LiveWorkspace />
      </main>
    </div>
  );
}
