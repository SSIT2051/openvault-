package ovapi

import (
	"database/sql"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"testing"
	"time"

	_ "modernc.org/sqlite"
)

const schema = `
CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE media (
	id INTEGER PRIMARY KEY AUTOINCREMENT,
	site_id INTEGER, page_url TEXT NOT NULL UNIQUE, url TEXT NOT NULL DEFAULT '',
	title TEXT NOT NULL DEFAULT '', tags TEXT NOT NULL DEFAULT '', filename TEXT NOT NULL DEFAULT '',
	kind TEXT NOT NULL DEFAULT 'stream', size INTEGER NOT NULL DEFAULT 0,
	duration REAL NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'pending',
	thumb_url TEXT NOT NULL DEFAULT '', thumb_splash INTEGER NOT NULL DEFAULT 0,
	content_type TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT '',
	local_path TEXT NOT NULL DEFAULT '', source TEXT NOT NULL DEFAULT '',
	uploader TEXT NOT NULL DEFAULT '', views INTEGER NOT NULL DEFAULT 0,
	remote_views INTEGER NOT NULL DEFAULT 0, bytes_done INTEGER NOT NULL DEFAULT 0,
	raw TEXT NOT NULL DEFAULT '', synced_at TEXT NOT NULL DEFAULT '',
	created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE media_hosts (
	media_id INTEGER NOT NULL, host TEXT NOT NULL, remote_id TEXT NOT NULL DEFAULT '',
	url TEXT NOT NULL DEFAULT '', embed TEXT NOT NULL DEFAULT '', page TEXT NOT NULL DEFAULT '',
	thumb TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'uploaded',
	error TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL, PRIMARY KEY (media_id, host));
CREATE TABLE jobs (
	id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, media_id INTEGER,
	status TEXT NOT NULL DEFAULT 'queued', node TEXT NOT NULL DEFAULT '',
	lease_id TEXT NOT NULL DEFAULT '', phase TEXT NOT NULL DEFAULT '',
	attempts INTEGER NOT NULL DEFAULT 0, reserved_bytes INTEGER NOT NULL DEFAULT 0,
	error TEXT NOT NULL DEFAULT '', heartbeat_at TEXT NOT NULL DEFAULT '',
	payload TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
	run_after TEXT NOT NULL DEFAULT '');
`

type fixture struct {
	dir    string
	dbPath string
	srv    *Server
	media  int64
}

func newFixture(t *testing.T) *fixture {
	t.Helper()
	dir := t.TempDir()
	dbPath := filepath.Join(dir, "ov.db")
	conn, err := sql.Open("sqlite", "file:"+dbPath)
	if err != nil {
		t.Fatalf("open: %v", err)
	}
	if _, err := conn.Exec(schema); err != nil {
		t.Fatalf("schema: %v", err)
	}
	stamp := "2026-12-25T20:00:00+00:00"
	if _, err := conn.Exec(
		`INSERT INTO media (page_url, title, tags, filename, size, duration, status, thumb_url,
			local_path, source, views, created_at, updated_at)
		 VALUES ('https://jav.guru/1093948/x/', 'Real Title', 'jav, hd', '022254__x.mp4', 1024, 4178.5,
			'purged', 'https://cdn/x.jpg', '', '', 7, ?, ?)`,
		stamp, stamp); err != nil {
		t.Fatalf("insert: %v", err)
	}
	// A second row with no local file and only a Streamtape mirror.
	if _, err := conn.Exec(
		`INSERT INTO media (page_url, title, status, created_at, updated_at)
		 VALUES ('https://cosplaytele.com/a/', 'Second', 'uploaded', ?, ?)`, stamp, stamp); err != nil {
		t.Fatalf("insert: %v", err)
	}
	if _, err := conn.Exec(`INSERT INTO settings (key, value) VALUES
		('local_workers_enabled','true'), ('keepalive_at','2026-12-25T20:30:00+00:00'),
		('storage_budget_gb','11')`); err != nil {
		t.Fatalf("settings: %v", err)
	}
	if _, err := conn.Exec(`INSERT INTO media_hosts (media_id, host, url, embed, status, updated_at) VALUES
		(1,'doodstream','https://dood.watch/d/abc','', 'uploaded', ?),
		(1,'streamtape','https://streamtape.com/v/tt','', 'uploaded', ?),
		(1,'byse','https://byselapuix.com/v/b1','https://byselapuix.com/e/b1','uploaded', ?),
		(1,'byse_backup','https://byselapuix.com/v/b2','https://byselapuix.com/e/b2','uploaded', ?),
		(2,'streamtape','https://streamtape.com/v/t2','', 'uploaded', ?)`,
		stamp, stamp, stamp, stamp, stamp); err != nil {
		t.Fatalf("hosts: %v", err)
	}
	if _, err := conn.Exec(`INSERT INTO jobs (kind, status, created_at, updated_at) VALUES
		('download','done',?,?),('download','queued',?,?),('upload','done',?,?)`,
		stamp, stamp, stamp, stamp, stamp, stamp); err != nil {
		t.Fatalf("jobs: %v", err)
	}
	conn.Close()

	db, err := Open(dbPath)
	if err != nil {
		t.Fatalf("read-only open: %v", err)
	}
	t.Cleanup(func() { db.Close() })
	srv := NewServer(Options{
		DB:       db,
		Version:  "2.0.0",
		MediaDir: dir,
		Secret:   "s3cret",
		Domains: map[string]string{
			"doodstream": "dood.watch", "streamtape": "streamtape.com",
			"byse": "byselapuix.com", "byse_backup": "byselapuix.com",
		},
		BudgetBytes: 11 * 1024 * 1024 * 1024,
		Now:         func() time.Time { return time.Unix(1800000000, 0) },
	})
	return &fixture{dir: dir, dbPath: dbPath, srv: srv, media: 1}
}

func get(t *testing.T, srv *Server, method, target string) *httptest.ResponseRecorder {
	t.Helper()
	rec := httptest.NewRecorder()
	srv.ServeHTTP(rec, httptest.NewRequest(method, target, nil))
	return rec
}

type envelope struct {
	Items []map[string]any `json:"items"`
	Total int              `json:"total"`
	Pages int              `json:"pages"`
	Item  map[string]any   `json:"item"`
}

func TestCatalogueItemCarriesEveryHosterSlot(t *testing.T) {
	f := newFixture(t)
	rec := get(t, f.srv, "GET", "/api/public/catalog?limit=5")
	if rec.Code != http.StatusOK {
		t.Fatalf("status %d: %s", rec.Code, rec.Body)
	}
	var body envelope
	if err := json.Unmarshal(rec.Body.Bytes(), &body); err != nil {
		t.Fatalf("json: %v", err)
	}
	if body.Total != 2 || len(body.Items) != 2 {
		t.Fatalf("total %d items %d", body.Total, len(body.Items))
	}
	first := body.Items[len(body.Items)-1]
	for _, candidate := range body.Items {
		if candidate["id"].(float64) == 1 {
			first = candidate
		}
	}
	if first["title"] != "Real Title" {
		t.Fatalf("title %v", first["title"])
	}
	tags, _ := first["tags"].([]any)
	if len(tags) != 2 {
		t.Fatalf("tags %v", first["tags"])
	}
	want := map[string]any{
		"hd1_embed": "/api/public/embed/1/1",
		"hd2_embed": "/api/public/embed/1/2",
		"hd4_embed": "/api/public/embed/1/6",
		"hd4_open":  "https://byselapuix.com/e/b1",
		"hd5_embed": "/api/public/embed/1/7",
		"hd5_open":  "https://byselapuix.com/e/b2",
		"thumb":     "/api/public/thumb/1",
		"source":    "jav.guru",
		"duration":  float64(4178),
	}
	for key, value := range want {
		if first[key] != value {
			t.Errorf("%s = %v, want %v", key, first[key], value)
		}
	}
	if first["backup_open"] != "https://byselapuix.com/e/b2" || first["backup_type"] != "iframe" {
		t.Errorf("backup alias = %v/%v", first["backup_open"], first["backup_type"])
	}
}

func TestDeadHosterIsNotAdvertised(t *testing.T) {
	f := newFixture(t)
	f.srv.opts.Domains = map[string]string{"byse": "byselapuix.invalid", "doodstream": "dood.watch"}
	rec := get(t, f.srv, "GET", "/api/public/catalog/1")
	var body envelope
	if err := json.Unmarshal(rec.Body.Bytes(), &body); err != nil {
		t.Fatalf("json: %v", err)
	}
	if body.Item["hd4_embed"] != "" {
		t.Errorf("dead byse advertised: %v", body.Item["hd4_embed"])
	}
	if body.Item["hd1_embed"] != "/api/public/embed/1/1" {
		t.Errorf("live dood dropped: %v", body.Item["hd1_embed"])
	}
}

func TestPullLinkNeedsASignatureAndServesTheFile(t *testing.T) {
	f := newFixture(t)
	path := filepath.Join(f.dir, "022254__x.mp4")
	if err := os.WriteFile(path, []byte("video-bytes"), 0o600); err != nil {
		t.Fatal(err)
	}
	conn, err := sql.Open("sqlite", "file:"+f.dbPath)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := conn.Exec("UPDATE media SET local_path = ? WHERE id = 1", path); err != nil {
		t.Fatal(err)
	}
	conn.Close()

	expires := int64(1800000600)
	good := SignPull("s3cret", f.media, expires)
	rec := get(t, f.srv, "GET", "/api/public/pull/1?e=1800000600&s="+good)
	if rec.Code != http.StatusOK || rec.Body.String() != "video-bytes" {
		t.Fatalf("pull: %d %q", rec.Code, rec.Body.String())
	}
	if rec.Header().Get("X-Robots-Tag") != "noindex" {
		t.Errorf("robots header: %q", rec.Header().Get("X-Robots-Tag"))
	}
	if head := get(t, f.srv, "HEAD", "/api/public/pull/1?e=1800000600&s="+good); head.Code != http.StatusOK {
		t.Errorf("head: %d", head.Code)
	}
	if bad := get(t, f.srv, "GET", "/api/public/pull/1?e=1800000600&s=deadbeef"); bad.Code != http.StatusNotFound {
		t.Errorf("tampered signature: %d", bad.Code)
	}
	if old := get(t, f.srv, "GET", "/api/public/pull/1?e=1700000000&s="+SignPull("s3cret", 1, 1700000000)); old.Code != http.StatusNotFound {
		t.Errorf("expired: %d", old.Code)
	}
	if none := get(t, f.srv, "GET", "/api/public/pull/1"); none.Code != http.StatusNotFound {
		t.Errorf("unsigned: %d", none.Code)
	}
}

func TestPullSignatureMatchesTheControlPlane(t *testing.T) {
	// onionvault/links.py signs pull:22254:1800000000 with "s3cret" to this value;
	// tests/test_links.py holds the same literal, so the two stay in step.
	if got := SignPull("s3cret", 22254, 1800000000); got != "f55cb4b2d811fe54561c1a1f0da5ca5b26c47020" {
		t.Fatalf("signature %s", got)
	}
}

func TestEmbedRedirectsToTheHosterPlayer(t *testing.T) {
	f := newFixture(t)
	rec := get(t, f.srv, "GET", "/api/public/embed/1/6")
	if rec.Code != http.StatusFound || rec.Header().Get("Location") != "https://byselapuix.com/e/b1" {
		t.Fatalf("byse embed: %d %q", rec.Code, rec.Header().Get("Location"))
	}
	if bad := get(t, f.srv, "GET", "/api/public/embed/1/9"); bad.Code != http.StatusNotFound {
		t.Errorf("bad slot: %d", bad.Code)
	}
	if missing := get(t, f.srv, "GET", "/api/public/embed/2/1"); missing.Code != http.StatusNotFound {
		t.Errorf("not mirrored: %d", missing.Code)
	}
}

func TestStatusReportsCountsAndQueues(t *testing.T) {
	f := newFixture(t)
	rec := get(t, f.srv, "GET", "/api/public/status")
	if rec.Code != http.StatusOK {
		t.Fatalf("status %d", rec.Code)
	}
	var body map[string]any
	if err := json.Unmarshal(rec.Body.Bytes(), &body); err != nil {
		t.Fatalf("json: %v", err)
	}
	media := body["media"].(map[string]any)
	if media["total"].(float64) != 2 || media["purged"].(float64) != 1 {
		t.Errorf("media %v", media)
	}
	remote := body["remote"].(map[string]any)
	if remote["hd1"].(float64) != 1 || remote["hd4"].(float64) != 1 || remote["backup"].(float64) != 1 {
		t.Errorf("remote %v", remote)
	}
	queues := body["queues"].(map[string]any)
	download := queues["download"].(map[string]any)
	if download["done"].(float64) != 1 || download["queued"].(float64) != 1 {
		t.Errorf("download queue %v", download)
	}
	pipeline := body["pipeline"].(map[string]any)
	if pipeline["running"] != true {
		t.Errorf("running %v", pipeline["running"])
	}
}

func TestHealthReportsTheCatalogue(t *testing.T) {
	f := newFixture(t)
	rec := get(t, f.srv, "GET", "/api/health")
	var body map[string]any
	if err := json.Unmarshal(rec.Body.Bytes(), &body); err != nil {
		t.Fatalf("json: %v", err)
	}
	if body["ok"] != true || body["media"].(float64) != 2 || body["version"] != "2.0.0" {
		t.Fatalf("health %v", body)
	}
	if body["keepalive_at"] != "2026-12-25T20:30:00+00:00" {
		t.Errorf("keepalive %v", body["keepalive_at"])
	}
}
