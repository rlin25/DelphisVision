# Production runbook (DV-080)

The owner runs every step here, on the Contabo box (`richard@31.132.63.203`, see `DEPLOY.md`).
No agent touches the server. All commands run from the repo checkout `~/delphisvision` unless a
step says otherwise.

Files involved:

| File | What it is |
|---|---|
| `compose.yaml` + `compose.prod.yaml` | The stack. Production always uses both (`make prod-*` does this for you). |
| `deploy/Caddyfile` | HTTPS and routing: `/delphisvision/api/*` to `api:8000`, `/delphisvision*` to `web:3000`, `/` to the portfolio. |
| `deploy/pg-backup.sh` | Daily `pg_dump` with rotation, run by the `pg-backup` service. |
| `.env` (server only, never committed) | Every secret and setting. Template: `.env.example`. |

Done when (TASKS.md): the public URL serves over HTTPS, and a reboot recovers automatically.
Step 10 checks the first, step 12 the second.

---

## First deploy

### 0. Preflight (once)

```bash
docker compose version          # needs v2.24 or newer (compose.prod.yaml uses `!reset`)
systemctl is-enabled docker     # must print "enabled", or reboots will not bring the stack back
sudo systemctl enable docker containerd   # only if the line above did not say enabled
sudo ufw status                 # 22, 80, 443 only
dig +short richardslin.com www.richardslin.com   # both 31.132.63.203
```

### 1. Retire the Caddy-only stack

Ports 80 and 443 can only belong to one Caddy. Stop the placeholder stack but keep its folder and
volumes (its certificates are reused in step 4 if the volume name matches).

```bash
cd ~/delphisvision
docker compose down             # no -v: keeps the certificate volume
docker volume ls | grep -i caddy   # note the names
cd ~ && mv ~/delphisvision ~/delphisvision-caddy-only
```

### 2. Clone the repo

```bash
git clone https://github.com/rlin25/DelphisVision.git ~/delphisvision
cd ~/delphisvision
git checkout main
```

### 3. Portfolio folder

DEPLOY.md serves `/` from `/srv/portfolio`. Move the current placeholder there:

```bash
sudo mkdir -p /srv/portfolio
sudo cp -r ~/delphisvision-caddy-only/portfolio/. /srv/portfolio/
```

(If you skip this, `PORTFOLIO_DIR` falls back to the repo's `deploy/portfolio`, a "Coming soon" page.)

### 4. Write `.env`

```bash
cp .env.example .env
chmod 600 .env
openssl rand -hex 24            # paste as POSTGRES_PASSWORD
nano .env
```

Fill in:

| Variable | Production value |
|---|---|
| `POSTGRES_PASSWORD` | the random value above. Never change it after step 7 without also changing it inside Postgres. |
| `PUBLIC_BASE_URL` | `https://richardslin.com` |
| `CLASSIFIER_MODEL`, `ADVERSARY_MODEL` | the model IDs you chose |
| `HINDSIGHT_URL` | your Hindsight server. In-stack Hindsight (below): `http://hindsight:8888` |
| `SLACK_CHANNEL_ID` | the one channel the `/live` sandbox reads |
| `ANTHROPIC_API_KEY` | from the Anthropic console |
| `HINDSIGHT_API_KEY` | only if your Hindsight server requires a bearer token |
| `SLACK_SIGNING_SECRET`, `SLACK_BOT_TOKEN` | Slack app: Basic Information > Signing Secret; OAuth & Permissions > Bot User OAuth Token |
| `ACME_EMAIL` | your address for Let's Encrypt notices (required) |
| `PORTFOLIO_DIR` | `/srv/portfolio` |
| `DV_DOMAIN`, `BACKUP_DIR`, `BACKUP_AT`, `BACKUP_KEEP_DAYS` | leave empty for the defaults (`richardslin.com`, `./backups`, 03:30 UTC, 14 days) |

Leave `API_PORT` and `WEB_PORT` alone; production publishes no app ports.

**Hindsight inside this stack (optional).** If Hindsight is not already running somewhere
reachable, set `COMPOSE_PROFILES=hindsight`, `HINDSIGHT_URL=http://hindsight:8888`,
`HINDSIGHT_IMAGE` (pin the tag or digest the spike ran: `docker image ls ghcr.io/vectorize-io/hindsight`),
`HINDSIGHT_API_LLM_PROVIDER=anthropic`, `HINDSIGHT_API_LLM_MODEL=claude-haiku-5-5` and
`HINDSIGHT_API_LLM_API_KEY`. It then runs on the internal network only. Do **not** keep the spike's
`docker run -p 8888:8888` container: Docker-published ports bypass ufw and would expose Hindsight.
Stop it with `docker rm -f hindsight` once the in-stack one is healthy.

**Certificates.** The stack's Caddy keeps certificates in the volume `delphisvision_caddy_data`.
If step 1 listed a volume with exactly that name, the old certificates are reused. Otherwise Caddy
gets new ones on first start (takes a few seconds; fine for two names).

Check the file renders (it fails naming any required value that is missing):

```bash
make prod-config
```

### 5. Build the images

```bash
make prod-build                 # api, worker and web images; a few minutes the first time
```

### 6. Start the data services

```bash
docker compose -f compose.yaml -f compose.prod.yaml up -d --wait postgres redis
# with in-stack Hindsight, add it:  ... up -d --wait postgres redis hindsight
```

### 7. Migrate and load the seed

```bash
make prod-migrate               # prints the applied migrations, or "schema up to date"
make prod-seed                  # loads seed/seed.json into Postgres (idempotent)
```

### 8. Start everything

```bash
make prod-up                    # builds if needed, starts all services, waits for healthy
make prod-ps                    # every service "Up", health "healthy" where it has a check
```

### 9. Build the seed bank and reset /live

```bash
docker compose -f compose.yaml -f compose.prod.yaml exec -T api python -m dv_api.seed_bank
#   (same as: make prod-seed-bank) retains every seed version into the dv-seed Hindsight bank
#   and verifies a throwaway clone. Spends Hindsight LLM tokens once (~3.4 calls per version).
#   Rerunning is a no-op when the bank is current; --force rebuilds.
make reset-live                 # restores the Slack /live sandbox to the seed state
```

### 10. Verify the public URLs

```bash
curl -sI http://richardslin.com/ | head -3                          # 308 to https
curl -sI https://www.richardslin.com/delphisvision | head -3        # 301 to https://richardslin.com/delphisvision
curl -sI https://richardslin.com/ | head -1                         # 200, the portfolio
curl -sI https://richardslin.com/delphisvision | head -1            # 200, Next.js
curl -s  https://richardslin.com/delphisvision/api/healthz          # {"status":"ok"}
curl -s  https://richardslin.com/delphisvision/api/v1/health        # health panel JSON
```

Then in a browser, open `https://richardslin.com/delphisvision`:

1. The page loads with the padlock. DevTools > Application > Cookies: `dv_session` has `Path=/delphisvision`, `Secure`.
2. Send the first suggested prompt. A ghost appears within seconds; that proves the SSE stream
   (`/delphisvision/api/v1/events`) arrives unbuffered through Caddy. In DevTools > Network the
   `events` request stays open with type `eventsource`.
3. Slack app > Event Subscriptions: Request URL `https://richardslin.com/delphisvision/api/v1/slack/events`
   shows "Verified". Interactivity: `https://richardslin.com/delphisvision/api/v1/slack/interactivity`.
   Post a message in the channel and watch `https://richardslin.com/delphisvision/live`.

### 11. First backup

```bash
make prod-backup                # one dump now, then lists ./backups
```

The `pg-backup` service also dumps daily at `BACKUP_AT` (UTC) and deletes dumps older than
`BACKUP_KEEP_DAYS`. Its log lines show in `make prod-logs SERVICE=pg-backup`.

### 12. Reboot test

```bash
sudo reboot
# wait about a minute, ssh back in
cd ~/delphisvision
make prod-ps                    # all services Up (healthy) again, no manual start
curl -s https://richardslin.com/delphisvision/api/healthz
```

Every service has `restart: unless-stopped`, so Docker brings each back on boot. Open the app in
the browser again and send one message. If anything is not up, `make prod-logs SERVICE=<name>`.

---

## Day to day

| Task | Command |
|---|---|
| Status | `make prod-ps` |
| Logs (all, or one service) | `make prod-logs` / `make prod-logs SERVICE=worker` |
| Deploy a new version | `git pull && make prod-migrate && make prod-up` |
| Reset `/live` | `make reset-live` (or `make prod-reset-live`) |
| Reload Caddy after editing `deploy/Caddyfile` | `make prod-caddy-validate && make prod-caddy-reload` |
| Backup now / list backups | `make prod-backup` / `make prod-backups` |
| Stop everything (keeps data) | `make prod-down` |

Container logs rotate at 10 MB x 5 files per service.

## Backups: copy off the box

Dumps live in `~/delphisvision/backups` on the same disk as the database, which protects against
mistakes but not against losing the VPS. Copy them off now and then, from your own machine:

```bash
scp 'richard@31.132.63.203:~/delphisvision/backups/*.dump' ./dv-backups/
```

The files are root-owned and mode 600; if `scp` cannot read them, run
`sudo chown richard ~/delphisvision/backups/*.dump` on the box first.

## Restore from a backup

```bash
make prod-backups                                         # pick a file name
make prod-restore DUMP=delphisvision-20261205T033000Z.dump
```

This stops the app processes (api, worker, outbox, warm-pool, sandbox-sweep), replaces the
database contents with the dump in one transaction (`pg_restore --clean --if-exists
--single-transaction`), and starts everything again. Afterwards:

1. `make reset-live` so the `/live` event stream matches the restored rows.
2. Visitor sandboxes from after the dump no longer exist in Postgres; their browsers resync and
   the sandbox sweep removes their leftover streams and banks.

**Restore onto a fresh box** (VPS lost): do steps 0 to 6, then copy the dump into
`~/delphisvision/backups/`, start the backup service and restore:

```bash
docker compose -f compose.yaml -f compose.prod.yaml up -d --wait pg-backup
docker compose -f compose.yaml -f compose.prod.yaml exec -T pg-backup \
  pg_restore --clean --if-exists --no-owner --single-transaction -d delphisvision /backups/<file>.dump
make prod-up
make prod-seed-bank             # rebuild the dv-seed bank if the Hindsight data was lost too
make reset-live
```

Hindsight's data is not in these dumps. The seed bank can always be rebuilt from `seed/seed.json`
(step 9); `/live` history retained into Hindsight is lost with the box unless Hindsight's own
storage is backed up (in-stack: the `delphisvision_hindsightdata` volume).

## Rollback

```bash
git log --oneline -5
git checkout <previous sha>
make prod-up
```

Migrations only move forward. If a release added a migration, restore the backup taken before it
(`make prod-backup` before every deploy that adds one).

## Resource limits

`compose.prod.yaml` caps memory per service so one runaway process cannot take the box down:
postgres 1.5 GB, worker 1.5 GB, api 1 GB, web 768 MB, redis 512 MB, the small loops and Caddy
256 MB each, optional Hindsight 4 GB (spike S9 peak 2.8 GB). That is about 10.5 GB of 12 GB with
Hindsight in the stack. CPU is the real limit (spike S9), which is why `config.yaml` allows at most
6 active visitor sandboxes; `make loadtest` (DV-026) re-measures it against the live box.
