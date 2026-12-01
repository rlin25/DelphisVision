// DV-052 checkpoint recording: drives the local demo (tools/demo/serve.py) with Playwright and
// saves two 1440x900 videos.
//
//   1. sim:   a message typed in the chat becomes a ghost; Approve; the graph revises.
//   2. slack: a signed event_callback is posted to /slack/events; the owner-sandbox graph shows the
//             ghost and the fake Slack Web API records the review prompt; a signed block_actions
//             Approve (sent twice, as a double click) revises the graph once and replaces the prompt.
//
// The Slack bodies are tests/slack/fixtures/*.json with fresh IDs and timestamps, re-signed with the
// demo-only secret serve.py sets. Captions are an overlay this script injects; the app is unchanged.
//
//   node tools/demo/record.mjs [outDir]      (DEMO_URL, default http://127.0.0.1:8052)
//
// Playwright comes from PLAYWRIGHT_MODULE, or the globally installed package.

import { createHmac, randomUUID } from "node:crypto";
import { mkdirSync, readFileSync, renameSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));
const repo = path.resolve(here, "..", "..");
const { chromium } = await import(
  process.env.PLAYWRIGHT_MODULE ?? "/opt/node-tools/node_modules/playwright/index.mjs"
);

const ORIGIN = process.env.DEMO_URL ?? "http://127.0.0.1:8052";
const APP = `${ORIGIN}/delphisvision`;
const API = `${APP}/api/v1`;
const SECRET = "dv-demo-signing-secret-not-real"; // serve.py DEMO_SIGNING_SECRET; not a real secret
const OBSERVER = "00000000-0000-4000-8000-0000000d0052"; // serve.py OBSERVER_SESSION
const SIZE = { width: 1440, height: 900 };
const outDir = path.resolve(process.argv[2] ?? path.join(repo, "docs", "checkpoint"));
mkdirSync(outDir, { recursive: true });

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const fixture = (name) =>
  JSON.parse(readFileSync(path.join(repo, "tests", "slack", "fixtures", `${name}.json`), "utf8"));

async function until(what, fn, ms = 15000) {
  const end = Date.now() + ms;
  for (;;) {
    const v = await fn();
    if (v) return v;
    if (Date.now() > end) throw new Error(`timed out waiting for ${what}`);
    await sleep(250);
  }
}

async function caption(page, text) {
  console.log(`  caption: ${text}`);
  await page.evaluate((t) => {
    let el = document.getElementById("dv-demo-caption");
    if (!el) {
      el = document.createElement("div");
      el.id = "dv-demo-caption";
      el.style.cssText =
        "position:fixed;left:50%;bottom:24px;transform:translateX(-50%);z-index:99999;max-width:1100px;" +
        "padding:12px 20px;border-radius:10px;background:rgba(17,17,17,.88);color:#fff;" +
        "font:500 16px/1.4 system-ui,sans-serif;box-shadow:0 6px 24px rgba(0,0,0,.3);white-space:pre-line";
      document.body.appendChild(el);
    }
    el.textContent = t;
  }, text);
}

async function signedPost(endpoint, body, contentType) {
  const ts = String(Math.floor(Date.now() / 1000));
  const sig = "v0=" + createHmac("sha256", SECRET).update(`v0:${ts}:${body}`).digest("hex");
  const res = await fetch(`${API}${endpoint}`, {
    method: "POST",
    headers: { "Content-Type": contentType, "X-Slack-Request-Timestamp": ts, "X-Slack-Signature": sig },
    body,
  });
  if (res.status !== 200) throw new Error(`${endpoint}: HTTP ${res.status}`);
}

const observerGraph = async () =>
  (await fetch(`${API}/graph`, { headers: { Cookie: `dv_session=${OBSERVER}` } })).json();
const slackLog = async () => (await fetch(`${ORIGIN}/__demo/slack`)).json();
const launchNode = (page, v) =>
  page.locator(`[aria-label^="Public launch date, version ${v},"]`).first();

async function record(name, contextOptions, scene) {
  const browser = await chromium.launch();
  const context = await browser.newContext({
    viewport: SIZE,
    recordVideo: { dir: outDir, size: SIZE },
    ...contextOptions,
  });
  const page = await context.newPage();
  console.log(`recording ${name}`);
  try {
    await scene(page, context);
  } finally {
    const video = page.video();
    await context.close();
    await browser.close();
    const raw = await video.path();
    renameSync(raw, path.join(outDir, `${name}.webm`));
    console.log(`  saved ${name}.webm`);
  }
}

// ---------------------------------------------------------------------------
// 1. Sim chat: typed message -> ghost -> Approve -> graph revises
// ---------------------------------------------------------------------------
await record("sim-chat", {}, async (page) => {
  await page.goto(APP);
  await launchNode(page, 3).waitFor({ timeout: 30000 });
  await caption(page, "Sim chat (visitor sandbox). Public launch date is at version 3.");
  await sleep(2500);
  const text = "Actually, let's push the launch back a month";
  const box = page.getByRole("textbox", { name: "Message" });
  await box.click();
  await box.pressSequentially(text, { delay: 35 });
  await caption(page, `Typing a revision: "${text}"`);
  await sleep(800);
  await box.press("Enter");
  await caption(page, "Sent. The worker classifies it (recorded classifier reply)...");
  const card = page.locator('article[aria-label^="Pending proposal for"]').first();
  await card.waitFor({ timeout: 15000 });
  await caption(page, "A ghost appears: proposed version 4 of Public launch date, pending review.");
  await sleep(3500);
  await card.getByRole("button", { name: "Approve" }).hover();
  await sleep(600);
  await card.getByRole("button", { name: "Approve" }).click();
  await caption(page, "Approved.");
  await launchNode(page, 4).waitFor({ timeout: 10000 });
  await caption(page, "The graph revises: Public launch date is now version 4 (solid), v3 superseded.");
  await sleep(4500);
});

// ---------------------------------------------------------------------------
// 2. Slack: signed event -> ghost in the owner sandbox -> signed block_actions Approve
// ---------------------------------------------------------------------------
const cookie = { name: "dv_session", value: OBSERVER, url: ORIGIN, path: "/delphisvision" };
await record("slack", {}, async (page, context) => {
  await context.addCookies([{ name: cookie.name, value: cookie.value, domain: "127.0.0.1", path: cookie.path }]);
  await page.goto(APP);
  await launchNode(page, 3).waitFor({ timeout: 30000 });
  await caption(page, "Owner sandbox (the Slack-fed graph /live will show). Public launch date: version 3.");
  await sleep(2500);

  // The owner types in Slack: Slack sends a signed event_callback.
  const event = JSON.parse(fixture("message_plain").body);
  const nowTs = (Date.now() / 1000).toFixed(6);
  event.event_id = `Ev${randomUUID().replaceAll("-", "").slice(0, 10).toUpperCase()}`;
  event.event_time = Math.floor(Date.now() / 1000);
  event.event.ts = event.event.event_ts = nowTs;
  event.event.client_msg_id = randomUUID();
  await caption(
    page,
    `Slack: owner posts "${event.event.text}"\nPOST /slack/events (signed event_callback)`,
  );
  await signedPost("/slack/events", JSON.stringify(event), "application/json");
  await sleep(1500);

  const ghost = await until("ghost in the owner sandbox", async () => (await observerGraph()).ghosts?.[0]);
  await page.locator(`[aria-label*="pending"]`).first().waitFor({ timeout: 10000 });
  const prompt = await until("review prompt in fake Slack", async () =>
    (await slackLog()).find((c) => c.method === "chat.postMessage"),
  );
  await caption(
    page,
    `Ghost ${ghost.ghost_id} appears in the owner graph.\nFake Slack Web API recorded chat.postMessage: "${prompt.text}"`,
  );
  await sleep(5000);

  // The owner clicks Approve in Slack, twice quickly: Slack sends two signed block_actions.
  const form = new URLSearchParams(fixture("block_actions").body);
  const payload = JSON.parse(form.get("payload"));
  payload.container.message_ts = prompt.ts;
  payload.actions[0].value = ghost.ghost_id;
  payload.actions[0].block_id = `ghost_${ghost.ghost_id}`;
  payload.actions[0].action_ts = (Date.now() / 1000).toFixed(6);
  const body = new URLSearchParams({ payload: JSON.stringify(payload) }).toString();
  await caption(page, "Slack: owner clicks Approve twice quickly\nPOST /slack/interactivity (signed block_actions) x2");
  await Promise.all([
    signedPost("/slack/interactivity", body, "application/x-www-form-urlencoded"),
    signedPost("/slack/interactivity", body, "application/x-www-form-urlencoded"),
  ]);
  await launchNode(page, 4).waitFor({ timeout: 10000 });
  const update = await until("prompt replacement", async () =>
    (await slackLog()).find((c) => c.method === "chat.update"),
  );
  const g = await observerGraph();
  const d004 = g.decisions.find((d) => d.decision_id === "D-004");
  const versions = g.versions.filter((v) => v.decision_id === "D-004").length;
  await caption(
    page,
    `Graph revised once: D-004 current_version ${d004.current_version}, ${versions} versions.\n` +
      `Fake Slack recorded chat.update: "${update.text}"`,
  );
  await sleep(6000);
});

console.log(`done: ${outDir}`);
