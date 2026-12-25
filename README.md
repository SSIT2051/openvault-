# OnionVault

Control plane for an automated crawl → download → mirror pipeline.

It crawls configured source sites, downloads the videos it finds, uploads every
file to several hosting services, deletes the local copy and moves on. The same
process serves the public catalogue API that the website reads, a private
dashboard, a worker protocol so other machines can help with the heavy lifting,
and a cloud mirror (Supabase PostgREST and Turso/libSQL) that the public site
can read without touching this box.

## Layout

```
onionvault/
  api.py          FastAPI app: public API, dashboard API, worker protocol
  auth.py         password login, session cookies, worker token
  cloud.py        Supabase + Turso catalogue mirror (push and import)
  config.py       settings store (SQLite + OV_* env overrides), paths
  crawler.py      sitemap / paginated / HTML-list crawls, per-site config
  db.py           SQLite schema: sites, media, media_hosts, jobs, events, kvs
  download.py     yt-dlp first, then direct/m3u8 candidates, ffmpeg remux
  hosts/          doodstream, streamtape, vidmoly, upvid clients + health audit
  http.py         polite HTTP session (retries, UA, per-host delays)
  maintenance.py  eviction to budget, retries, mirror repair, backfill, sync
  page.py         HTML parsing helpers (title, thumb, tags, media links)
  pipeline.py     crawl / download / upload / monitor worker loops
  sites.py        adapter registry (generic, sitemap, wordpress, html-list, xfile, ytdlp)
  static/         login page, dashboard SPA
cloudflare/web/   static public catalogue site (deployed separately, e.g. Pages)
deploy/           systemd unit, run script, cloud bootstrap helper
tests/            pytest suite; no network, all hosts mocked
```

## Quickstart

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt          # ffmpeg must be on PATH

export OV_HOME=$PWD/.runtime/ov          # DB, media, logs, worker token
export OV_ADMIN_PASSWORD=change-me       # bootstrap login (only used once)
python -m onionvault --port 12000
```

Open `http://localhost:12000/dashboard`, log in, then fill in the hoster keys
under Settings. Nothing is uploaded until at least one hoster is configured, and
the dashboard shows `upload_blocked` when that is the case.

## Settings

Every setting lives in the `settings` table and can be overridden by `OV_<KEY>` in the
environment (`OV_DOODSTREAM_KEY=...` wins over the stored value). Secrets are
masked as `***` by `GET /api/settings`; posting `***` back keeps the stored
value.

Groups that matter:

- hosts: `doodstream_key`, `doodstream_api`, `streamtape_login`, `streamtape_key`,
  `vidmoly_key`, `upvid_key`, `upvid_pass`, `primary_host`, `*_pause_until`
- storage: `storage_budget_gb`, `max_file_gb`, `min_free_gb`, `delete_after_upload`
- workers: `local_workers_enabled`, `sequential_mode`, `crawl_workers`,
  `download_workers`, `upload_workers`, `monitor_workers`
- crawl: `default_depth`, `default_max_pages`, `max_download_queue`,
  `host_backfill_limit`, `remote_download_limit`, `clearnet_via_tor`
- cloud: `supabase_url`, `supabase_key`, `supabase_mgmt_token`,
  `supabase_project`, `supabase_table`, `turso_url`, `turso_token`

## Pipeline

1. **crawl** — the adapter turns a site into media rows (`pending`).
2. **download** — yt-dlp, then direct URL and m3u8 candidates; ffmpeg remuxes to
   MP4 with `+faststart`. The row flips to `downloaded` in the same write that
   records the file, so maintenance cannot queue a duplicate.
3. **upload** — every configured, non-paused host gets a copy; rows land in
   `media_hosts`; the local file is deleted when `delete_after_upload` is on.
4. **monitor** — health checks, budget eviction, retries, missing-mirror repair
   and cloud sync (`sync_interval_minutes`).

Uploads are the only exit path, so a row with no configured hoster simply waits.

## Worker protocol

Any machine can pull work instead of running loops locally:

```
POST /api/worker/claim          {node}          -> one job or 204
POST /api/worker/heartbeat      {job_id, node, progress...}
POST /api/worker/complete       {job_id, local_path|size|duration}
POST /api/worker/remote-complete {job_id, host, remote_id, url, ...}
POST /api/worker/fail | /defer  {job_id, error}
```

All of them need `x-worker-token`. The token is `OV_WORKER_TOKEN` when set,
otherwise read from `$OV_HOME/worker_token` (auto-generated, 64 hex chars). The
control plane returns the per-host upload config in the claim response, minus
hosts that are paused or unconfigured.

## Public API

`/api/health`, `/api/public/catalog`, `/api/public/catalog/meta`,
`/api/public/catalog/{id}`, `/api/public/status`, `/api/public/thumb/{id}`,
`/api/public/stream/{id}`, `/api/public/upvid/{id}`,
`/api/public/embed/{id}/{slot}` (1 doodstream, 2 streamtape, 3 vidmoly, 4 upvid).

Catalogue items keep the column contract the website already reads: `hd1_*`,
`hd2_*`, `hd3_*`, `hd4_*`, `backup_*`.

## Cloud mirror

- **Turso** — libSQL HTTP pipeline client; `turso_url` is the database HTTPS host,
  `turso_token` is a database JWT (`POST /v1/organizations/<org>/databases/<db>/auth/tokens`
  with the platform token mints one).
- **Supabase** — PostgREST with a service key, Management API SQL with a PAT.

`POST /api/cloud/bootstrap` imports the cloud table into the local DB (this is how
a rebuilt box gets its catalogue back); `POST /api/cloud/sync` pushes local rows
back. Both refuse to run when the chosen backend is not configured.

## Tests

```bash
. .venv/bin/activate && python -m pytest -q
```

No network: `tests/helpers.py` spins a threaded mock server for the three source
sites and all four hosters, plus a Turso pipeline mock. 99 tests cover the DB,
page parsing, adapters, downloads, hosters, the four-host pipeline, storage
budget, auth, maintenance, cloud sync and the HTTP API.

## Deploy

- `deploy/run.sh` starts the process from any checkout.
- `deploy/onionvault.service` is a systemd unit for a VPS.
- `deploy/bootstrap_turso.py --token-file <file>` re-imports the catalogue.
- `deploy/apply_site_configs.py` restores the per-site crawl config from
  `deploy/site_configs.json` (adapter, listing URL, `item_re`, page limits).

## Per-site compatibility

`html-list` carries the site-specific knowledge once a tube site hides its
player behind JS:

```json
{"list_url": "https://www.xvideos.com/",
 "item_re": "/video\.[a-z0-9]+/",
 "assume_video": true, "pages": 1}
```

`item_re` marks the detail pages (so listing pages are never stored as media and
anchors outside it are ignored), `assume_video` stores a row for a matching page
even when the markup has no stream, and the download step then lets yt-dlp
resolve the player. `pages` follows `{page}` in `list_url` for paginated lists.
