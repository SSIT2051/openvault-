var __defProp = Object.defineProperty;
var __name = (target, value) => __defProp(target, "name", { value, configurable: true });

// src/index.js
import dashboardHtml from "./dashboard.html";
import loginHtml from "./login.html";
import dashboardCss from "./dashboard.css.txt";
import dashboardJs from "./dashboard.js.txt";
import { keeper } from "./keeper.js";
var FALLBACK_ORIGIN = "https://origin.invalid";
var DEFAULT_SUPABASE_URL = "https://juqofhvnnzhlewlhlkon.supabase.co";
var DEFAULT_TABLE = "onionvault_media";
var CORS = {
  "access-control-allow-origin": "*",
  "access-control-allow-headers": "*",
  "access-control-allow-methods": "GET,HEAD,POST,PUT,PATCH,DELETE,OPTIONS"
};
function json(data, status = 200, extra = {}) {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "content-type": "application/json; charset=utf-8", ...CORS, ...extra }
  });
}
__name(json, "json");
function sbConfig(env) {
  return {
    url: String(env.SUPABASE_URL || DEFAULT_SUPABASE_URL).replace(/\/$/, ""),
    key: env.SUPABASE_KEY || "",
    table: String(env.SUPABASE_TABLE || DEFAULT_TABLE)
  };
}
__name(sbConfig, "sbConfig");
async function sb(env, params, extraHeaders = {}) {
  const cfg = sbConfig(env);
  if (!cfg.key) throw new Error("SUPABASE_KEY is not configured");
  const qs = params instanceof URLSearchParams ? params.toString() : String(params || "");
  const resp = await fetch(`${cfg.url}/rest/v1/${cfg.table}?${qs}`, {
    headers: {
      apikey: cfg.key,
      authorization: `Bearer ${cfg.key}`,
      accept: "application/json",
      ...extraHeaders
    }
  });
  if (!resp.ok) throw new Error(`Supabase HTTP ${resp.status}`);
  return resp;
}
__name(sb, "sb");
async function sbRows(env, params, extraHeaders = {}) {
  const resp = await sb(env, params, extraHeaders);
  return { rows: await resp.json(), total: countFrom(resp), response: resp };
}
__name(sbRows, "sbRows");
function countFrom(resp) {
  const range = resp.headers.get("content-range") || "";
  const total = range.includes("/") ? Number(range.split("/").pop()) : NaN;
  return Number.isFinite(total) ? total : null;
}
__name(countFrom, "countFrom");
function tursoConfig(env) {
  return {
    url: String(env.TURSO_URL || "").replace(/\/$/, ""),
    token: env.TURSO_TOKEN || ""
  };
}
__name(tursoConfig, "tursoConfig");
function tursoReady(env) {
  const cfg = tursoConfig(env);
  return Boolean(cfg.url && cfg.token);
}
__name(tursoReady, "tursoReady");
function tArg(value) {
  if (value == null) return { type: "null" };
  if (typeof value === "boolean") return { type: "integer", value: value ? "1" : "0" };
  if (Number.isInteger(value)) return { type: "integer", value: String(value) };
  if (typeof value === "number") return { type: "float", value };
  return { type: "text", value: String(value) };
}
__name(tArg, "tArg");
function tCell(cell) {
  if (!cell || cell.type === "null") return null;
  if (cell.type === "integer") return Number(cell.value);
  if (cell.type === "float") return Number(cell.value);
  return cell.value;
}
__name(tCell, "tCell");
async function tursoQuery(env, sql, args = []) {
  const cfg = tursoConfig(env);
  if (!cfg.url || !cfg.token) throw new Error("Turso is not configured");
  const resp = await fetch(`${cfg.url}/v2/pipeline`, {
    method: "POST",
    headers: {
      authorization: `Bearer ${cfg.token}`,
      "content-type": "application/json"
    },
    body: JSON.stringify({
      requests: [
        { type: "execute", stmt: { sql, args: args.map(tArg) } },
        { type: "close" }
      ]
    })
  });
  if (!resp.ok) throw new Error(`Turso HTTP ${resp.status}`);
  const data = await resp.json();
  const item = (data.results || [])[0] || {};
  if (item.type === "error") throw new Error(String(item.error || "Turso query failed"));
  const body = (item.response || {}).result || {};
  const cols = (body.cols || []).map((c) => c.name);
  return (body.rows || []).map((row) => Object.fromEntries(row.map((cell, i) => [cols[i], tCell(cell)])));
}
__name(tursoQuery, "tursoQuery");
var TURSO_FIELDS = "id,title,tags,tags_canon,filename,source,page_url,size,duration,remote_views,remote_code,remote_url,streamtape_id,streamtape_url,upvid_id,upvid_url,upvid_page,upvid_thumb,vidmoly_id,vidmoly_url,vidmoly_embed,byse_id,byse_url,byse_embed,byse_backup_id,byse_backup_url,byse_backup_embed,url,thumb_url,thumb_splash,created_at";
// A row a curator took down keeps its links until the next sync, and one that
// was never a video can carry a stale code, so the status is checked as well.
var TURSO_PUBLISHED = "(status IS NULL OR status NOT IN ('rejected', 'invalid'))";
var TURSO_MEDIA_FILTER = `(remote_code IS NOT NULL AND remote_code != '' OR streamtape_id IS NOT NULL AND streamtape_id != '' OR upvid_id IS NOT NULL AND upvid_id != '' OR vidmoly_id IS NOT NULL AND vidmoly_id != '' OR byse_id IS NOT NULL AND byse_id != '' OR byse_backup_id IS NOT NULL AND byse_backup_id != '') AND ${TURSO_PUBLISHED}`;
// A ranked feed instead of "newest first": the home page drew its hero from
// the eight latest rows, and most of those carry no picture yet, so the slider
// showed two slides. Thumbs, mirrors, views and freshness are scored, and a
// daily seed keeps the order from freezing on the same rows for weeks.
// json_each raises on an empty string, and a row synced before the tag table ran
// still holds one; the guard keeps one bad row from failing a whole page.
var TAGS_JSON = "CASE WHEN json_valid(tags_canon) THEN tags_canon ELSE '[]' END";
var MIRROR_COUNT =
  "((streamtape_id IS NOT NULL AND streamtape_id != '') + (byse_id IS NOT NULL AND byse_id != '') + (upvid_id IS NOT NULL AND upvid_id != '') + (remote_code IS NOT NULL AND remote_code != ''))";
var TURSO_RANK = [
  "((thumb_url IS NOT NULL AND thumb_url != '') * 0.20)",
  `(MIN(1.0, ${MIRROR_COUNT} / 4.0) * 0.30)`,
  "(MAX(0.0, 1.0 - (julianday('now') - julianday(created_at)) / 30.0) * 0.40)",
  "((((id * 2654435761) + (CAST(strftime('%j', 'now') AS INTEGER) * 7919)) % 1000) / 1000.0 * 0.10)"
].join(" + ");
// "Top picks" is the same score with the mirror set in front and no rotation.
var TURSO_POPULAR = [
  `(MIN(1.0, ${MIRROR_COUNT} / 4.0) * 0.55)`,
  "(MAX(0.0, 1.0 - (julianday('now') - julianday(created_at)) / 60.0) * 0.25)",
  "((thumb_url IS NOT NULL AND thumb_url != '') * 0.20)"
].join(" + ");
function likeTerm(value) {
  return `%${String(value || "").replace(/[%_]/g, " ").trim()}%`;
}
__name(likeTerm, "likeTerm");
async function tursoRowById(env, id) {
  // The same filter as the list: a folded duplicate keeps its row but loses
  // every mirror, and an old link to it must not resolve to an empty page.
  const rows = await tursoQuery(
    env,
    `SELECT ${TURSO_FIELDS} FROM onionvault_media WHERE id = ? AND ${TURSO_MEDIA_FILTER} LIMIT 1`,
    [Number(id)]
  );
  return rows[0] || null;
}
__name(tursoRowById, "tursoRowById");
async function tursoCatalog(env, url) {
  const page = Math.max(1, Number(url.searchParams.get("page") || 1));
  const limit = Math.min(60, Math.max(12, Number(url.searchParams.get("limit") || 24)));
  const sort = url.searchParams.get("sort") || "latest";
  const q = String(url.searchParams.get("q") || "").trim().slice(0, 120);
  const tag = String(url.searchParams.get("tag") || "").trim().slice(0, 60);
  const where = [TURSO_MEDIA_FILTER];
  const args = [];
  if (q) {
    where.push("(title LIKE ? OR tags LIKE ? OR filename LIKE ? OR tags_canon LIKE ?)");
    args.push(likeTerm(q), likeTerm(q), likeTerm(q), likeTerm(q));
  }
  if (tag) {
    // The site filters on the canonical tag; the stored column is a JSON array,
    // so json_each turns it into one row per tag without a second query.
    where.push(`EXISTS (SELECT 1 FROM json_each(${TAGS_JSON}) j WHERE lower(j.value) = lower(?))`);
    args.push(tag);
  }
  const clause = where.join(" AND ");
  const order =
    sort === "old" ? "id ASC"
    : sort === "best" ? `${TURSO_POPULAR} DESC, id DESC`
    : sort === "top" ? `${TURSO_RANK} DESC, id DESC`
    : "id DESC";
  const offset = (page - 1) * limit;
  const rows = await tursoQuery(
    env,
    `SELECT ${TURSO_FIELDS} FROM onionvault_media WHERE ${clause} ORDER BY ${order} LIMIT ${limit} OFFSET ${offset}`,
    args
  );
  const countRows = await tursoQuery(
    env,
    `SELECT COUNT(*) AS n FROM onionvault_media WHERE ${clause}`,
    args
  );
  const total = Number(countRows[0]?.n || 0);
  return json({
    items: rows.map(publicItem),
    page,
    limit,
    total,
    pages: Math.max(1, Math.ceil(total / limit)),
    sort
  });
}
__name(tursoCatalog, "tursoCatalog");
const has = (col) => `SUM(CASE WHEN ${col} IS NOT NULL AND ${col} != '' THEN 1 ELSE 0 END)`;
__name(has, "has");
async function tursoCatalogMeta(env) {
  const [total, slots, both, tagRows] = await Promise.all([
    tursoQuery(env, `SELECT COUNT(*) AS n FROM onionvault_media WHERE ${TURSO_MEDIA_FILTER}`),
    tursoQuery(
      env,
      `SELECT ${has("streamtape_id")} AS hd1, ${has("byse_id")} AS hd2, ${has("upvid_id")} AS hd3,
        ${has("remote_code")} AS hd4, ${has("byse_backup_id")} AS backup
        FROM onionvault_media`
    ),
    tursoQuery(
      env,
      `SELECT COUNT(*) AS n FROM onionvault_media
        WHERE byse_id IS NOT NULL AND byse_id != '' AND streamtape_id IS NOT NULL AND streamtape_id != ''
          AND upvid_id IS NOT NULL AND upvid_id != ''`
    ),
    tursoQuery(
      env,
      `SELECT j.value AS tag, COUNT(*) AS n FROM onionvault_media, json_each(${TAGS_JSON}) j
        WHERE ${TURSO_MEDIA_FILTER} GROUP BY j.value ORDER BY n DESC, j.value ASC LIMIT 24`
    )
  ]);
  const tags = tagRows.map((row) => ({ tag: String(row.tag), count: Number(row.n || 0) }));
  const row = slots[0] || {};
  const coverage = {
    hd1: Number(row.hd1 || 0),
    hd2: Number(row.hd2 || 0),
    hd3: Number(row.hd3 || 0),
    hd4: Number(row.hd4 || 0),
    backup: Number(row.backup || 0),
    both: Number(both[0]?.n || 0),
    all_hosts: Number(both[0]?.n || 0)
  };
  return json({ total: Number(total[0]?.n || 0), coverage, tags });
}
__name(tursoCatalogMeta, "tursoCatalogMeta");
async function tursoPublicStatus(env) {
  const [statusRows, remoteRows, totalRows] = await Promise.all([
    tursoQuery(env, "SELECT status, COUNT(*) AS n FROM onionvault_media GROUP BY status"),
    tursoQuery(
      env,
      `SELECT ${has("streamtape_id")} AS hd1, ${has("byse_id")} AS hd2, ${has("upvid_id")} AS hd3,
        ${has("remote_code")} AS hd4, ${has("byse_backup_id")} AS backup,
        COUNT(*) AS total FROM onionvault_media`
    ),
    tursoQuery(env, `SELECT COUNT(*) AS n FROM onionvault_media WHERE ${TURSO_MEDIA_FILTER}`)
  ]);
  const media = Object.fromEntries(statusRows.map((r) => [r.status, Number(r.n || 0)]));
  const remote = remoteRows[0] || {};
  const total = Number(totalRows[0]?.n || 0);
  return json({
    source: "turso",
    updated_at: (/* @__PURE__ */ new Date()).toISOString(),
    version: "catalogue-2",
    pipeline: {
      running: false,
      storage_ok: true,
      upload_blocked: "",
      tor: { enabled: false, socks_open: false, bootstrap: 0 },
      storage: { local_human: "catalogue only", budget_human: "control offline", used_pct: 0, free_human: "n/a" },
      queue: {},
      workers: {},
      mode: "catalogue"
    },
    media: { total },
    remote: {
      total,
      hd1: Number(remote.hd1 || 0),
      hd2: Number(remote.hd2 || 0),
      hd3: Number(remote.hd3 || 0),
      hd4: Number(remote.hd4 || 0),
      backup: Number(remote.backup || 0)
    },
    views: { zero: 0, views: 0 },
    queues: {
      download: { queued: 0 },
      upload: { queued: 0 },
      crawl: { queued: 0 }
    },
    nodes: [],
    sites: { total: 0, running: 0, paused: 0 },
    // Four hosts: HD1 Byse, HD2 Streamtape, HD3 UpVid, HD4 Doodstream. The old
    // hd5 key is gone with AnonMP4, so a cached snapshot cannot revive it.
    targets: {
      hd1: { configured: Number(remote.hd1 || 0) > 0, enabled: true },
      hd2: { configured: Number(remote.hd2 || 0) > 0, enabled: true },
      hd3: { configured: Number(remote.hd3 || 0) > 0, enabled: true },
      hd4: { configured: Number(remote.hd4 || 0) > 0, enabled: true },
      catalog: { configured: true },
      streamtape: { configured: Number(remote.hd1 || 0) > 0, enabled: true },
      byse: { configured: Number(remote.hd2 || 0) > 0, enabled: true },
      upvid: { configured: Number(remote.hd3 || 0) > 0, enabled: true },
      doodstream: { configured: Number(remote.hd4 || 0) > 0, enabled: true },
      supabase: { configured: true }
    }
  });
}
__name(tursoPublicStatus, "tursoPublicStatus");
function mediaFilter() {
  return "(remote_code.not.is.null,streamtape_id.not.is.null,upvid_id.not.is.null,vidmoly_id.not.is.null,byse_id.not.is.null)";
}
__name(mediaFilter, "mediaFilter");
function sourceHost(value) {
  try {
    return new URL(value).hostname.replace(/^www\./, "");
  } catch {
    return "";
  }
}
__name(sourceHost, "sourceHost");
function streamType(url) {
  const clean = String(url || "").split("?")[0].toLowerCase();
  if (clean.endsWith(".m3u8")) return "hls";
  if (clean.endsWith(".mpd")) return "dash";
  return "video";
}
__name(streamType, "streamType");
function tagList(row) {
  const stored = String(row.tags_canon || "").trim();
  if (stored) {
    try {
      const parsed = JSON.parse(stored);
      if (Array.isArray(parsed)) return parsed.map(String).filter(Boolean);
    } catch (err) {
      // An older row: fall through to the source tags.
    }
  }
  return String(row.tags || "").split(",").map((t) => t.trim()).filter(Boolean);
}
__name(tagList, "tagList");
function publicItem(row) {
  const id = Number(row.id);
  const item = {
    id,
    title: row.title || row.filename || "Untitled",
    tags: tagList(row),
    filename: row.filename || "",
    source: sourceHost(row.source || row.page_url),
    site: sourceHost(row.source || row.page_url),
    page_url: row.page_url || "",
    size: Number(row.size || 0),
    duration: row.duration == null ? null : Number(row.duration),
    created_at: row.created_at,
    // Whether a real poster exists: the hero shows only those, because the
    // thumb route answers with a placeholder that makes a blank slide.
    has_thumb: Boolean(row.thumb_url),
    // The route falls back to a placeholder of its own, and a 404 costs one
    // cached request, so every catalogue row may point at it.
    thumb: `/api/public/thumb/${id}`,
    thumb_splash: Boolean(row.thumb_splash) || String(row.thumb_url || "").includes("/splash/")
  };
  // Slot order is priority order: the quietest player first, so HD1 is
  // Streamtape and HD2 is Byse. UpVid's copy is a plain CDN mp4, so it is
  // played in a video element rather than a frame.
  const slots = [
    [
      "streamtape",
      row.streamtape_id ? `https://streamtape.com/e/${row.streamtape_id}` : row.streamtape_url || "",
      "iframe"
    ],
    ["byse", row.byse_embed || row.byse_url || "", "iframe"],
    ["upvid", row.upvid_url || (row.upvid_id ? `https://upvid.io/f/${row.upvid_id}` : ""), "video"],
    [
      "doodstream",
      row.remote_code ? `https://doodstream.com/e/${row.remote_code}` : row.remote_url || "",
      "iframe"
    ]
  ];
  slots.forEach(([, target, type], index) => {
    const slot = index + 1;
    // The player used to open the redirect route, which cost a whole round trip
    // before the hoster's own page even started loading. The direct address is
    // handed out alongside it so a press on play goes straight there; the
    // redirect stays for old links and for the "open in a tab" button.
    item[`hd${slot}_direct`] = target || "";
    // One address, not two: the page's "open in a tab" link uses this as well.
    item[`hd${slot}_embed`] = target ? `/api/public/embed/${id}/${slot}` : "";
    item[`hd${slot}_type`] = target ? type : "";
  });
  return item;
}
__name(publicItem, "publicItem");
async function tursoRelated(env, id, limit) {
  const base = await tursoRowById(env, id);
  if (!base) return null;
  const mine = tagList(base).slice(0, 6);
  const size = Math.max(1, Math.min(24, Number(limit) || 12));
  if (!mine.length) {
    const rows = await tursoQuery(
      env,
      `SELECT ${TURSO_FIELDS} FROM onionvault_media WHERE ${TURSO_MEDIA_FILTER} ORDER BY ${TURSO_RANK} DESC LIMIT ${size}`
    );
    return rows;
  }
  const marks = mine.map(() => "?").join(",");
  return tursoQuery(
    env,
    `SELECT * FROM (
      SELECT ${TURSO_FIELDS}, (SELECT COUNT(*) FROM json_each(${TAGS_JSON}) j WHERE j.value IN (${marks})) AS shared,
        (${TURSO_RANK}) AS rank_score
      FROM onionvault_media WHERE ${TURSO_MEDIA_FILTER} AND id != ?
    ) WHERE shared > 0 ORDER BY shared DESC, rank_score DESC, id DESC LIMIT ${size}`,
    [...mine, Number(id)]
  );
}
__name(tursoRelated, "tursoRelated");
async function rowById(env, id) {
  if (tursoReady(env)) return tursoRowById(env, id);
  const params = new URLSearchParams({
    select: "id,remote_code,remote_url,streamtape_id,streamtape_url,upvid_id,upvid_url,upvid_page,upvid_thumb,vidmoly_id,vidmoly_url,vidmoly_embed,byse_id,byse_url,byse_embed,byse_backup_id,byse_backup_url,byse_backup_embed,url,thumb_url,thumb_splash,page_url,title,tags,filename,size,duration,remote_views,created_at,source",
    id: `eq.${Number(id)}`,
    limit: "1"
  });
  const { rows } = await sbRows(env, params);
  return rows[0] || null;
}
__name(rowById, "rowById");
async function catalog(env, url) {
  if (tursoReady(env)) return tursoCatalog(env, url);
  const page = Math.max(1, Number(url.searchParams.get("page") || 1));
  const limit = Math.min(60, Math.max(12, Number(url.searchParams.get("limit") || 24)));
  const sort = url.searchParams.get("sort") || "latest";
  const q = String(url.searchParams.get("q") || "").replace(/[(),*]/g, " ").trim().slice(0, 120);
  const tag = String(url.searchParams.get("tag") || "").replace(/[(),*]/g, " ").trim().slice(0, 60);
  const params = new URLSearchParams({
    select: "id,title,tags,filename,source,page_url,size,duration,remote_views,remote_code,remote_url,streamtape_id,streamtape_url,upvid_id,upvid_url,upvid_page,upvid_thumb,vidmoly_id,vidmoly_url,vidmoly_embed,byse_id,byse_url,byse_embed,byse_backup_id,byse_backup_url,byse_backup_embed,url,thumb_url,thumb_splash,created_at",
    or: mediaFilter(),
    limit: String(limit),
    offset: String((page - 1) * limit)
  });
  if (q || tag) {
    const parts = ["or(remote_code.not.is.null,streamtape_id.not.is.null,upvid_id.not.is.null,vidmoly_id.not.is.null,byse_id.not.is.null)"];
    if (q) parts.push(`or(title.ilike.*${q}*,tags.ilike.*${q}*,filename.ilike.*${q}*)`);
    if (tag) parts.push(`tags.ilike.*${tag}*`);
    params.delete("or");
    params.set("and", `(${parts.join(",")})`);
  }
  // Supabase cannot weight a score cheaply, so the queue's ranking falls back
  // to the popularity order; the Turso read is the one the site normally gets.
  if (sort === "best" || sort === "top") params.set("order", "remote_views.desc.nullslast,id.desc");
  else if (sort === "old") params.set("order", "id.asc");
  else if (sort === "shuffle") params.set("order", "id.desc");
  else params.set("order", "id.desc");
  const { rows, total } = await sbRows(env, params, { prefer: "count=exact" });
  const count = total == null ? rows.length : total;
  return json({
    items: rows.map(publicItem),
    page,
    limit,
    total: count,
    pages: Math.max(1, Math.ceil(count / limit)),
    sort
  });
}
__name(catalog, "catalog");
async function catalogMeta(env) {
  if (tursoReady(env)) return tursoCatalogMeta(env);
  const count = /* @__PURE__ */ __name((filters) => {
    const params = new URLSearchParams({ select: "id", ...filters, limit: "1" });
    return sbRows(env, params, { prefer: "count=exact" }).then((r) => r.total ?? 0);
  }, "count");
  const tagsParams = new URLSearchParams({
    select: "tags",
    or: mediaFilter(),
    order: "id.desc",
    limit: "800"
  });
  const [total, hd1, hd2, hd3, hd4, backup, both, tagsResp] = await Promise.all([
    count({ or: mediaFilter() }),
    count({ byse_id: "not.is.null" }),
    count({ streamtape_id: "not.is.null" }),
    count({ upvid_id: "not.is.null" }),
    count({ remote_code: "not.is.null" }),
    count({ byse_backup_id: "not.is.null" }),
    count({
      byse_id: "not.is.null",
      streamtape_id: "not.is.null",
      upvid_id: "not.is.null",
      remote_code: "not.is.null"
    }),
    sbRows(env, tagsParams)
  ]);
  const counts = /* @__PURE__ */ new Map();
  for (const row of tagsResp.rows) {
    for (const raw of String(row.tags || "").split(",")) {
      const tag = raw.trim().toLowerCase();
      if (!tag || tag.length > 32) continue;
      counts.set(tag, (counts.get(tag) || 0) + 1);
    }
  }
  const tags = [...counts.entries()].sort((a, b) => b[1] - a[1]).slice(0, 24).map(([tag, count2]) => ({ tag, count: count2 }));
  return json({
    total,
    coverage: { hd1, hd2, hd3, hd4, backup, both, all_hosts: both },
    tags
  });
}
__name(catalogMeta, "catalogMeta");
async function publicStatus(env) {
  if (tursoReady(env)) return tursoPublicStatus(env);
  const statuses = ["uploaded", "downloaded", "purged"];
  const counts = await Promise.all(statuses.map(async (status) => {
    const p = new URLSearchParams({ select: "id", status: `eq.${status}`, limit: "1" });
    const { total: total2 } = await sbRows(env, p, { prefer: "count=exact" });
    return [status, total2 ?? 0];
  }));
  const media = Object.fromEntries(counts);
  const played = Object.values(media).reduce((a, b) => a + b, 0);
  const slots = ["byse_id", "streamtape_id", "upvid_id", "remote_code", "byse_backup_id"];
  const remote = await Promise.all(slots.map(async (col) => {
    const p = new URLSearchParams({ select: "id", [col]: "not.is.null", limit: "1" });
    const { total: total2 } = await sbRows(env, p, { prefer: "count=exact" });
    return total2 ?? 0;
  }));
  const total = played;
  const queues = {
    download: { queued: 0 },
    upload: { queued: 0 },
    crawl: { queued: 0 }
  };
  return json({
    source: "supabase",
    updated_at: (/* @__PURE__ */ new Date()).toISOString(),
    version: "catalogue-1",
    pipeline: {
      running: false,
      storage_ok: true,
      upload_blocked: "",
      tor: { enabled: false, socks_open: false, bootstrap: 0 },
      storage: { local_human: "catalogue only", budget_human: "control offline", used_pct: 0, free_human: "n/a" },
      queue: {},
      workers: {},
      mode: "catalogue"
    },
    media: { total },
    remote: {
      total,
      versions: remote[0] + remote[1] + remote[2] + remote[3],
      hd1: remote[0],
      hd2: remote[1],
      hd3: remote[2],
      hd4: remote[3],
      backup: remote[4]
    },
    views: { zero: 0, views: 0 },
    queues,
    nodes: [],
    sites: { total: 0, running: 0, paused: 0 },
    targets: {
      hd1: { configured: remote[0] > 0, enabled: true },
      hd2: { configured: remote[1] > 0, enabled: true },
      hd3: { configured: remote[2] > 0, enabled: true },
      hd4: { configured: remote[3] > 0, enabled: true },
      backup: { configured: remote[4] > 0, enabled: true },
      catalog: { configured: true },
      byse: { configured: remote[0] > 0, enabled: true },
      streamtape: { configured: remote[1] > 0, enabled: true },
      upvid: { configured: remote[2] > 0, enabled: true },
      doodstream: { configured: remote[3] > 0, enabled: true },
      supabase: { configured: true }
    }
  });
}
__name(publicStatus, "publicStatus");
// The first screen of a catalogue, warmed at the edge: the browser then asks for
// pictures the cache already holds instead of starting twenty-four cold fetches.
async function warmThumbs(cache, resp, env, url) {
  try {
    const limit = Math.max(0, Math.min(24, Number(url.searchParams.get("limit") || 24)));
    if (!limit) return;
    const body = await resp.clone().json();
    const items = Array.isArray(body.items) ? body.items.slice(0, Math.min(limit, 12)) : [];
    const base = new URL(url);
    await Promise.all(
      items.filter((item) => item && item.thumb).map(async (item) => {
        const target = new URL(`/api/public/thumb/${item.id}`, base);
        const request = new Request(target.toString(), { headers: { accept: "image/*" } });
        const hit = await cache.match(cacheKey(request, 4));
        if (hit) return;
        await fetch(request, { cf: { cacheEverything: true, cacheTtl: 2592000 } }).catch(() => null);
      })
    );
  } catch {
  }
}
__name(warmThumbs, "warmThumbs");


function cacheKey(request, version) {
  const u = new URL(request.url);
  u.searchParams.set("_v", String(version));
  return new Request(u.toString(), { method: "GET" });
}
__name(cacheKey, "cacheKey");
// The keeper keeps the current address in the edge cache. KV is only the
// durable copy for cold datacentres, and it is read, never written, on this
// path: a per-minute flood of KV writes is what exhausted the free tier.
const ORIGIN_CACHE_URL = "https://onionvault.internal/keeper/origin";
async function originBase(env) {
  const cached = await caches.default.match(ORIGIN_CACHE_URL).catch(() => null);
  if (cached) {
    const origin = (await cached.text().catch(() => "")).trim();
    if (origin) return origin;
  }
  try {
    const pointer = await env.ONIONVAULT_ORIGIN?.get?.("origin");
    if (pointer) return pointer;
  } catch {
  }
  return FALLBACK_ORIGIN;
}
__name(originBase, "originBase");
async function liveStatus(env) {
  const primary = await originBase(env);
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort("status timeout"), 15e3);
  try {
    const response = await fetch(`${primary}/api/public/status`, {
      headers: { accept: "application/json", "x-onionvault-live": "1" },
      signal: controller.signal
    });
    if (!response.ok) throw new Error(`origin status HTTP ${response.status}`);
    return response;
  } finally {
    clearTimeout(timer);
  }
}
__name(liveStatus, "liveStatus");
async function proxyStream(request, env, url) {
  // Video is long-lived and range-addressed, so the origin call carries no
  // overall deadline; the bytes are passed straight through to the viewer.
  const primary = await originBase(env);
  if (!primary || primary === "https://origin.invalid") {
    return json({ ok: false, error: "control VPS origin is not configured" }, 503);
  }
  const headers = new Headers();
  for (const name of ["range", "if-range", "accept"]) {
    const value = request.headers.get(name);
    if (value) headers.set(name, value);
  }
  headers.set("Host", new URL(primary).host);
  let resp;
  try {
    resp = await fetch(primary + url.pathname + url.search, {
      method: request.method,
      headers,
      redirect: "manual"
    });
  } catch (error) {
    // A sleeping or restarting origin is a mirror problem, not a crash: answer
    // in JSON so the player can fall back instead of showing an error page.
    return json({ ok: false, error: `origin unreachable: ${String(error).slice(0, 120)}` }, 503);
  }
  const out = new Headers(resp.headers);
  out.set("access-control-allow-origin", "*");
  out.set("cross-origin-resource-policy", "cross-origin");
  return new Response(resp.body, { status: resp.status, statusText: resp.statusText, headers: out });
}
__name(proxyStream, "proxyStream");
async function proxyToOrigin(request, env, url) {
  const primary = await originBase(env);
  if (!primary || primary === "https://origin.invalid") {
    return json({ ok: false, error: "control VPS origin is not configured" }, 503);
  }
  const headers = new Headers(request.headers);
  headers.set("Host", new URL(primary).host);
  headers.set("x-onionvault-live", "1");
  for (const h of ["cf-connecting-ip", "cf-ipcountry", "cf-ray", "cf-visitor", "x-forwarded-proto", "x-real-ip"]) headers.delete(h);
  const init = { method: request.method, headers, redirect: "manual", signal: AbortSignal.timeout(3e4) };
  if (!["GET", "HEAD"].includes(request.method)) {
    const body = await request.arrayBuffer();
    headers.set("content-length", String(body.byteLength));
    init.body = body;
  }
  const resp = await fetch(primary + url.pathname + url.search, init);
  const out = new Headers(resp.headers);
  out.set("access-control-allow-origin", "*");
  out.delete("content-security-policy");
  return new Response(resp.body, { status: resp.status, statusText: resp.statusText, headers: out });
}
__name(proxyToOrigin, "proxyToOrigin");
var index_default = {
  async scheduled(_event, env, ctx) {
    ctx.waitUntil(
      catalog(env, new URL("https://warm.local/api/public/catalog?limit=1")).catch(() => null)
    );
    ctx.waitUntil(keeper(env).catch((error) => console.log(`keeper: ${error}`)));
    ctx.waitUntil((async () => {
      const primary = await originBase(env).catch(() => "");
      if (!primary || primary === "https://origin.invalid") return;
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort("warm timeout"), 2e4);
      try {
        await fetch(`${primary}/api/health`, { signal: controller.signal, headers: { "x-onionvault-live": "1" } });
      } catch {
      } finally {
        clearTimeout(timer);
      }
    })());
  },
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    if (request.method === "OPTIONS") return new Response(null, { status: 204, headers: CORS });
    if (url.pathname === "/__keeper") {
      // Same secret the cron uses, so the state of the keeper is not public.
      if (!env.OPENHANDS_API_KEY || request.headers.get("authorization") !== `Bearer ${env.OPENHANDS_API_KEY}`) {
        return json({ ok: false, error: "unauthorized" }, 401);
      }
      return json(await keeper(env), 200);
    }
    // The panel's own files come from the worker, not the origin: a control
    // plane that is down must still be able to say so, in its own stylesheet.
    const dashboardAssets = new Set([
      "/static/style.css",
      "/static/styles.css",
      "/static/dashboard.css",
      "/static/app.js",
      "/static/dashboard.js"
    ]);
    const dashboardPath = url.pathname === "/dashboard" || url.pathname === "/dashboard/" || url.pathname === "/login" || dashboardAssets.has(url.pathname);
    if (dashboardPath) {
      if (url.pathname === "/login") {
        return new Response(loginHtml, {
          headers: { "content-type": "text/html; charset=utf-8", "cache-control": "no-store", "x-robots-tag": "noindex, nofollow" }
        });
      }
      if (url.pathname.endsWith(".css")) {
        return new Response(dashboardCss, {
          headers: { "content-type": "text/css; charset=utf-8", "cache-control": "public, max-age=3600" }
        });
      }
      if (url.pathname.endsWith(".js")) {
        return new Response(dashboardJs, {
          headers: { "content-type": "application/javascript; charset=utf-8", "cache-control": "public, max-age=3600" }
        });
      }
      return new Response(dashboardHtml, {
        headers: { "content-type": "text/html; charset=utf-8", "cache-control": "no-store", "x-robots-tag": "noindex, nofollow" }
      });
    }
    if (url.pathname === "/favicon.ico") return new Response(null, { status: 204 });
    if (url.pathname === "/api/health") {
      try {
        const primary = await originBase(env);
        if (!primary || primary === "https://origin.invalid") throw new Error("origin not configured");
        const controller = new AbortController();
        const timer = setTimeout(() => controller.abort("health timeout"), 15e3);
        try {
          const response = await fetch(`${primary}/api/health`, { signal: controller.signal, headers: { "x-onionvault-live": "1" } });
          if (!response.ok) throw new Error(`origin health HTTP ${response.status}`);
          return new Response(await response.text(), {
            status: 200,
            headers: { "content-type": "application/json; charset=utf-8", ...CORS, "x-onionvault-source": "live" }
          });
        } finally {
          clearTimeout(timer);
        }
      } catch {
        return json({ ok: false, worker: true, origin: "offline" }, 200, { "x-onionvault-source": "worker" });
      }
    }
    if (url.pathname === "/__origin") {
      if (request.method !== "POST" || !env.ORIGIN_SECRET) return new Response("not found", { status: 404 });
      if (request.headers.get("x-origin-secret") !== env.ORIGIN_SECRET) return new Response("forbidden", { status: 403 });
      const body = await request.json().catch(() => ({}));
      let origin = "";
      try {
        origin = new URL(body.origin).origin;
      } catch {
      }
      if (!/^https?:\/\/[^/]+$/.test(origin)) return new Response("bad origin", { status: 400 });
      // Cache first so the new address is live even while KV refuses writes
      // (its free tier blocks puts after 1,000 a day and answers 429).
      await caches.default
        .put(
          ORIGIN_CACHE_URL,
          new Response(origin, { headers: { "content-type": "text/plain", "cache-control": "public, max-age=3600" } })
        )
        .catch(() => {});
      let stored = true;
      try {
        // Only a real change is worth a write: the free tier's 1,000 puts a day
        // are shared with everything else on the account, and a script that
        // republishes the same address every minute is what exhausted them.
        const known = await env.ONIONVAULT_ORIGIN.get("origin");
        if (known !== origin) await env.ONIONVAULT_ORIGIN.put("origin", origin);
      } catch (error) {
        stored = false;
      }
      return json({ ok: true, origin, kv: stored ? "written" : "blocked" });
    }
    if (url.pathname === "/" || url.pathname === "/index.html") {
      return new Response(`<!doctype html><html><head><meta charset="utf-8"><title>OnionVault API</title><meta name="viewport" content="width=device-width,initial-scale=1"><style>body{background:#0b0d12;color:#e8ecf3;font:16px system-ui;margin:0;display:grid;place-items:center;min-height:100vh}a{color:#ff5470}main{max-width:34rem;padding:2rem}code{background:#171b24;padding:.15rem .3rem;border-radius:.3rem}</style></head><body><main><h1>OnionVault API</h1><p>The catalogue is served directly from Supabase and does not need the sandbox worker.</p><ul><li><a href="/api/public/catalog?limit=24">/api/public/catalog</a></li><li><a href="/api/public/catalog/meta">/api/public/catalog/meta</a></li><li><a href="/api/public/status">/api/public/status</a></li><li><code>/api/public/embed/&lt;id&gt;/1|2</code></li><li><code>/api/public/stream/&lt;id&gt;</code></li><li><code>/api/public/thumb/&lt;id&gt;</code></li><li><a href="/dashboard">Control dashboard</a> (password protected)</li></ul><p><a href="https://onionvault-web.pages.dev">Open the library</a></p></main></body></html>`, {
        headers: { "content-type": "text/html; charset=utf-8", "cache-control": "public, max-age=300", ...CORS }
      });
    }
    try {
      if (url.pathname === "/api/public/catalog") {
        const cache = caches.default;
        const key = cacheKey(request, 4);
        const hit = await cache.match(key);
        if (hit) return hit;
        const resp = await catalog(env, url);
        const copy = new Response(resp.body, resp);
        // The library gains rows by the hour, not by the second: a minute of
        // freshness cost every visitor a cold Turso query.
        copy.headers.set("cache-control", "public, max-age=180, stale-while-revalidate=900");
        if (ctx?.waitUntil) {
          ctx.waitUntil(cache.put(key, copy.clone()));
          // Twenty-four cards each ask for a picture on first paint, and every
          // miss is a round trip to the sandbox. Fetching the first screen of
          // them here means the browser meets a warm edge instead of a queue.
          ctx.waitUntil(warmThumbs(cache, resp, env, url));
        }
        return copy;
      }
      if (url.pathname === "/api/public/catalog/meta") {
        const cache = caches.default;
        const key = cacheKey(request, 4);
        const hit = await cache.match(key);
        if (hit) return hit;
        const resp = await catalogMeta(env);
        const copy = new Response(resp.body, resp);
        copy.headers.set("cache-control", "public, max-age=120, stale-while-revalidate=600");
        if (ctx?.waitUntil) ctx.waitUntil(cache.put(key, copy.clone()));
        return copy;
      }
      if (url.pathname === "/api/public/upload-config") {
        // A Worker buffers request bodies and caps them well below a video, so
        // the browser posts the file straight at the control host.
        const primary = await originBase(env).catch(() => "");
        const configured = primary && primary !== "https://origin.invalid";
        return json(
          {
            upload_url: configured ? `${primary}/api/public/upload` : "",
            max_mb: 2048,
            mirrors: ["streamtape", "doodstream"]
          },
          200,
          { "cache-control": "no-store" }
        );
      }
      if (url.pathname === "/api/public/status") {
        try {
          const live = await liveStatus(env);
          const out = new Response(live.body, live);
          out.headers.set("cache-control", "no-store");
          out.headers.set("x-onionvault-source", "live");
          for (const [key, value] of Object.entries(CORS)) out.headers.set(key, value);
          return out;
        } catch (err) {
          const fallback = await publicStatus(env);
          fallback.headers.set("x-onionvault-source", "catalogue");
          fallback.headers.set("x-onionvault-live-error", String(err?.message || err).slice(0, 180));
          return fallback;
        }
      }
      const related = url.pathname.match(/^\/api\/public\/catalog\/(\d+)\/related$/);
      if (related) {
        const cache = caches.default;
        const key = cacheKey(request, 4);
        const hit = await cache.match(key);
        if (hit) return hit;
        const rows = await tursoRelated(env, related[1], url.searchParams.get("limit"));
        if (rows === null) return json({ ok: false, error: "not found" }, 404);
        const resp = json({ items: rows.map(publicItem), id: Number(related[1]) });
        const copy = new Response(resp.body, resp);
        copy.headers.set("cache-control", "public, max-age=300, stale-while-revalidate=900");
        if (ctx?.waitUntil) ctx.waitUntil(cache.put(key, copy.clone()));
        return copy;
      }
      const one = url.pathname.match(/^\/api\/public\/catalog\/(\d+)$/);
      if (one) {
        const row = await rowById(env, one[1]);
        if (!row) return json({ ok: false, error: "not found" }, 404);
        return json({ item: publicItem(row) });
      }
      const embed = url.pathname.match(/^\/api\/public\/embed\/(\d+)\/([1-7])$/);
      if (embed) {
        const row = await rowById(env, embed[1]);
        if (!row) return json({ ok: false, error: "not found" }, 404);
        const source = embed[2];
        // Slots 1-4 are the live chain (Streamtape, Byse, UpVid, Doodstream);
        // 5-7 only keep a link handed out under the old numbering alive.
        const byseEmbed = row.byse_embed || row.byse_url || "";
        const streamtapeEmbed = row.streamtape_id
          ? `https://streamtape.com/e/${row.streamtape_id}`
          : row.streamtape_url || "";
        let target = "";
        if (source === "1") target = streamtapeEmbed;
        else if (source === "2" || source === "6") target = byseEmbed;
        else if (source === "3") target = row.upvid_url || (row.upvid_id ? `https://upvid.io/f/${row.upvid_id}` : "");
        else if (source === "4") target = row.remote_code ? `https://doodstream.com/e/${row.remote_code}` : row.remote_url || "";
        else if (source === "5") target = row.anonmp4_embed || row.anonmp4_url || "";
        else if (source === "7") target = row.byse_backup_embed || row.byse_backup_url || byseEmbed;
        if (!target) return json({ ok: false, error: "mirror unavailable" }, 404);
        return new Response(null, {
          status: 302,
          headers: { location: target, "cache-control": "no-store", "referrer-policy": "no-referrer", ...CORS }
        });
      }
      const stream = url.pathname.match(/^\/api\/public\/stream\/(\d+)$/);
      if (stream) {
        const row = await rowById(env, stream[1]);
        if (!row?.url) return json({ ok: false, error: "stream unavailable" }, 404);
        return new Response(null, {
          status: 302,
          headers: { location: row.url, "cache-control": "no-store", ...CORS }
        });
      }
      const upvidStream = url.pathname.match(/^\/api\/public\/upvid\/(\d+)$/);
      if (upvidStream) {
        const row = await rowById(env, upvidStream[1]);
        if (!row?.upvid_url) return json({ ok: false, error: "backup stream unavailable" }, 404);
        return new Response(null, {
          status: 302,
          headers: { location: row.upvid_url, "cache-control": "no-store", ...CORS }
        });
      }
      const thumb = url.pathname.match(/^\/api\/public\/thumb\/(\d+)$/);
      if (thumb) {
        const cache = caches.default;
        const key = cacheKey(request, 4);
        const hit = await cache.match(key);
        if (hit) return hit;
        const row = await rowById(env, thumb[1]);
        let resp = null;
        // The poster frames are published as static files on the site's own CDN,
        // so the usual cold card costs one edge fetch and never waits for the
        // sandbox to wake up.
        const images = String(env.IMAGES_BASE || "https://onionvault-img.pages.dev").replace(/\/$/, "");
        try {
          const candidate = await fetch(`${images}/gen-${thumb[1]}.jpg`, {
            headers: { accept: "image/*" },
            signal: AbortSignal.timeout(2500),
            cf: { cacheEverything: true, cacheTtl: 2592000 }
          });
          const type = candidate.headers.get("content-type") || "";
          if (candidate.ok && type.startsWith("image/") && !type.includes("svg")) resp = candidate;
        } catch {
        }
        // The origin knows about posters cut from the video itself, and those are
        // card-sized; the source image is often black, or the full-size capture.
        // Ask it next and keep the source URL as the last resort.
        const origin = resp ? "" : String((await originBase(env)) || "").replace(/\/$/, "");
        if (origin && origin !== "https://origin.invalid") {
          try {
            const candidate = await fetch(`${origin}/api/public/thumb/${thumb[1]}`, {
              headers: { accept: "image/*" },
              signal: AbortSignal.timeout(1500),
              // The origin answers with an immutable card picture; there is no
              // reason for the edge to ask twice when it can hold it a month.
              cf: { cacheEverything: true, cacheTtl: 2592000 }
            });
            const type = candidate.headers.get("content-type") || "";
            if (candidate.ok && type.startsWith("image/") && !type.includes("svg")) resp = candidate;
          } catch {
          }
        }
        const thumbUrl = resp ? "" : row?.thumb_url || row?.upvid_thumb || "";
        if (thumbUrl) {
          for (const referer of [row.page_url, "https://doodstream.com/", ""]) {
            try {
              const headers = { "user-agent": "Mozilla/5.0", accept: "image/*" };
              if (referer) headers.referer = referer;
              const candidate = await fetch(thumbUrl, { headers });
              if (candidate.ok && (candidate.headers.get("content-type") || "").startsWith("image/")) {
                resp = candidate;
                break;
              }
            } catch {
            }
          }
        }
        if (!resp) {
          resp = new Response('<svg xmlns="http://www.w3.org/2000/svg" width="640" height="360"><defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#1d2740"/><stop offset="1" stop-color="#101728"/></linearGradient></defs><rect width="100%" height="100%" fill="url(#g)"/><circle cx="320" cy="180" r="34" fill="none" stroke="#3b4666" stroke-width="4"/><path d="M310 163 L341 180 L310 197 Z" fill="#59648a"/></svg>', {
            headers: { "content-type": "image/svg+xml", "cache-control": "public, max-age=60" }
          });
        } else {
          const out = new Headers(resp.headers);
          out.set("cache-control", "public, max-age=2592000, stale-while-revalidate=5184000");
          out.set("access-control-allow-origin", "*");
          resp = new Response(resp.body, { status: resp.status, headers: out });
        }
        if (ctx?.waitUntil) ctx.waitUntil(cache.put(key, resp.clone()));
        return resp;
      }
      const play = url.pathname.match(/^\/api\/public\/play\/(\d+)(?:\/(\d+))?$/);
      if (play) return proxyStream(request, env, url);
      if (url.pathname.startsWith("/api/public/")) return json({ ok: false, error: "not found" }, 404);
    } catch (error) {
    }
    const proxied = await proxyToOrigin(request, env, url);
    if (url.pathname.startsWith("/api/") && proxied.status >= 300 && proxied.status < 400) {
      return json({ detail: "authentication required" }, 401);
    }
    return proxied;
  }
};
export {
  index_default as default
};
//# sourceMappingURL=index.js.map

