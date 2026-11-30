import styles from "./page.module.css";

// Rendered per request so the API status is live, not frozen at build time.
export const dynamic = "force-dynamic";

const HEALTHZ_PATH = "/delphisvision/api/healthz";

async function apiStatus(): Promise<{ ok: boolean; label: string }> {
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
    <main className={styles.main}>
      <h1 className={styles.wordmark}>Delphi&apos;s Vision</h1>
      <p className={styles.status}>
        API: <span className={api.ok ? styles.ok : styles.down}>{api.label}</span>
      </p>
    </main>
  );
}
