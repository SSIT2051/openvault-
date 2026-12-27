# 1. OBJECTIVE

Stop the public player from showing dead hoster players, ad walls and "The player didn't load", by returning **only the sources that actually hold each specific video** and playing those copies **directly** instead of embedding the hoster's ad-laden player. Fix the small/portrait video sizing. Make the download stage consume the crawled media index **serially, in crawl order**. Add a temporary relay where a **GitHub Actions runner downloads the file**, the file is handed over through the public GitHub repo, and the **VPS uploads it to the hosters** (the sandbox stops being the download machine).

# 2. CONTEXT SUMMARY

## What exists today

- **Public site** (`cloudflare/web/index.html`, `app.js`, `style.css`) is a static Pages app. It reads the catalogue from the Worker `cloudflare/worker/index.js` (`onionvault-api.pns2051gaimer.workers.dev`), which reads Turso (or Supabase) and the control-plane origin.
- **Player today** (`cloudflare/web/app.js`):
  - `MIRROR_SLOTS` is a universal, hard-coded list of five hosters (`hd1` Byse, `hd2` Streamtape, `hd3` AnonMP4, `hd4` UpVid, `hd5` Doodstream).
  - `mirrors(item)` includes every slot whose `hdN_embed` is non-empty. The API builds those slots from catalogue columns, not from a live copy check, so a deleted/processing copy is still advertised.
  - `play()` loads the hoster page in an **unsandboxed iframe**; the 15-second `frameTimer` auto-advances, and `settleAllMirrors()` shows "None of the mirrors would play". A stale/dead/ad-walled hoster page is therefore what the viewer sees first.
- **No ad-blocking code exists.** A repository-wide search for `adblock|ad-block|ad_block` only matches the substring inside `upload_blocked` (status fields). The observed error is the hoster's own player/ad wall, not our code.
- **Source of truth**: SQLite `media` and `media_hosts` (`onionvault/db.py`). `media_hosts.status` is `uploaded|failed|skipped|lost`; `remote_id` and `url`/`embed` are stored per host. `cloud.py` copies those rows to Turso/Supabase; `cloudflare/worker/index.js` and `api.py::_public_item` rebuild `hdN_*`.
- **Host capabilities**:
  - Byse: `stream_url(remote_id)` returns a short-lived signed playback URL; `copy_alive()` exists.
  - Streamtape: `download_url(remote_id)` resolves the watch page's direct link; `copy_alive()` exists.
  - UpVid: `url` is already a plain CDN mp4; `copy_alive()` exists.
  - AnonMP4: `copy_alive()` exists, but no `stream_url()` yet (page/embed only).
  - Doodstream: embed only (captcha/download page); no direct playback and no `copy_alive()`.
- **Crawl and download**:
  - `crawler.py` stores discovered pages in `media` (AUTOINCREMENT `id` is the discovery order).
  - `db.queue_downloads()` currently enqueues pending rows **round-robin by site place**, not in discovery order, and `claim_job()` hands the oldest queued job to any node.
  - `download_workers` defaults to 2, so two downloads run at once. `sequential_mode` exists but is opt-in.
- **Worker/relay foundation**:
  - `api.py` exposes `POST /api/worker/{claim,heartbeat,complete,remote-complete,fail,defer,resolve}`.
  - `worker/` is a Go data plane (`RunJob`) that claims a `download` job, downloads with yt-dlp/direct HTTP, probes with ffprobe, uploads to every host in the claim, and calls `/api/worker/remote-complete`.
  - `deploy/remote-worker.sh` builds/starts one Go worker on a VPS with an `OV_WORKER_TOKEN`.
  - `deploy/sandbox.sh restart` is the safe control-plane reload (`OV_HOME=/workspace/project/.runtime/ov`).

## Working assumptions (confirm before build)

1. "The players are still giving this error / remove the adblocking" means the **hoster embed's ad wall or "The player didn't load"**, not a feature of our code. The fix is to stop embedding hoster players and play direct streams where the hoster exposes one.
2. "Small video prob" means **portrait/vertical videos look tiny inside the fixed 16:9 player stage**. If it instead means short clips are rejected by `min_upload_seconds`, the same plan adds a separate small fix (see step 9).
3. "Serially with the crawled files index list" means **one download at a time globally**, in the order the crawler discovered the media (the `media` index), rather than two workers and a per-site round-robin queue.
4. The GitHub repo `SSIT2051/dukzfufzqfueu3ufiux3q4ox3t4r6xt34ut4xctx3x4tizxt4xftw39-4tf9qx7346tf609q6qx-4xfx` is only a **transfer store**; the control-plane database remains the job queue and the crawl index.

## Decisions required (blocking)

- **Public repo + adult content**: GitHub's Acceptable Use Policies prohibit sexually explicit content, and release assets in a public repo are publicly downloadable. Uploading clips there risks the repo/account being removed. The plan implements a switchable `relay_backend` (`github` | `r2` | `http`) so the same queue/worker protocol can move to a private repo, Cloudflare R2 or an S3 bucket without a rewrite. **Recommended**: private repo + PAT, or R2 presigned URLs. If the public repo is still required, confirm that risk is accepted.
- **GitHub release asset cap**: one asset is capped at **2 GiB** (verify current limit). Files above `relay_max_asset_gb` must fall back to a direct VPS download, not be chunked in this pass.
- **Workflow location**: a workflow only runs in the repo that contains it. The relay repo must contain `.github/workflows/relay-download.yml` and a small `relay.py`. The code agent needs write access to that repo (or produce the files in `relay/` here for manual copy).

# 3. APPROACH OVERVIEW

## A. Player: per-video dynamic sources, direct playback, no iframes

1. **New source contract.** Every catalogue item gains a `sources` array built from the live `media_hosts` rows:
   `{host, slot, label, type: "video"|"external", playable, checked_at}`.
   `hd1_*` … `hd5_*` remain for backward compatibility, but they are only populated for sources that are `uploaded` **and** not known-dead.
2. **Liveness probe on open.** A new origin endpoint `GET /api/public/sources/{id}` checks each hoster copy with `client.copy_alive(remote_id)` (Byse, Streamtape, UpVid, AnonMP4), caches the answer for ~5 minutes, and returns only the sources that still exist. The Worker proxies this route so the browser never talks to the origin directly.
3. **Direct playback.** A new origin endpoint `GET /api/public/play/{id}/{slot}` resolves a fresh direct URL (`Byse.stream_url`, `Streamtape.download_url`, UpVid `url`; AnonMP4 only if a resolver is added) and 302s to it. The Worker already has `/api/public/play/{id}/{slot}` (`proxyStream`); the browser uses it as the `<video src>`. The hoster's player page is never loaded, so its ads, popups and anti-adblock walls never run.
4. **No iframe, no auto-advance timer.** `app.js` renders the server-provided `sources`, plays direct sources in the existing `<video>`, and shows non-direct copies as plain "Open on host" links. The `frameTimer`/`settleAllMirrors` error banner is removed. A real `video.onerror` advances to the next live source; when none is left the page says "No working source right now" and offers the external links.
5. **Responsive stage.** `loadedmetadata` sets `--player-ar` from `videoWidth/videoHeight`; `.player-stage` uses `aspect-ratio: var(--player-ar, 16/9)` with `max-height: 80vh` and the video uses `object-fit: contain`. Portrait clips fill the height instead of sitting small in a 16:9 box.

## B. Serial crawl index

1. Add `media.crawl_seq` assigned from a monotonic counter at insert time; backfill existing rows from `id`. The crawler's discovery order becomes explicit and stable.
2. `queue_downloads()` takes a job kind and orders by `crawl_seq` (fallback `id`), never the per-site round-robin.
3. `claim_job()` refuses a second running download when `download_serial` is on (one active download across every node, not one per node).
4. Add `GET /api/crawl/index?limit=N` (admin) so the ordered index is inspectable and the relay workflow/test can mirror it.
5. Fix `trim_jobs()` so a serial queue keeps the **head** (oldest crawl entries), not the newest tail.

## C. GitHub Actions download relay

Pipeline: `github_download` (GHA) → `stage` (control plane) → `relay` (VPS uploader) → `remote-complete`.

1. When `download_via_github` is on, `queue_downloads()` enqueues pending rows as `github_download` (and local-only site rows as ordinary `download`, because GHA cannot use the sandbox's browser/clearance).
2. The relay repo workflow claims one `github_download` job, calls `/api/worker/resolve` for stream candidates, downloads with yt-dlp/ffmpeg, verifies size/duration, uploads the file as a **GitHub Release asset**, then calls `POST /api/worker/stage` with the asset URL, size, duration, sha256 and dimensions.
3. `stage` marks the media `downloaded`, records `staged_*` fields, and enqueues one `relay` job with the asset URL, sha256 and metadata. No local file is required on the control plane.
4. A VPS relay worker (Go worker in `-kind relay` mode) fetches the asset, verifies sha256/size with ffprobe/ffmpeg already installed, uploads to every configured hoster with the existing loop, and calls `/api/worker/remote-complete`; the control plane clears `staged_*` and purges or marks the row.
5. On GHA failure, `/api/worker/fail` retries; after `github_max_attempts` the job is re-queued as an ordinary `download` for a VPS downloader (fallback). Files over the asset cap take the same fallback.
6. Asset cleanup: the VPS deletes the release asset after a successful relay when it has a token; a scheduled `relay-cleanup.yml` deletes any asset older than `relay_retention_hours` as a backstop.

Why this shape: it reuses the existing claim/complete protocol and Go worker instead of inventing a second control plane, keeps the repo as pure transfer, and leaves a single setting (`download_via_github`, `relay_backend`) to turn the whole relay off.

# 4. IMPLEMENTATION STEPS

## Phase 1 — Pin the diagnosis (small, before code)

**Step 1. Capture the exact failure**
- Goal: prove which source is failing and why, so the fix is not guesswork.
- Method: open an item in devtools; record the iframe URL and the hoster message; call the origin `/api/public/embed/{id}/{slot}` for each slot and note 302 targets; check `media_hosts.status` for that row. Save the row id and the failing host in the plan/PR notes.
- Reference: `onionvault/api.py::public_embed`, `onionvault/db.py::hosts_for`.

**Step 2. Add a feature flag for rollback**
- Goal: ship direct playback without losing the old path in one deploy.
- Method: add `player_mode` (`direct` default, `embed` fallback) and `download_serial` (`true` default), `download_via_github` (`false` default), `relay_backend` (`github`) to `DEFAULTS` and `SECRET_KEYS` as needed.
- Reference: `onionvault/config.py::DEFAULTS`, `SECRET_KEYS`.

## Phase 2 — Data model for live sources and the serial index

**Step 3. Local schema migration**
- Goal: store per-copy playback health and the relay staging fields.
- Method: in `Db.init_schema()`, add columns when missing:
  - `media.crawl_seq INTEGER NOT NULL DEFAULT 0`
  - `media.staged_url TEXT`, `staged_at TEXT`, `staged_sha256 TEXT`, `staged_size INTEGER`, `staged_node TEXT`
  - `media_hosts.playable INTEGER NOT NULL DEFAULT -1`, `media_hosts.checked_at TEXT NOT NULL DEFAULT ''`
  - indexes `idx_media_crawl_seq`, `idx_jobs_kind_status` already exists.
  - Backfill `crawl_seq = id` once; assign new values atomically in `add_media()` (`COALESCE(MAX(crawl_seq),0)+1` inside the insert transaction).
- Reference: `onionvault/db.py::SCHEMA`, `init_schema`, `add_media`, `set_host`, `hosts_for`.

**Step 4. Extend `set_host`/cloud row shape**
- Goal: a copy's liveness travels with the mirror.
- Method: `set_host(..., playable=-1, checked_at="")`; include them in the upsert. `CloudSync.cloud_row()` writes `sources_json` (JSON array of uploaded copies with `host`, `slot`, `type`, `playable`, `checked_at`). Keep it small (one row per media). `_local_row` ignores it on import; `import_hosts` can seed `playable` from it if desired.
- Reference: `onionvault/db.py::set_host`, `onionvault/cloud.py::HOST_COLUMNS`, `cloud_row`, `_local_row`, `import_hosts`.

**Step 5. Cloud migration for `sources_json`**
- Goal: Worker reads the new field without a schema error.
- Method: add `ALTER TABLE onionvault_media ADD COLUMN sources_json TEXT` to Turso and Supabase before deploying the Worker; add a small `deploy/add_sources_column.py` (or extend `bootstrap_turso.py`) that is idempotent. Update `TURSO_FIELDS` and Supabase `select` lists in the Worker.
- Reference: `cloudflare/worker/index.js::TURSO_FIELDS`, `cloud.py::Supabase`, `Turso`.

## Phase 3 — Per-video source selection and direct playback

**Step 6. Host resolver contract**
- Goal: one uniform way to ask "does this copy still exist, and can it play directly?".
- Method:
  - Add `HostClient.stream_url(remote_id, *, viewer_ip="") -> str` (default `""`).
  - Byse: adapt existing `stream_url`; pass the viewer IP when available.
  - Streamtape: return `download_url(remote_id)`.
  - UpVid: return the stored direct `url`.
  - AnonMP4: add a resolver only if its page/API exposes a direct file (verify first); otherwise return `""` and mark the source `external`.
  - Doodstream: return `""` (embed only).
  - Add `hosts.live_sources(db, settings, media, viewer_ip="")` returning `{host, slot, type, playable, direct, checked_at}`. It calls `copy_alive()` for uploaded copies with a short timeout, treats `None` as "unknown but not dead", and records `playable`/`checked_at` via `set_host`.
- Reference: `onionvault/hosts/base.py`, `byse.py`, `streamtape.py`, `upvid.py`, `anonmp4.py`, `doodstream.py`, `hosts/__init__.py`.

**Step 7. Extend the public item contract**
- Goal: the API says exactly which sources this video has.
- Method: in `_public_item()`, keep the existing `hdN_*` keys but only fill them for `status == "uploaded"` and `playable != 0`. Add:
  ```json
  "sources": [
    {"host":"byse","slot":1,"label":"HD 1 · Byse","type":"video",
     "playable":true,"checked_at":"...","open":"/api/public/embed/7/1",
     "play":"/api/public/play/7/1"}
  ]
  ```
  Use stored `sources_json` when present (Turso/Worker path); otherwise derive from `media_hosts` (origin path). Never invent a slot the row does not have.
- Reference: `onionvault/api.py::_public_item`, `cloudflare/worker/index.js::publicItem`.

**Step 8. New origin endpoints**
- Goal: live per-video source check and direct playback.
- Method:
  - `GET /api/public/sources/{media_id}` → `hosts.live_sources(...)`, with a 300-second in-process cache keyed by media id; return `{"sources":[...],"checked_at":...}`.
  - `GET /api/public/play/{media_id}/{slot}` → map slot to host, resolve `stream_url`/`download_url`, 302; 404 with a JSON reason when the hoster has no direct URL. Forward the viewer IP from `CF-Connecting-IP`/`X-Forwarded-For` (Worker adds it) for Byse's signed link.
  - Keep `public_embed` for old links; it is no longer used by the player.
- Reference: `onionvault/api.py::public_embed`, `public_stream`, `public_upvid`.

**Step 9. Small/portrait video fix**
- Goal: portrait and small clips fill the stage.
- Method:
  - `app.js`: on `loadedmetadata`, set `stage.style.setProperty('--player-ar', `${video.videoWidth} / ${video.videoHeight}`)`; reset on close.
  - `style.css`: `.player-stage { aspect-ratio: var(--player-ar, 16/9); max-height: 80vh; }`, `.player-video { object-fit: contain; }`, `.player-shell { max-height: calc(100vh - 40px); }` already exists.
  - If the intended "small video" is short clips: change `min_upload_seconds` default from 45 to a smaller/configurable value (e.g. 8) and make the check per-host rather than global; add a test. Confirm which interpretation applies.
- Reference: `cloudflare/web/app.js::play`, `cloudflare/web/style.css` player block, `config.py::min_upload_seconds`, `api.py::public_upload`.

**Step 10. Frontend rewrite**
- Goal: dynamic sources, no iframe, no fake error state.
- Method:
  - Delete `MIRROR_SLOTS` and `mirrors()`'s fixed list; build buttons from `item.sources`.
  - On `showPlayer(item)`: render `item.sources` immediately; fetch `/api/public/sources/{id}` via the Worker; merge `playable` and remove dead sources; if the active one vanished, pick the first live.
  - `play(source)`: always use `<video src={API + source.play}>`; on `error`, advance to the next live source. Remove `frameTimer`, the 15s timeout and the `settleAllMirrors` "None of the mirrors" banner; replace with an inline "No working source right now" plus external `open` links.
  - Keep `player-open` as a plain external link, `target=_blank`, `rel=noreferrer`.
  - Bump the cache-busting query strings in `index.html` (`style.css?v=12`, `app.js?v=20`).
  - If `player_mode=embed`, keep the old iframe path behind the flag for one release.
- Reference: `cloudflare/web/app.js`, `cloudflare/web/index.html`, `cloudflare/web/style.css`.

**Step 11. Worker changes**
- Goal: the edge serves the new contract and proxies the new routes.
- Method:
  - `TURSO_FIELDS`/Supabase select add `sources_json` and the runtime status columns already used.
  - `publicItem(row)`: parse `sources_json`; produce `item.sources`; only set `hdN_*` for live sources; keep a column-derived fallback for old rows.
  - Add `GET /api/public/sources/{id}`: proxy to `${origin}/api/public/sources/{id}`; on origin failure return `item.sources` from the catalogue with `"source":"catalogue"` and `x-onionvault-live-error`, never a 500.
  - `/api/public/play/{id}/{slot}` already routes to `proxyStream`; ensure `proxyStream` passes `cf-connecting-ip` as `x-onionvault-viewer` to the origin and keeps `Range`/`If-Range`.
  - Bump the catalogue cache key version when the shape changes.
- Reference: `cloudflare/worker/index.js::publicItem`, `proxyStream`, `cacheKey`.

## Phase 4 — Serial crawl index

**Step 12. Serial queue**
- Goal: one download at a time, in discovery order.
- Method:
  - `queue_downloads(limit, kind="download", only_local=False)`: insert `kind`, order by `m.crawl_seq, m.id`; when `download_via_github`, use `github_download` for non-local rows and `download` for `local_only` sites.
  - `claim_job()`: when `download_serial` is on and kind is `download`/`github_download`, add `AND (SELECT COUNT(*) FROM jobs WHERE kind=? AND status='running') = 0`.
  - `_desired_counts()`: keep `download: 1` when serial; document that remote nodes also obey the claim gate.
  - `trim_jobs()`: for serial kinds, delete the **newest** excess, keeping the oldest crawl entries.
  - Add `GET /api/crawl/index?limit=N` (admin) returning ordered `id, crawl_seq, status, title, page_url, source`.
- Reference: `onionvault/db.py::queue_downloads`, `claim_job`, `trim_jobs`, `pipeline.py::_desired_counts`, `api.py`.

**Step 13. Maintenance/tick visibility**
- Goal: the queue state is observable and cannot silently double.
- Method: include `crawl_seq` and the chosen job kind in `GET /api/queue`/`/api/status`; add `github_download` and `relay` to `JOB_KINDS`; add a dashboard row for each. Keep `max_download_queue` as the cap.
- Reference: `onionvault/db.py::JOB_KINDS`, `job_counts`, `api.py::queue`, `static/app.js`/dashboard.

## Phase 5 — GitHub Actions download relay

**Step 14. Job kinds and control-plane staging**
- Goal: GHA and VPS have explicit jobs and the control plane never needs the file.
- Method:
  - `JOB_KINDS` add `github_download`, `relay`.
  - `POST /api/worker/stage` (JSON): auth with the relay token; validate the job is `github_download`, verify `asset_url` host is the configured GitHub host and path contains `/releases/download/`; update media `status="downloaded"`, `local_path=""`, `staged_*`, and `db.enqueue("relay", media_id, {staged_url, sha256, size, duration, title, asset_name})`; `job_done`.
  - Idempotency: if the media already has the same `staged_sha256`, do not enqueue a second relay.
  - `remote-complete`: for a `relay` job, after `_maybe_purge`, clear `staged_url/at/sha256/size/node` and record `relay_done_at` (new media column or event meta).
  - `worker_claim` returns `staged_url` only for `relay` jobs (from the job payload), never for the catalogue.
- Reference: `onionvault/api.py::worker_claim`, `worker_complete`, `worker_remote_complete`, `onionvault/db.py::enqueue`, `JOB_KINDS`.

**Step 15. GHA fallback and limits**
- Goal: GHA does not become a new bottleneck.
- Method:
  - Settings: `download_via_github`, `github_max_attempts` (2), `relay_max_asset_gb` (1.9), `relay_retention_hours` (72), `github_relay_repo`, `github_relay_node`, `github_relay_token` (secret, only for VPS cleanup).
  - On `stage` rejection (asset too large) or after `github_max_attempts`, call `db.job_pin_local`? No: re-enqueue as ordinary `download` for a VPS node with `payload={"reason":"relay-fallback"}`; do not pin to the sandbox.
  - If the origin cannot resolve a stream, the workflow still tries yt-dlp on `page_url`; failures are reported with `/api/worker/fail` and retry/defer semantics.
- Reference: `onionvault/api.py::worker_fail`, `db.job_fail`, `job_defer`, `config.py`.

**Step 16. Go worker relay mode**
- Goal: VPS fetches the staged asset and uploads without downloading from the site again.
- Method:
  - `worker/control.go`: `Job.Payload` already carries `staged_url`; add `StagedURL`, `SHA256`, `Size` parsing.
  - `worker/job.go`: `Download()` gains a `stagedURL` argument; when set, `fetchFile` the asset, verify `sha256` when given, skip yt-dlp. `RunJob` handles `job.Kind == "relay"` with the same probe/upload/remote-complete path; after success, optionally DELETE the release asset via GitHub API when `OV_RELAY_DELETE_TOKEN`/repo are set.
  - `main.go`/`deploy/remote-worker.sh`: support `OV_KIND=relay` and a separate pid/log (`worker-relay.pid`, `worker-relay.log`); start both a download-fallback worker and a relay worker on the VPS.
- Reference: `worker/job.go`, `worker/control.go`, `worker/main.go`, `deploy/remote-worker.sh`.

**Step 17. Relay repo workflow and scripts**
- Goal: a public-repo-safe downloader that only claims, downloads, uploads an asset and reports.
- Method: create `relay/.github/workflows/relay-download.yml`, `relay/.github/workflows/relay-cleanup.yml`, `relay/relay.py`, `relay/README.md` in this repo (then mirror to `SSIT2051/dukz...`).
  - Trigger: `schedule: "*/15 * * * *"` + `workflow_dispatch`; `concurrency: group: ov-relay, cancel-in-progress: false`; `timeout-minutes: 350`; `permissions: contents: write`.
  - Steps: checkout; install `ffmpeg` + `yt-dlp`; run `relay.py` which loops up to `RELAY_JOBS_PER_RUN` (default 4): claim `github_download` → `/api/worker/resolve` → download with yt-dlp (master first) → `ffprobe` guard → `gh release upload`/REST asset upload to a per-run release `relay-<run_id>` → `POST /api/worker/stage`; on failure `POST /api/worker/fail`.
  - Free disk first (`rm -rf /usr/share/dotnet /opt/ghc /usr/local/lib/android ...`), enforce `relay_max_asset_gb`, delete the local file after upload.
  - `relay-cleanup.yml`: hourly, delete release assets older than `relay_retention_hours` and empty releases; this is the backstop if the VPS cannot delete.
- Reference: new `relay/` directory; `README.md` in the relay repo.

**Step 18. Dashboard and operator controls**
- Goal: the relay is visible and stoppable.
- Method: show `github_download`/`relay` counts, `staged_*` rows and age, last GHA/stage/relay event, and a "Relay on/off" toggle backed by `download_via_github`. Add `GET /api/relay/status` (queued, staged, oldest asset age, last stage, last relay, backend) and a `POST /api/relay/cleanup` that only marks stale staged rows for retry.
- Reference: `onionvault/static/app.js`, `onionvault/static/dashboard.html`, `api.py`.

## Phase 6 — Deployment order

**Step 19. Ship in this order**
1. Local schema + cloud `sources_json` migration (no UI change).
2. Origin `sources`/`play` endpoints + Worker `sources` contract (old UI ignores extras).
3. New `app.js`/`index.html`/`style.css` (feature flag `player_mode=direct`; `embed` rollback).
4. Serial queue + `download_serial` (observe one running download).
5. Relay schema/endpoints/Go worker/`relay/` workflow; enable `download_via_github` last.
6. Set `local_workers_enabled=false` on the sandbox only after the VPS relay and fallback are proven; keep the control-plane API up.

**Step 20. Control-plane placement**
- Goal: direct playback must not depend on the sandbox being awake.
- Method: deploy the control plane to the always-on VPS (`deploy/onionvault.service`) and repoint the Worker KV origin (`/__origin`); keep the sandbox for crawler/browser work only. If the control plane stays on the sandbox, document that Byse/Streamtape direct playback needs it and UpVid is the only origin-independent source.
- Reference: `deploy/onionvault.service`, `deploy/sandbox.sh`, `cloudflare/worker/index.js::originBase`.

# 5. TESTING AND VALIDATION

## Unit and integration tests (pytest)

- **Sources contract**
  - `_public_item` with rows for only Byse+UpVid returns exactly two `sources`, no invented `hd3/hd4/hd5`; `hdN_*` still present for compatibility.
  - A row with `status="failed"` or `playable=0` is absent from `sources` and `hdN_*` is empty.
  - Old rows without `sources_json` still produce the column-derived list.
- **Liveness**
  - `hosts.live_sources` with fake clients: `copy_alive=True/False/None` → included/excluded/included-unknown; `checked_at` written; cache returns the same within 300s.
  - AnonMP4/Doodstream without a `stream_url` are returned as `type="external"`, not `video`.
- **Direct play**
  - `GET /api/public/play/7/1` with a fake Byse returns 302 to the signed URL and passes the viewer IP.
  - No direct resolver → 404 JSON, not a 500.
- **Serial order**
  - Seed three pending rows with `crawl_seq` 30/10/20; `queue_downloads` enqueues 10,20,30; `claim_job` twice with serial on starts exactly one running download.
  - `trim_jobs` keeps the lowest `crawl_seq` entries.
- **Relay**
  - `POST /api/worker/stage` with a valid GitHub asset URL marks media downloaded, writes `staged_*`, enqueues one `relay`; a repeat with the same sha is a no-op.
  - Bad host/scheme/asset path → 400; wrong job kind → 409; missing job → 404.
  - `remote-complete` for a relay job updates hosts, clears `staged_*`, and calls `_maybe_purge` once.
  - `github_download` jobs are not claimable by a non-GHA node; `relay` jobs are not claimable by the download worker.
- **Cloud**
  - `cloud_row` writes a valid `sources_json`; `import_hosts` round-trips; Turso/Supabase mocks accept the new column.

## Go tests

- `go test ./...` in `worker/` with:
  - `Download` from a staged URL writes the file and verifies sha256; a mismatch fails without uploading.
  - A `relay` claim with `staged_url` skips yt-dlp and reaches `RemoteComplete`.
  - Existing direct/yt-dlp tests still pass.

## Workflow/static validation

- Parse both workflow YAML files with Python `yaml.safe_load`; run `actionlint` if available.
- `relay.py` dry-run against the mock control plane (`tests/helpers.py` or a stub) for claim, no-job, resolve-failure, stage and fail paths.
- `python -m pytest -q` must stay green (currently 96+ tests); no test may perform network.

## End-to-end validation (staging)

1. Seed one real media row with Byse, Streamtape and UpVid copies; open it:
   - Network shows only `/api/public/sources/{id}` and `/api/public/play/{id}/{n}`; no hoster iframe request.
   - Each button plays in the `<video>` element; killing a hoster copy removes its button after the next check.
   - A portrait clip fills the stage height; a landscape clip stays 16:9.
2. Serial: add three pending rows; `GET /api/queue` shows exactly one `running` `download`; the IDs advance in `crawl_seq` order.
3. Relay: dispatch `relay-download.yml` with `RELAY_JOBS_PER_RUN=1`; confirm:
   - A release asset appears in the relay repo for the media id.
   - `GET /api/queue` shows one `relay` job and the media has `staged_*`.
   - The VPS `worker-relay.log` downloads the asset, uploads to at least two hosters, and `remote-complete` clears `staged_*`.
   - The asset is deleted (or the cleanup workflow deletes it within the retention window).
   - Public item shows the new hoster source and plays it.
4. Fallback: force a GHA failure/oversize; confirm the job is re-queued as ordinary `download` and a VPS worker takes it.
5. Origin fallback: stop the origin; catalogue still loads from Turso; `/api/public/sources/{id}` returns catalogue sources with `x-onionvault-live-error`; UpVid direct playback still works; Byse/Streamtape show the "Open on host" fallback.
6. Reload: `deploy/sandbox.sh restart`; health 200; Workers/VPS nodes re-register; no duplicate jobs.

## Success criteria

- No catalogue item advertises a source whose copy is gone or not ready.
- The player never loads a hoster iframe in `direct` mode; no "The player didn't load" and no ad wall is shown by our player.
- Portrait/small videos are visibly larger (stage follows the video aspect ratio).
- One download runs at a time in crawl order; queue state shows `github_download`/`relay`.
- A GHA run can move one file to the VPS and the VPS can publish it without the sandbox storing the file.
- Full pytest and Go suites pass; relay assets are cleaned up; rollback is a settings change (`player_mode=embed`, `download_via_github=false`).

