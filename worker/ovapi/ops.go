// Worker protocol in Go: the write half of the control plane. The Python loop
// keeps crawling and scheduling; a node that speaks this file's HTTP end can be
// leased, heartbeated and completed without a Python process in the path.
package ovapi

import (
	"crypto/rand"
	"crypto/subtle"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"net/url"
	"strings"
	"time"

	_ "modernc.org/sqlite"
)

// OpsOptions configures the write side.
type OpsOptions struct {
	Token        string
	MaxFileBytes int64
	MaxAttempts  int64
	Now          func() time.Time
	// Hosts is the allow list a node may report a mirror for; empty means
	// the built-in table, never "anything goes".
	Hosts []string
}

// defaultHosts mirrors hosts.HOSTS in the control plane.
var defaultHosts = []string{"doodstream", "streamtape", "byse", "byse_backup", "upvid", "hoster3"}

// Ops answers the worker protocol straight from the control plane's SQLite
// file. Every write is a single statement, so a claim cannot be handed to two
// nodes even when the Python loop is writing at the same moment.
type Ops struct {
	conn    *sql.DB
	opts    OpsOptions
	allowed map[string]bool
}

// OpenOps attaches read-write to the database. busy_timeout lets a write wait
// for the Python loop's short transactions instead of failing the request.
func OpenOps(path string, opts OpsOptions) (*Ops, error) {
	if opts.Now == nil {
		opts.Now = time.Now
	}
	dsn := fmt.Sprintf("file:%s?_pragma=busy_timeout(10000)&_pragma=journal_mode(WAL)&_pragma=synchronous(NORMAL)",
		url.PathEscape(path))
	conn, err := sql.Open("sqlite", dsn)
	if err != nil {
		return nil, err
	}
	// One connection: SQLite takes one writer, and a pool would only queue
	// inside the driver where busy_timeout cannot see it.
	conn.SetMaxOpenConns(1)
	if err := conn.Ping(); err != nil {
		conn.Close()
		return nil, err
	}
	allowed := map[string]bool{}
	hosts := opts.Hosts
	if len(hosts) == 0 {
		hosts = defaultHosts
	}
	for _, host := range hosts {
		allowed[host] = true
	}
	return &Ops{conn: conn, opts: opts, allowed: allowed}, nil
}

// Close releases the database handle.
func (o *Ops) Close() error { return o.conn.Close() }

// Authorized compares the token in constant time.
func (o *Ops) Authorized(token string) bool {
	if o.opts.Token == "" {
		return false
	}
	return subtle.ConstantTimeCompare([]byte(token), []byte(o.opts.Token)) == 1
}

func (o *Ops) now() string {
	return o.opts.Now().UTC().Format("2006-01-02T15:04:05+00:00")
}

func newLease() string {
	buf := make([]byte, 16)
	if _, err := rand.Read(buf); err != nil {
		return fmt.Sprintf("%d", time.Now().UnixNano())
	}
	return hex.EncodeToString(buf)
}

// TouchNode records that a node is alive, which is what /nodes and the
// dashboard read.
func (o *Ops) TouchNode(name, kind string, detail map[string]any) error {
	if name == "" {
		return nil
	}
	if kind == "" {
		kind = "worker"
	}
	blob, _ := json.Marshal(detail)
	_, err := o.conn.Exec(
		`INSERT INTO nodes(name, kind, last_seen, detail) VALUES(?, ?, ?, ?)
		 ON CONFLICT(name) DO UPDATE SET kind = excluded.kind, last_seen = excluded.last_seen,
		 detail = excluded.detail`,
		truncate(name, 80), truncate(kind, 20), o.now(), truncate(string(blob), 2000),
	)
	return err
}

// Claim leases the oldest ready job of one kind, or returns nil when the queue
// is dry. One UPDATE ... RETURNING does both the pick and the lease, so two
// nodes asking at once can never receive the same row.
func (o *Ops) Claim(kind, node string) (*JobRow, error) {
	if kind == "" {
		kind = "download"
	}
	lease := newLease()
	now := o.now()
	row := o.conn.QueryRow(
		`UPDATE jobs SET status = 'running', node = ?, lease_id = ?, heartbeat_at = ?,
		 attempts = attempts + 1, updated_at = ?, error = ''
		 WHERE id = (SELECT id FROM jobs WHERE kind = ? AND status = 'queued'
		 AND (run_after = '' OR run_after <= ?) ORDER BY id LIMIT 1)
		 RETURNING id, kind, media_id, lease_id, attempts, payload`,
		node, lease, now, now, kind, now,
	)
	job := &JobRow{}
	var payload string
	if err := row.Scan(&job.ID, &job.Kind, &job.MediaID, &job.LeaseID, &job.Attempts, &payload); err != nil {
		if strings.Contains(err.Error(), "no rows") {
			return nil, nil
		}
		return nil, err
	}
	job.Payload = map[string]any{}
	if payload != "" {
		_ = json.Unmarshal([]byte(payload), &job.Payload)
	}
	return job, nil
}

// WorkerMedia is the row a worker needs to fetch, in the shape the Go node
// decodes; the catalogue type in db.go is a different, bigger row.
type WorkerMedia struct {
	ID       int64   `json:"id"`
	PageURL  string  `json:"page_url"`
	URL      string  `json:"url"`
	Title    string  `json:"title"`
	Size     int64   `json:"size"`
	Duration float64 `json:"duration"`
}

// Media returns the row a worker needs to fetch, in the same shape the Python
// control plane answers with.
func (o *Ops) Media(id int64) (*WorkerMedia, error) {
	row := o.conn.QueryRow(
		`SELECT id, page_url, url, title, size, duration FROM media WHERE id = ?`, id)
	media := &WorkerMedia{}
	var pageURL, rawURL, title sql.NullString
	var size sql.NullInt64
	var duration sql.NullFloat64
	if err := row.Scan(&media.ID, &pageURL, &rawURL, &title, &size, &duration); err != nil {
		if strings.Contains(err.Error(), "no rows") {
			return nil, nil
		}
		return nil, err
	}
	media.PageURL, media.URL, media.Title = pageURL.String, rawURL.String, title.String
	media.Size, media.Duration = size.Int64, duration.Float64
	return media, nil
}

// Heartbeat keeps a lease alive; the reaper frees a job whose heartbeat stops.
func (o *Ops) Heartbeat(jobID int64, lease, phase string) error {
	now := o.now()
	if phase != "" {
		_, err := o.conn.Exec(
			`UPDATE jobs SET heartbeat_at = ?, updated_at = ?, phase = ? WHERE id = ? AND lease_id = ?`,
			now, now, phase, jobID, lease)
		return err
	}
	_, err := o.conn.Exec(
		`UPDATE jobs SET heartbeat_at = ?, updated_at = ? WHERE id = ? AND lease_id = ?`,
		now, now, jobID, lease)
	return err
}

// Defer puts the job back with a growing wait; without the wait a node would
// claim the same job in a tight loop.
func (o *Ops) Defer(jobID int64, reason string) error {
	var attempts int64
	if err := o.conn.QueryRow(`SELECT attempts FROM jobs WHERE id = ?`, jobID).Scan(&attempts); err != nil {
		if strings.Contains(err.Error(), "no rows") {
			return nil
		}
		return err
	}
	wait := 300 * max64(1, attempts)
	if wait > 3600 {
		wait = 3600
	}
	if wait < 30 {
		wait = 30
	}
	until := o.opts.Now().UTC().Add(time.Duration(wait) * time.Second).Format("2006-01-02T15:04:05+00:00")
	_, err := o.conn.Exec(
		`UPDATE jobs SET status = 'queued', node = '', lease_id = '', heartbeat_at = '',
		 run_after = ?, error = ?, updated_at = ? WHERE id = ?`,
		until, truncate(reason, 500), o.now(), jobID)
	return err
}

// Fail retries with a backoff until the attempts are spent, then marks the row
// failed so it stops asking. It reports the status it settled on.
func (o *Ops) Fail(jobID, mediaID int64, reason string, retry bool) (string, error) {
	var attempts int64
	if err := o.conn.QueryRow(`SELECT attempts FROM jobs WHERE id = ?`, jobID).Scan(&attempts); err != nil {
		if strings.Contains(err.Error(), "no rows") {
			return "missing", nil
		}
		return "", err
	}
	status := "failed"
	runAfter := ""
	if retry && attempts < max64(1, o.opts.MaxAttempts) {
		status = "queued"
		wait := 120 * max64(1, attempts)
		if wait > 3600 {
			wait = 3600
		}
		runAfter = o.opts.Now().UTC().Add(time.Duration(wait) * time.Second).Format("2006-01-02T15:04:05+00:00")
	}
	if _, err := o.conn.Exec(
		`UPDATE jobs SET status = ?, error = ?, updated_at = ?, node = '', lease_id = '',
		 heartbeat_at = '', run_after = ? WHERE id = ?`,
		status, truncate(reason, 500), o.now(), runAfter, jobID); err != nil {
		return "", err
	}
	if mediaID > 0 && status == "failed" {
		_, err := o.conn.Exec(
			`UPDATE media SET status = 'failed', error = ?, updated_at = ? WHERE id = ?`,
			truncate(reason, 300), o.now(), mediaID)
		return status, err
	}
	return status, nil
}

// HostResult is one hoster's answer from a node that uploaded the file itself.
type HostResult struct {
	RemoteID string `json:"remote_id"`
	URL      string `json:"url"`
	Embed    string `json:"embed"`
	Page     string `json:"page"`
	Thumb    string `json:"thumb"`
	Error    string `json:"error"`
}

// RemoteComplete records a node's finished job: the mirror rows, the file size
// and the purge decision inputs, then clears the lease. Media bytes never cross
// this call — the node uploaded them itself.
func (o *Ops) RemoteComplete(jobID int64, size int64, duration float64, thumb string,
	uploads map[string]HostResult) (int64, error) {
	var mediaID sql.NullInt64
	if err := o.conn.QueryRow(`SELECT media_id FROM jobs WHERE id = ?`, jobID).Scan(&mediaID); err != nil {
		if strings.Contains(err.Error(), "no rows") {
			return 0, nil
		}
		return 0, err
	}
	if !mediaID.Valid {
		return 0, nil
	}
	id := mediaID.Int64
	tx, err := o.conn.Begin()
	if err != nil {
		return id, err
	}
	defer tx.Rollback()
	now := o.now()
	accepted := false
	failures := []string{}
	for host, info := range uploads {
		if !o.allowed[host] {
			continue
		}
		hostStatus := "failed"
		if info.RemoteID != "" {
			hostStatus = "uploaded"
			accepted = true
		} else {
			failures = append(failures, host+": "+firstNonEmpty(info.Error, "no remote id"))
		}
		if _, err := tx.Exec(
			`INSERT INTO media_hosts(media_id, host, remote_id, url, embed, page, thumb, status, error, updated_at)
			 VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
			 ON CONFLICT(media_id, host) DO UPDATE SET remote_id = excluded.remote_id, url = excluded.url,
			 embed = excluded.embed, page = excluded.page, thumb = excluded.thumb,
			 status = excluded.status, error = excluded.error, updated_at = excluded.updated_at`,
			id, host, info.RemoteID, info.URL, info.Embed, info.Page, info.Thumb, hostStatus, info.Error, now,
		); err != nil {
			return id, err
		}
	}
	// The node deletes its copy after this call, so a file no hoster took has to
	// be fetched again: park the row back in the queue instead of calling it
	// published, otherwise the catalogue keeps an item nobody can play.
	mediaStatus, jobStatus, reason := "uploaded", "done", ""
	if !accepted {
		mediaStatus, jobStatus = "pending", "failed"
		reason = "no hoster accepted the file: " + strings.Join(failures, "; ")
	}
	sets := `updated_at = ?, status = ?, local_path = '', filename = '', bytes_done = 0, error = ?`
	args := []any{now, mediaStatus, reason}
	if size > 0 {
		sets += `, size = ?`
		args = append(args, size)
	}
	if duration > 0 {
		sets += `, duration = ?`
		args = append(args, duration)
	}
	if thumb != "" {
		sets += `, thumb_url = ?`
		args = append(args, thumb)
	}
	args = append(args, id)
	if _, err := tx.Exec(`UPDATE media SET `+sets+` WHERE id = ?`, args...); err != nil {
		return id, err
	}
	if _, err := tx.Exec(
		`UPDATE jobs SET status = ?, node = '', lease_id = '', heartbeat_at = '',
		 error = ?, updated_at = ? WHERE id = ?`, jobStatus, reason, now, jobID); err != nil {
		return id, err
	}
	return id, tx.Commit()
}

// UploadConfig answers the hoster keys a node needs, skipping paused hosts so a
// rate-limited hoster is not handed out with every claim.
func (o *Ops) UploadConfig() (map[string]map[string]string, error) {
	rows, err := o.conn.Query(`SELECT key, value FROM settings`)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	settings := map[string]string{}
	for rows.Next() {
		var key, value string
		if err := rows.Scan(&key, &value); err != nil {
			return nil, err
		}
		settings[key] = decodeSetting(value)
	}
	out := map[string]map[string]string{}
	now := o.now()
	for _, host := range uploadHosts {
		key := settings[host+"_key"]
		if key == "" {
			continue
		}
		if pause := settings[host+"_pause_until"]; pause != "" && pause > now {
			continue
		}
		entry := map[string]string{
			"api":    settings[host+"_api"],
			"domain": settings[host+"_domain"],
			"login":  settings[host+"_login"],
			"key":    key,
		}
		for field, fallback := range hostDefaults[host] {
			if entry[field] == "" {
				entry[field] = fallback
			}
		}
		out[host] = entry
	}
	return out, nil
}

// uploadHosts are the hosters a Go node can actually post to; a host it cannot
// speak to is left out rather than handed out as a guaranteed failure.
var uploadHosts = []string{"doodstream", "streamtape", "byse", "byse_backup", "hoster3", "gofile"}

// hostDefaults fill in the endpoints the settings table leaves out.
var hostDefaults = map[string]map[string]string{
	"doodstream":  {"api": "https://doodstream.com/api", "domain": "https://doodstream.com"},
	"streamtape":  {"api": "https://api.streamtape.com", "domain": "https://streamtape.com"},
	"byse":        {"api": "https://api.byse.sx/v2", "domain": "https://byse.sx"},
	"byse_backup": {"api": "https://api.byse.sx/v2", "domain": "https://byse.sx"},
}

// decodeSetting unwraps the JSON encoding the control plane stores values in, so
// "\"https://doodstream.com/api\"" arrives as a plain URL.
func decodeSetting(raw string) string {
	var text string
	if err := json.Unmarshal([]byte(raw), &text); err == nil {
		return text
	}
	return raw
}

// NodeRow is one entry of the node report.
type NodeRow struct {
	Name     string `json:"name"`
	Kind     string `json:"kind"`
	LastSeen string `json:"last_seen"`
	Running  int64  `json:"running"`
}

// Nodes lists the nodes with their live running counts, which is how the
// dashboard answers "is the fleet alive".
func (o *Ops) Nodes() ([]NodeRow, error) {
	out := []NodeRow{}
	rows, err := o.conn.Query(
		`SELECT n.name, n.kind, n.last_seen,
		 (SELECT COUNT(*) FROM jobs j WHERE j.node = n.name AND j.status = 'running')
		 FROM nodes n ORDER BY n.name`)
	if err != nil {
		if strings.Contains(err.Error(), "no such table") {
			return out, nil
		}
		return nil, err
	}
	defer rows.Close()
	for rows.Next() {
		var row NodeRow
		var seen sql.NullString
		if err := rows.Scan(&row.Name, &row.Kind, &seen, &row.Running); err != nil {
			return nil, err
		}
		row.LastSeen = seen.String
		out = append(out, row)
	}
	return out, rows.Err()
}

// JobRow is a leased job as the node reads it.
type JobRow struct {
	ID       int64          `json:"id"`
	Kind     string         `json:"kind"`
	MediaID  sql.NullInt64  `json:"-"`
	LeaseID  string         `json:"lease_id"`
	Attempts int64          `json:"attempts"`
	Payload  map[string]any `json:"payload"`
}

func truncate(value string, limit int) string {
	if len(value) <= limit {
		return value
	}
	return value[:limit]
}

func max64(a, b int64) int64 {
	if a > b {
		return a
	}
	return b
}
