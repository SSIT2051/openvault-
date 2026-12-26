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
  backup.py       hourly AES-256 snapshot of DB + settings, pushed to a branch
  botauth.py      Web Bot Auth: signs crawls, publishes the key on our domain
  browser.py      headless Chromium resolver for pages that build the player in JS
  cloud.py        Supabase + Turso catalogue mirror (push and import)
  config.py       settings store (SQLite + OV_* env overrides), paths
  console.py      noVNC at /console, WebSocket bridge to the local VNC server
  crawler.py      sitemap / paginated / HTML-list crawls, per-site config
  db.py           SQLite schema: sites, media, media_hosts, jobs, events, kvs
  download.py     yt-dlp first, then direct/m3u8 candidates, ffmpeg remux
  hosts/          doodstream, streamtape, upvid, hoster3 clients + health audit
  http.py         polite HTTP session (retries, UA, per-host delays)
  maintenance.py  eviction to budget, retries, mirror repair, backup, sync
  offsite.py      GoFile/PixelDrain/MEGA links, including ouo.io shorteners
  page.py         HTML parsing helpers (title, thumb, tags, media links)
  pipeline.py     crawl / download / upload / monitor worker loops
  sites.py        adapter registry (generic, sitemap, wordpress, html-list, xfile, ytdlp)
  static/         login page, dashboard SPA
cloudflare/web/   static public catalogue site (deployed separately, e.g. Pages)
worker/           Go control-plane reader (ovapi) and Go download/upload worker
deploy/           systemd unit, run/restart scripts, console, worker launcher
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
  `upvid_key`, `upvid_pass`, `primary_host`, `*_pause_until`, `*_down_until`
- third host: `hoster3_name`, `hoster3_key`, `hoster3_api`, `hoster3_domain`,
  `hoster3_embed` (any XFileSharing clone: VidHide, LuluStream, StreamWish, ...)
- storage: `storage_budget_gb`, `max_file_gb`, `min_free_gb`, `delete_after_upload`,
  `download_reserve_mb` (budget held by a download whose size is not known yet)
- browser sniffer: `sniffer_enabled`, `sniffer_wait_ms`, `sniffer_timeout_ms`,
  `sniffer_retry_hours`
- workers: `local_workers_enabled`, `sequential_mode`, `crawl_workers`,
  `download_workers`, `upload_workers`, `monitor_workers`
- crawl: `default_depth`, `default_max_pages`, `max_download_queue`,
  `host_backfill_limit`, `remote_download_limit`, `clearnet_via_tor`
- cloud: `supabase_url`, `supabase_key`, `supabase_mgmt_token`,
  `supabase_project`, `supabase_table`, `turso_url`, `turso_token`
- backup: `backup_enabled`, `backup_interval_minutes`, `backup_branch`,
  `backup_push`, `backup_repo`, `backup_passphrase`, `backup_keep_local`

## Pipeline

1. **crawl** — the adapter turns a site into media rows (`pending`).
2. **download** — yt-dlp, then direct URL and m3u8 candidates, and as a last
   resort a real browser (`sniffer.py`) that presses the page's play buttons and
   reports the manifests it requested; ffmpeg remuxes to MP4 with `+faststart`. The row flips to `downloaded` in the same write that
   records the file, so maintenance cannot queue a duplicate.
3. **upload** — every configured, non-paused host gets a copy; rows land in
   `media_hosts`; the local file is deleted when `delete_after_upload` is on.
4. **monitor** — health checks, budget eviction, retries, missing-mirror repair,
   the hourly backup and cloud sync (`sync_interval_minutes`).

Uploads are the only exit path, so a row with no configured hoster simply waits.

Every download holds `download_reserve_mb` of the budget from the moment it is
admitted, so four workers cannot all start against the same free space. The
queue cap is enforced inside one `INSERT ... SELECT` (`db.queue_downloads`), so
two maintenance ticks that run together cannot fill the queue twice.

The sniffer is the answer to a player that exists only after JavaScript: a
static parse sees markup, `--dump-dom` sees the built DOM, and this sees the
network. It runs once per row, and an empty answer is remembered per host for
`sniffer_retry_hours` so a site behind a bot check does not cost a browser start
per row. A managed Cloudflare challenge still returns nothing — open that page in
`/console` once, solve it there, and the cookie lands in the `clearance` table
for the ordinary HTTP path.

HLS streams need `ffmpeg` on `PATH` (`ffmpeg -version`); `/api/public/status`
reports it as `pipeline.hls.ffmpeg`. A site that keeps its file on an off-site
host (cosplaytele links every post to GoFile, for example) has no player to
read, so the row lands in `external` with the links stored instead of failing.

## Recovery

A row whose upload stops moving is not left holding the disk: `maintenance.py`
retries it while `upload_max_attempts` allows, then marks it failed so the purge
pass takes the bytes back (`upload_stale_minutes`, default 90). Downloads that
are waiting out a backoff do not hold a queue slot either, so a blocked item
cannot stall the whole pipeline.


Three things keep the archive alive when a hoster dies or a copy is lost:

- **Host rotation.** `hosts.audit()` probes every configured host; a host that
  cannot be reached is marked down for `host_down_minutes` and dropped from
  `upload_targets`, so uploads fail fast instead of retrying a dead API. Rate
  limits pause a host separately (`*_pause_until`). `GET /api/hosts` shows
  `configured`, `active`, `paused` and `down` per host.
- **Mirror restore.** A repair job (`reason: repair`) resolves a direct link
  from a hoster that still serves the row (`hosts.mirror_sources`, Streamtape
  first) and uploads those bytes to the missing host. This is how a purged row
  comes back without the original page.
- **Hourly backup.** `backup.py` snapshots the database with SQLite's backup
  API, adds `settings.json` (secrets included) and a `manifest.json`, encrypts
  the tarball with AES-256 and force-pushes it to the `backup` branch of
  `backup_repo`. Bundles stay in `$OV_HOME/backups`; the key lives in
  `$OV_HOME/backup_passphrase` (mode 600) or `backup_passphrase`.
  `GET /api/backup/status` reports the last bundle, `POST /api/backup/run`
  builds one now.

Restore:

```bash
openssl enc -d -aes-256-cbc -pbkdf2 -in onionvault-<stamp>.tar.gz.enc \
  -out ov.tar.gz -pass env:OV_BACKUP_PASSPHRASE
tar xzf ov.tar.gz          # ov.db, settings.json, manifest.json
```

## Quality rules

- Tube sites (PornHub, XVideos, XNXX, xHamster, ...) always go through yt-dlp,
  which negotiates the real ladder; a downloaded file whose duration is under
  half the page duration, or four times smaller than the page size hint, is
  rejected as a preview and the next path runs.
- Pages that only link a file host (GoFile, PixelDrain, MEGA, MediaFire, often
  behind `ouo.io`) raise `OffsiteOnly`; the row becomes `external` with the
  links recorded instead of retrying forever. `GET /api/public/...` callers see
  no stream for those, and the dashboard lists them separately.

## Worker protocol

Any machine can pull work instead of running loops locally:

```
POST /api/worker/claim          {node}          -> one job or 204
POST /api/worker/heartbeat      {job_id, node, progress...}
POST /api/worker/complete       {job_id, local_path|size|duration}
POST /api/worker/remote-complete {job_id, host, remote_id, url, ...}
POST /api/worker/fail | /defer  {job_id, error}
```

All of them need `x-worker-token`. Each claim/heartbeat registers the node, so
`GET /api/nodes` lists who is working and whether it is still talking (the
dashboard "Workers" tab also links the VPS console via `vps_novnc_url`). The token is `OV_WORKER_TOKEN` when set,
otherwise read from `$OV_HOME/worker_token` (auto-generated, 64 hex chars). The
control plane returns the per-host upload config in the claim response, minus
hosts that are paused or unconfigured.

## Browser console

`deploy/console.sh start` installs Xvfb, x11vnc and the noVNC client bundle under
`$OV_HOME/novnc`, then runs a desktop on `:99` with VNC on `127.0.0.1:5900`. The
control plane serves it at `/console/vnc.html` and proxies
`/console/websockify` to that port, so a browser can drive the machine without a
second open port. Only a signed-in dashboard, or a probe from loopback, may open
the WebSocket.

There is no separate VNC password: `x11vnc` runs with `-nopw` and `-localhost`,
so the only way in is the dashboard login that gates `/console`. The dashboard
password lives in `$OV_HOME/admin_password.txt` (rotate it from Settings).

`GET /api/vps` reports the whole path: control plane, page, WebSocket upgrade and
whether a real VNC server answered (`console_live`, read from the `RFB` banner).
A page that loads but never upgrades is the failure worth catching, so the probe
checks the handshake rather than the HTTP status.

## Web Bot Auth

Every outbound fetch is signed with Ed25519 over `@authority` and
`signature-agent` (RFC 9421 / draft-meunier-web-bot-auth):

```
Signature-Agent: "https://<public_base_url>"
Signature-Input: sig1=("@authority" "signature-agent");created=...;keyid="...";alg="ed25519"
Signature: sig1=:<base64>:
```

The key is generated once at `$OV_HOME/bot_key.pem` (mode 0600) and its public
half is served at `/.well-known/http-message-signatures-directory`, so a host
that trusts the key can let the crawl through instead of showing a challenge
page. `bot_auth_enabled` turns it off; it is skipped automatically until
`public_base_url` is an `https://` address. `GET /api/bot-auth` shows the key id,
the directory URL and a signed sample.

## Public API

`/api/health`, `/api/public/catalog`, `/api/public/catalog/meta`,
`/api/public/catalog/{id}`, `/api/public/status`, `/api/public/thumb/{id}`,
`/api/public/stream/{id}`, `/api/public/upvid/{id}`,
`/api/public/embed/{id}/{slot}` (1 doodstream, 2 streamtape, 3 upvid, 4 third host).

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

No network: `tests/helpers.py` spins a threaded mock server for the source sites
and all four hosters, plus a Turso pipeline mock. `tests/test_stress.py` runs the
concurrency probes — eight workers claiming one batch (a job is handed out
exactly once), eight refills at once (the queue never exceeds its cap), four
downloads against a two-file budget (the disk never exceeds it), and parallel
readers on the catalogue API.

The suite covers the DB, page parsing, adapters, downloads, hosters, the upload
pipeline, storage budget, auth, maintenance, cloud sync, the HTTP API, the
browser sniffer, encrypted backup/restore, host rotation, mirror restore and
off-site link handling.

## Deploy

- `deploy/sandbox.sh {start|stop|restart|status}` runs the control plane here
  (`OV_HOME` defaults to `.runtime/ov`); it starts a detached session so a
  tool-killed shell does not take the pipeline down with it.
- `deploy/remote-worker.sh {start|stop|status|build}` builds the Go worker and
  keeps it attached as a node; it survives a control-plane restart instead of
  exiting on the first refused connection.
- `deploy/console.sh {start|stop|status}` runs the noVNC desktop. It needs
  `xvfb` and `x11vnc` on `PATH` (`apt-get install -y xvfb x11vnc`); a refreshed
  image loses them while `$OV_HOME/novnc` survives, so the page keeps loading
  while no VNC server answers until they are installed again. `ffmpeg` matters
  the same way: without it every HLS job fails with "ffmpeg missing, a playlist
  is not a video", so check `command -v ffmpeg x11vnc` after any image refresh.
- `deploy/run.sh` starts the process in the foreground from any checkout.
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
