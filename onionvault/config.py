"""Runtime settings: defaults, typed access, and filesystem layout."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

GB = 1024**3

DEFAULTS: dict[str, Any] = {
    # general
    "site_name": "OnionVault",
    "user_agent": ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0 Safari/537.36"),
    "http_timeout": 30,
    "download_stall_seconds": 300,
    # A multi-gigabyte upload to a slow hoster needs more than the request
    # timeout: the socket must stay quiet this long before giving up.
    "upload_timeout_seconds": 300,
    "proxy": "",
    "clearnet_via_tor": False,
    "tor_socks": "socks5://127.0.0.1:9050",
    "crawl_delay_seconds": 0.5,
    "crawl_interval_minutes": 20,
    "login_max_failures": 5,
    "login_lockout_minutes": 10,
    # A repeated error is counted, not written again: one broken source site
    # used to bury the whole feed under five hundred identical lines.
    "event_collapse_minutes": 10,
    # Card pictures are fetched ahead of the first visitor rather than during
    # their request; the budget is wall clock, so a slow source cannot stall
    # the maintenance pass.
    "thumb_warm_enabled": True,
    "thumb_warm_rows": 80,
    "thumb_warm_seconds": 40.0,
    # Fault triage: a short model call turns "Expecting value" into a decision.
    "ai_triage_enabled": True,
    "gemini_api_key": "",
    "gemini_model": "gemini-3.1-flash-lite",
    "gemini_base_url": "",
    "ai_max_calls_per_hour": 40,
    "ai_cache_hours": 48,
    "ai_timeout_seconds": 15,
    # storage
    "storage_budget_gb": 19.0,
    # Never promised to a download: the disk still has to hold logs, the DB and
    # the ffmpeg scratch file while a file is being written.
    # Poster frames are copied to a Pages project so a card picture never waits
    # for the sandbox; `poster_publish_minutes` spaces the deploys out.
    # A Pornhub clip under five minutes is a trailer, and a clip that is not
    # pornography has no place here. `curation_dry_run` records the verdicts
    # without taking anything down, so the list can be read before it acts.
    "curation_enabled": True,
    "curation_dry_run": True,
    "curation_batch": 40,
    "curation_model": True,
    "curation_minutes": 10,
    "posters_enabled": True,
    "poster_publish_minutes": 15,
    "storage_headroom_gb": 1.0,
    "reservation_cap_gb": 3.0,
    # A download this big owns the disk: nothing else starts until it is done,
    # so an 18 GB row is not starved by a stream of 20 MB ones.
    "wide_download_share": 0.5,
    "min_free_gb": 1.0,
    "min_mirror_copies": "2",
    "download_reserve_gb": 1.5,
    # A download that cannot be admitted yet comes back quickly: the file that
    # blocks it is usually minutes from finishing, not hours.
    "storage_defer_seconds": 60,
    # Repairing a mirror by downloading the film again is the expensive path.
    # It waits until no new content is queued, and it never runs for the
    # fallback hosters, whose copies are the cheapest to lose.
    "repair_download_requires_idle": True,
    # Rebalancing spreads a title onto the hosters that are missing it, in the
    # cheapest order: Doodstream and Byse pull the link themselves, Streamtape
    # and UpVid need the bytes relayed, so the relay budget is what keeps the
    # uplink from being spent on copies nobody is waiting for.
    "rebalance_enabled": True,
    "rebalance_per_tick": 4,
    "rebalance_interval_seconds": 900,
    "rebalance_min_copies": 3,
    "rebalance_relay_mb": 1200.0,
    "rebalance_relay_max_mb": 800.0,
    # A row that exists only on Doodstream cannot be read back (Turnstile), so
    # it is downloaded again from the page it came from. That is a full crawl
    # plus a full download, hence one per pass by default.
    "rebalance_refetch": True,
    "rebalance_refetch_per_tick": 1,
    "ghost_part_hours": "6",
    "max_file_gb": 10.0,
    "delete_after_upload": True,
    # workers
    "local_workers_enabled": True,
    "autostart_pipeline": True,
    "crawl_workers": 2,
    "download_workers": 2,
    "upload_workers": 1,
    "monitor_workers": 1,
    "sequential_mode": False,
    "max_download_queue": 1000,
    "max_job_minutes": 120,
    "max_download_attempts": 3,
    # A site that mints a tracking token per visit stores the same video again;
    # this pass folds those rows back into one.
    "dedupe_minutes": 120,
    # An error page saved as .mp4 is a few kilobytes; nothing real is this small.
    "min_video_kb": 32,
    # Browser sniffing is the last resort before a download is called failed.
    # A download whose size is unknown still holds a slot in the budget.
    "download_reserve_mb": 256.0,
    # Turn a watch page into a direct manifest without a browser where the page
    # allows it: a plain fetch with the site's own referer is what players check.
    "resolver_enabled": True,
    "resolver_depth": 4,
    # A trailer is a real video file, so size alone never catches one. Anything
    # shorter than this is a preview of the film, not the film.
    "min_upload_seconds": 45,
    "min_upload_mb": 2.0,
    # Visitor uploads land on Streamtape and Doodstream only. 2 GB covers a
    # two-hour 720p film; the cap is here so the disk cannot be filled by one
    # request.
    "upload_max_mb": 2048,
    "upload_max_per_hour": 3,
    "sniffer_enabled": True,
    "sniffer_wait_ms": 15000,
    "sniffer_timeout_ms": 45000,
    "sniffer_retry_hours": 6,
    "job_lease_seconds": 300,
    # An upload that has not moved in this long is stuck, not slow.
    "upload_stale_minutes": 90,
    # How many repair downloads one row may spend before a source that no
    # longer yields a file is written off. Each is a full re-fetch.
    "max_repairs": 2,
    "upload_max_attempts": 3,
    "remote_download_limit": 4,
    "maintenance_interval_seconds": 60,
    # crawl defaults for new sites
    "default_depth": -1,
    "default_max_pages": 0,
    # hosters: slot order is priority order, cleanest player first
    "primary_host": "byse",
    "doodstream_key": "",
    "impersonate": "chrome",
    "validate_downloads": True,
    "min_duration_ratio": 0.95,
    "doodstream_api": "https://doodstream.com/api",
    "doodstream_folder_id": "",
    "doodstream_domain": "dood.watch",
    "doodstream_max_mb": "2000",
    "streamtape_login": "",
    "streamtape_key": "",
    "streamtape_api": "https://api.streamtape.com",
    "streamtape_domain": "streamtape.com",
    "upvid_key": "",
    "upvid_user": "",
    "upvid_pass": "",
    "upvid_api": "https://upvid.io/api",
    "upvid_domain": "upvid.io",
    "upvid_poll_seconds": "5",
    "upvid_process_minutes": "20",
    # third upload slot: any XFileSharing clone, set in the dashboard
    "hoster3_name": "",
    "hoster3_key": "",
    "hoster3_user": "",
    "hoster3_api": "",
    "hoster3_domain": "",
    "hoster3_embed": "",
    "hoster3_gofile": "0",
    "hoster3_provider": "",
    "hoster3_max_mb": "1500",
    "buzzheavier_api": "https://w.buzzheavier.com",
    "buzzheavier_domain": "buzzheavier.com",
    # Byse: the third hoster (slot 3) and its backup copy (slot 4)
    "byse_key": "",
    "byse_api": "https://api.byse.sx/v2",
    "byse_domain": "byse.sx",
    "byse_folder": "",
    "byse_max_mb": "",
    "byse_wait_seconds": "900",
    "byse_upload_retries": "2",
    "byse_poll_seconds": "5",
    "byse_backup_key": "",
    "byse_backup_folder": "",
    # the address another hoster can fetch a local file from
    "public_base_url": "",
    "pull_ttl_minutes": "180",
    # A resumed sandbox gets a new public hostname, so the address the Cloudflare
    # worker proxies and the cron keeper pings has to be republished on boot.
    "cloudflare_api_token": "",
    "cloudflare_account_id": "",
    "cloudflare_kv_namespace": "",
    # Web Bot Auth: sign every outbound fetch and publish the key on our domain
    "bot_auth_enabled": True,
    "bot_key_dir": "",
    "host_down_minutes": 60,
    "host_backfill_limit": 20,
    "host_repair_limit": 50,
    "poster_backfill_per_pass": 2,
    "mirror_backfill_limit": 4,
    "host_rate_limit_pause_minutes": 30,
    # A node quiet this long is reported once an hour; 0 turns the alarm off.
    "node_silent_minutes": 20,
    "auto_repair_minutes": 10,
    # housekeeping: fold rows that describe one file, retire copies the hoster lost
    "duplicate_cleanup": True,
    "duplicate_fold_limit": 10,
    "mirror_audit_per_pass": 4,
    "mirror_audit_cursor": 0,
    "mirror_audit_cursor_host": "",
    "jobs_keep": 400,
    # cloud mirrors
    "supabase_url": "",
    "supabase_key": "",
    "supabase_table": "onionvault_media",
    "supabase_project": "",
    "supabase_mgmt_token": "",
    "supabase_mgmt_url": "https://api.supabase.com",
    "turso_url": "",
    "turso_token": "",
    "sync_interval_minutes": 15,
    # hourly encrypted backup of database, settings and manifest
    "backup_enabled": True,
    "backup_interval_minutes": 60,
    "backup_branch": "backup",
    "backup_push": True,
    "backup_repo": "",
    "backup_passphrase": "",
    "backup_keep_local": 3,
    "backup_last_at": "",
    # remote workers / VPS
    "vps_novnc_url": "",
    "vps_label": "",
    "vps_status_url": "",
    "vps_worker_url": "",
    "vps_token": "",
    "vps_check_seconds": 300,
    # The cron keeper is what wakes a paused sandbox. Its copy of this box's key
    # goes stale whenever the sandbox is replaced, so the key is re-pushed when
    # the keeper stops recognising it.
    "keeper_url": "https://onionvault-api.pns2051gaimer.workers.dev",
    "keeper_script": "onionvault-api",
    "keeper_check_minutes": 5,
    # Cloudflare clearance earned by a real browser
    "clearance_minutes": 25,
    "chromium_path": "",
    "clearance_enabled": True,
    "sync_batch": 200,
    # auth
    "auth_username": "admin",
    "auth_password_hash": "",
    "auth_secret": "",
    "session_hours": 168,
}

SECRET_KEYS = frozenset(
    {
        "doodstream_key",
        "streamtape_key",
        "streamtape_login",
        "vps_token",
        "upvid_key",
        "upvid_pass",
        "hoster3_key",
        "byse_key",
        "byse_backup_key",
        "backup_passphrase",
        "supabase_key",
        "supabase_mgmt_token",
        "turso_token",
        "gemini_api_key",
        "ytdlp_cookies",
        "auth_password_hash",
        "auth_secret",
    }
)


def home_dir() -> Path:
    return Path(os.environ.get("OV_HOME", ".runtime/ov")).expanduser().resolve()


def db_path(home: Path | None = None) -> Path:
    return (home or home_dir()) / "ov.db"


def media_dir(home: Path | None = None) -> Path:
    return (home or home_dir()) / "media"


def ensure_dirs(home: Path | None = None) -> Path:
    root = home or home_dir()
    for sub in ("", "media", "logs"):
        (root / sub).mkdir(parents=True, exist_ok=True)
    return root


def as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def as_int(value: Any, default: int = 0) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def as_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


class Settings:
    """Typed view over the settings table: stored rows win, defaults fill gaps."""

    def __init__(self, db):
        self.db = db

    def all(self) -> dict[str, Any]:
        merged = dict(DEFAULTS)
        merged.update(self.db.setting_rows())
        return merged

    def public(self) -> dict[str, Any]:
        out = self.all()
        for key in SECRET_KEYS:
            out[key] = "***" if out.get(key) else ""
        return out

    def get(self, key: str, default: Any = None) -> Any:
        # OV_<KEY> wins so deploy scripts and tests can pin behaviour.
        env_key = f"OV_{key.upper()}"
        if env_key in os.environ:
            return os.environ[env_key]
        value = self.db.setting_raw(key)
        if value is not None:
            return value
        if key in DEFAULTS:
            return DEFAULTS[key]
        return default

    def bool(self, key: str) -> bool:
        return as_bool(self.get(key, DEFAULTS.get(key, False)))

    def int(self, key: str) -> int:
        return as_int(self.get(key, DEFAULTS.get(key, 0)))

    def float(self, key: str) -> float:
        return as_float(self.get(key, DEFAULTS.get(key, 0.0)))

    def str(self, key: str) -> str:
        value = self.get(key, DEFAULTS.get(key, ""))
        return "" if value is None else str(value)

    def set(self, key: str, value: Any) -> None:
        self.db.set_setting(key, value)

    def set_many(self, values: dict[str, Any]) -> None:
        self.db.set_settings(values)

    def budget_bytes(self) -> int:
        return int(self.float("storage_budget_gb") * GB)

    def capacity_bytes(self) -> int:
        """What downloads may occupy: the budget minus the headroom.

        With a 19 GiB budget and a 1 GiB headroom a single file may reserve 18 GiB,
        which is the point: the biggest row gets the disk, nothing else.
        """
        budget = self.budget_bytes()
        headroom = int(self.float("storage_headroom_gb") * GB)
        if budget <= 0:
            return 0
        # The headroom never eats more than a tenth of the budget: a 1 GiB test
        # budget must not lose half of itself to a 1 GiB headroom.
        return max(0, budget - min(headroom, budget // 10))

    def max_file_bytes(self) -> int:
        """One file can never reserve more than the capacity."""
        configured = int(self.float("max_file_gb") * GB)
        capacity = self.capacity_bytes()
        if configured <= 0:
            return capacity
        return min(configured, capacity)

    def min_free_bytes(self) -> int:
        return int(self.float("min_free_gb") * GB)

    def proxy_url(self) -> str:
        if self.bool("clearnet_via_tor"):
            return self.str("tor_socks")
        return self.str("proxy")


def dumps(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)
