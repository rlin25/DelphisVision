# Deployment status and routing

State as of 2026-11-28. Owner-provided; the factory treats it as fixed input.

## Server
- Contabo Cloud VPS 20: 6 vCPU, 12 GB RAM, 100 GB NVMe, Ubuntu 24.04, 1-month term, IP `31.132.63.203`. One baseline snapshot after setup. No Auto Backup for now.
- Hardening: non-root sudo user `richard` (key-only SSH, root login and password auth off), `ufw` allows only 22, 80, 443, unattended security updates on.
- Docker and the Compose plugin from Docker's official repo; `richard` is in the `docker` group.
- Only Caddy publishes ports. Every other container is on the internal Compose network.

## Domain
`richardslin.com` (GoDaddy, privacy on, renews 2027-11-28). A records for `@` and `www` point at the server (TTL 600 s). `www` redirects to the bare domain. Caddy has valid Let's Encrypt certificates for both names.

## Routing
| Path | Served by |
|---|---|
| `/` | static portfolio at `/srv/portfolio` (currently a "Coming soon" placeholder) |
| `/delphisvision` | Next.js with `basePath: '/delphisvision'` |
| `/delphisvision/api/*` | FastAPI (OpenAPI `/v1` paths live under `/delphisvision/api/v1`); SSE responses unbuffered |
| `/delphisvision/live` | unlisted Slack-fed owner sandbox |
| `/delphisvision*` when `web` is down (502/503/504) | `/srv/portfolio/sandbox-resting.html`, status kept; the API keeps its plain error |

Visitor cookie `dv_session` is scoped `Path=/delphisvision`. No subdomain. Slack request URLs are `https://richardslin.com/delphisvision/api/v1/slack/events` and `.../interactivity`.

The API serves routes at the full `/delphisvision/api/...` path, so Caddy must forward without stripping the prefix (use `handle`, not `handle_path`).

## Current state on the box
`~/delphisvision` holds `Caddyfile`, `compose.yaml` (Caddy only) and `portfolio/index.html`. `/delphisvision` returns 502 until the web and API containers exist.

## Remaining
Hindsight spike (DV-010), the rest of the Compose stack (Postgres, Redis, FastAPI, Next.js; DV-012), day-two load test (DV-026), and DV-002 to DV-005.

## Rule: the factory does not run on this box
Agent builds would compete with the load test and the spike's timing. Develop and test elsewhere, deploy here.
