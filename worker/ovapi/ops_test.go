package ovapi

import (
	"database/sql"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

// testDB builds a throwaway database from the control plane's own schema, so a
// column rename in Python fails this test instead of production.
func testDB(t *testing.T) *sql.DB {
	t.Helper()
	schema, err := os.ReadFile(filepath.Join("testdata", "schema.sql"))
	if err != nil {
		t.Fatalf("schema: %v", err)
	}
	path := filepath.Join(t.TempDir(), "ov.db")
	conn, err := sql.Open("sqlite", "file:"+path+"?_pragma=busy_timeout(5000)")
	if err != nil {
		t.Fatalf("open: %v", err)
	}
	t.Cleanup(func() { conn.Close() })
	if _, err := conn.Exec(string(schema)); err != nil {
		t.Fatalf("schema: %v", err)
	}
	return conn
}

func seedJob(t *testing.T, conn *sql.DB, id int64, kind, status, runAfter string) int64 {
	t.Helper()
	res, err := conn.Exec(
		`INSERT INTO jobs(id, kind, media_id, status, payload, run_after, attempts, created_at, updated_at)
		 VALUES(?, ?, 7, ?, '{"why":"test"}', ?, 0, '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')`,
		id, kind, status, runAfter)
	if err != nil {
		t.Fatalf("seed job: %v", err)
	}
	if _, err := res.LastInsertId(); err != nil {
		t.Fatalf("seed job id: %v", err)
	}
	return id
}

func seedMedia(t *testing.T, conn *sql.DB, id int64) {
	t.Helper()
	if _, err := conn.Exec(
		`INSERT INTO media(id, page_url, url, title, size, duration, status, created_at, updated_at)
		 VALUES(?, 'https://site.test/v/1', 'https://cdn.test/1.mp4', 'Clip', 10, 42, 'pending',
		 '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')`,
		id); err != nil {
		t.Fatalf("seed media: %v", err)
	}
}

func newOps(t *testing.T, conn *sql.DB) *Ops {
	t.Helper()
	ops, err := OpenOps(filepath.Join(t.TempDir(), "unused.db"), OpsOptions{Token: "secret"})
	if err != nil {
		t.Fatalf("open ops: %v", err)
	}
	t.Cleanup(func() { ops.Close() })
	ops.conn = conn
	return ops
}

func TestClaimLeasesEachJobOnce(t *testing.T) {
	conn := testDB(t)
	ops := newOps(t, conn)
	seedJob(t, conn, 1, "download", "queued", "")
	seedJob(t, conn, 2, "download", "queued", "")

	first, err := ops.Claim("download", "node-a")
	if err != nil || first == nil {
		t.Fatalf("first claim: %v %v", first, err)
	}
	second, err := ops.Claim("download", "node-b")
	if err != nil || second == nil {
		t.Fatalf("second claim: %v %v", second, err)
	}
	third, err := ops.Claim("download", "node-c")
	if err != nil {
		t.Fatalf("third claim: %v", err)
	}
	if third != nil {
		t.Fatalf("a dry queue must return nil, got %+v", third)
	}
	if first.ID == second.ID {
		t.Fatalf("two nodes leased the same job %d", first.ID)
	}
	if first.Attempts != 1 || first.LeaseID == "" || first.Payload["why"] != "test" {
		t.Fatalf("lease shape: %+v", first)
	}
	var status, node string
	if err := conn.QueryRow(`SELECT status, node FROM jobs WHERE id = ?`, first.ID).Scan(&status, &node); err != nil {
		t.Fatal(err)
	}
	if status != "running" || node != "node-a" {
		t.Fatalf("row not leased: %s %s", status, node)
	}
}

func TestClaimSkipsJobsThatAreNotDue(t *testing.T) {
	conn := testDB(t)
	ops := newOps(t, conn)
	future := time.Now().UTC().Add(time.Hour).Format("2006-01-02T15:04:05+00:00")
	seedJob(t, conn, 1, "download", "queued", future)
	seedJob(t, conn, 2, "upload", "queued", "")

	job, err := ops.Claim("download", "node-a")
	if err != nil {
		t.Fatalf("claim: %v", err)
	}
	if job != nil {
		t.Fatalf("a job with a future run_after must not be leased: %+v", job)
	}
	other, err := ops.Claim("upload", "node-a")
	if err != nil || other == nil || other.ID != 2 {
		t.Fatalf("other kind: %+v %v", other, err)
	}
}

func TestDeferWaitsBeforeTheJobComesBack(t *testing.T) {
	conn := testDB(t)
	ops := newOps(t, conn)
	seedJob(t, conn, 1, "download", "queued", "")
	job, err := ops.Claim("download", "node-a")
	if err != nil || job == nil {
		t.Fatalf("claim: %v %v", job, err)
	}
	if err := ops.Defer(job.ID, "disk full"); err != nil {
		t.Fatalf("defer: %v", err)
	}
	again, err := ops.Claim("download", "node-a")
	if err != nil {
		t.Fatalf("claim after defer: %v", err)
	}
	if again != nil {
		t.Fatalf("a deferred job must not come back at once: %+v", again)
	}
	var status, runAfter, reason string
	if err := conn.QueryRow(`SELECT status, run_after, error FROM jobs WHERE id = 1`).
		Scan(&status, &runAfter, &reason); err != nil {
		t.Fatal(err)
	}
	if status != "queued" || runAfter == "" || reason != "disk full" {
		t.Fatalf("defer left %s/%q/%q", status, runAfter, reason)
	}
}

func TestFailRetriesThenParksTheRow(t *testing.T) {
	conn := testDB(t)
	ops := newOps(t, conn)
	ops.opts.MaxAttempts = 2
	seedMedia(t, conn, 7)
	seedJob(t, conn, 1, "download", "queued", "")

	job, _ := ops.Claim("download", "node-a")
	status, err := ops.Fail(job.ID, 7, "boom", true)
	if err != nil || status != "queued" {
		t.Fatalf("first failure: %s %v", status, err)
	}
	// the retry is queued with a backoff, so clear it to claim again at once
	if _, err := conn.Exec(`UPDATE jobs SET run_after = '' WHERE id = 1`); err != nil {
		t.Fatal(err)
	}
	job, _ = ops.Claim("download", "node-a")
	status, err = ops.Fail(job.ID, 7, "boom again", true)
	if err != nil || status != "failed" {
		t.Fatalf("second failure: %s %v", status, err)
	}
	var mediaStatus string
	if err := conn.QueryRow(`SELECT status FROM media WHERE id = 7`).Scan(&mediaStatus); err != nil {
		t.Fatal(err)
	}
	if mediaStatus != "failed" {
		t.Fatalf("media status %q", mediaStatus)
	}
}

func TestRemoteCompleteWritesMirrorsAndClearsTheLease(t *testing.T) {
	conn := testDB(t)
	ops := newOps(t, conn)
	seedMedia(t, conn, 7)
	seedJob(t, conn, 1, "download", "queued", "")
	if _, err := conn.Exec(
		`UPDATE media SET status = 'uploading', local_path = '/tmp/x.mp4', filename = 'x.mp4' WHERE id = 7`); err != nil {
		t.Fatal(err)
	}
	job, _ := ops.Claim("download", "node-a")

	mediaID, err := ops.RemoteComplete(job.ID, 2048, 42, "https://img.test/7.jpg", map[string]HostResult{
		"doodstream": {RemoteID: "abc", URL: "https://dood.test/d/abc", Error: ""},
		"streamtape": {Error: "rejected"},
		"invented":   {RemoteID: "nope"},
	})
	if err != nil || mediaID != 7 {
		t.Fatalf("complete: %d %v", mediaID, err)
	}

	var status, localPath, filename string
	var size int64
	if err := conn.QueryRow(`SELECT status, local_path, filename, size FROM media WHERE id = 7`).
		Scan(&status, &localPath, &filename, &size); err != nil {
		t.Fatal(err)
	}
	if status != "uploaded" || localPath != "" || filename != "" || size != 2048 {
		t.Fatalf("media after complete: %s %q %q %d", status, localPath, filename, size)
	}
	rows, err := conn.Query(`SELECT host, status, remote_id FROM media_hosts WHERE media_id = 7 ORDER BY host`)
	if err != nil {
		t.Fatal(err)
	}
	defer rows.Close()
	seen := map[string]string{}
	for rows.Next() {
		var host, hostStatus, remoteID string
		if err := rows.Scan(&host, &hostStatus, &remoteID); err != nil {
			t.Fatal(err)
		}
		seen[host] = hostStatus + "/" + remoteID
	}
	if seen["doodstream"] != "uploaded/abc" || seen["streamtape"] != "failed/" {
		t.Fatalf("mirror rows: %v", seen)
	}
	if _, ok := seen["invented"]; ok {
		t.Fatalf("an unknown hoster must be refused: %v", seen)
	}
	var jobStatus string
	if err := conn.QueryRow(`SELECT status FROM jobs WHERE id = 1`).Scan(&jobStatus); err != nil {
		t.Fatal(err)
	}
	if jobStatus != "done" {
		t.Fatalf("job status %q", jobStatus)
	}
}

func TestUploadConfigSkipsPausedHosts(t *testing.T) {
	conn := testDB(t)
	ops := newOps(t, conn)
	future := time.Now().UTC().Add(time.Hour).Format("2006-01-02T15:04:05+00:00")
	for key, value := range map[string]string{
		"doodstream_key":         "k1",
		"doodstream_api":         "https://dood.test/api",
		"streamtape_key":         "k2",
		"streamtape_pause_until": future,
		"upvid_key":              "",
	} {
		if _, err := conn.Exec(`INSERT INTO settings(key, value) VALUES(?, ?)`, key, value); err != nil {
			t.Fatal(err)
		}
	}
	config, err := ops.UploadConfig()
	if err != nil {
		t.Fatalf("config: %v", err)
	}
	if _, ok := config["doodstream"]; !ok {
		t.Fatalf("a configured host must be offered: %v", config)
	}
	if _, ok := config["streamtape"]; ok {
		t.Fatalf("a paused host must not be offered: %v", config)
	}
	if _, ok := config["upvid"]; ok {
		t.Fatalf("a host without a key must not be offered: %v", config)
	}
}

func TestWorkerEndpointNeedsTheToken(t *testing.T) {
	conn := testDB(t)
	ops := newOps(t, conn)
	seedJob(t, conn, 1, "download", "queued", "")
	server := NewServer(Options{Ops: ops})

	body := strings.NewReader(`{"node":"node-a","kind":"download"}`)
	req := httptest.NewRequest(http.MethodPost, "/api/worker/claim", body)
	rec := httptest.NewRecorder()
	server.ServeHTTP(rec, req)
	if rec.Code != http.StatusUnauthorized {
		t.Fatalf("claim without a token: %d %s", rec.Code, rec.Body)
	}

	req = httptest.NewRequest(http.MethodPost, "/api/worker/claim",
		strings.NewReader(`{"node":"node-a","kind":"download"}`))
	req.Header.Set("X-Worker-Token", "secret")
	rec = httptest.NewRecorder()
	server.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("claim: %d %s", rec.Code, rec.Body)
	}
	var answer struct {
		Job   *JobRow `json:"job"`
		Media *Media  `json:"media"`
	}
	if err := json.Unmarshal(rec.Body.Bytes(), &answer); err != nil {
		t.Fatalf("json: %v", err)
	}
	if answer.Job == nil || answer.Job.ID != 1 || answer.Job.LeaseID == "" {
		t.Fatalf("job: %+v", answer.Job)
	}
}

func TestWorkerProtocolIsAbsentWithoutOps(t *testing.T) {
	server := NewServer(Options{})
	req := httptest.NewRequest(http.MethodPost, "/api/worker/claim", strings.NewReader(`{}`))
	req.Header.Set("X-Worker-Token", "secret")
	rec := httptest.NewRecorder()
	server.ServeHTTP(rec, req)
	if rec.Code != http.StatusNotFound {
		t.Fatalf("a read-only server must not expose the protocol: %d", rec.Code)
	}
}

func TestUploadConfigDecodesQuotedSettings(t *testing.T) {
	conn := testDB(t)
	ops := newOps(t, conn)
	// the control plane stores every value JSON encoded
	for key, value := range map[string]string{
		"doodstream_key": `"abc123"`,
		"streamtape_key": `"xyz"`,
		"upvid_key":      `"nope"`,
	} {
		if _, err := conn.Exec(`INSERT INTO settings(key, value) VALUES(?, ?)`, key, value); err != nil {
			t.Fatal(err)
		}
	}
	config, err := ops.UploadConfig()
	if err != nil {
		t.Fatalf("config: %v", err)
	}
	dood, ok := config["doodstream"]
	if !ok {
		t.Fatalf("doodstream missing: %v", config)
	}
	if dood["key"] != "abc123" {
		t.Fatalf("key still quoted: %q", dood["key"])
	}
	if dood["api"] != "https://doodstream.com/api" {
		t.Fatalf("api default: %q", dood["api"])
	}
	if tape := config["streamtape"]; tape["api"] != "https://api.streamtape.com" {
		t.Fatalf("streamtape api default: %q", tape["api"])
	}
	if _, ok := config["byse"]; ok {
		t.Fatalf("a host the Go node cannot post to must not be offered: %v", config)
	}
}

func TestRemoteCompleteWithNoAcceptedHosterRequeuesTheRow(t *testing.T) {
	conn := testDB(t)
	ops := newOps(t, conn)
	seedMedia(t, conn, 7)
	seedJob(t, conn, 1, "download", "queued", "")
	job, _ := ops.Claim("download", "node-a")

	mediaID, err := ops.RemoteComplete(job.ID, 1024, 0, "", map[string]HostResult{
		"doodstream": {Error: "upload rejected"},
		"streamtape": {Error: "rate limited"},
	})
	if err != nil || mediaID != 7 {
		t.Fatalf("complete: %d %v", mediaID, err)
	}
	var mediaStatus, mediaError string
	var bytesDone int64
	if err := conn.QueryRow(`SELECT status, error, bytes_done FROM media WHERE id = 7`).
		Scan(&mediaStatus, &mediaError, &bytesDone); err != nil {
		t.Fatal(err)
	}
	if mediaStatus != "pending" || bytesDone != 0 {
		t.Fatalf("media %q bytes %d", mediaStatus, bytesDone)
	}
	if !strings.Contains(mediaError, "doodstream: upload rejected") {
		t.Fatalf("media error %q", mediaError)
	}
	var jobStatus, jobError string
	if err := conn.QueryRow(`SELECT status, error FROM jobs WHERE id = 1`).Scan(&jobStatus, &jobError); err != nil {
		t.Fatal(err)
	}
	if jobStatus != "failed" || !strings.Contains(jobError, "no hoster accepted") {
		t.Fatalf("job %q %q", jobStatus, jobError)
	}
}

func TestDecodeSettingHandlesQuotedAndPlainValues(t *testing.T) {
	cases := map[string]string{
		`"https://doodstream.com/api"`: "https://doodstream.com/api",
		"453922xpptc2bdabcde1d4":       "453922xpptc2bdabcde1d4",
		"":                             "",
	}
	for raw, want := range cases {
		if got := decodeSetting(raw); got != want {
			t.Fatalf("decode %q: got %q want %q", raw, got, want)
		}
	}
}
