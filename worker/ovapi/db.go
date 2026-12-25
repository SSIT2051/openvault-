// Package ovapi is the compiled read path for OnionVault: the same public
// catalogue contract the Python control plane serves, answered straight from
// the SQLite file so a viewer request never queues behind a download job.
package ovapi

import (
	"database/sql"
	"encoding/json"
	"fmt"
	"net/url"
	"sort"
	"strconv"
	"strings"

	_ "modernc.org/sqlite"
)

// DB is a read-only view of the control plane's database.
type DB struct {
	conn *sql.DB
}

// Open attaches to the database in read-only mode. The control plane keeps
// writing to the same file, so the reader takes WAL snapshots and waits on a
// busy write instead of failing the request.
func Open(path string) (*DB, error) {
	dsn := fmt.Sprintf("file:%s?mode=ro&_pragma=busy_timeout(5000)", url.PathEscape(path))
	conn, err := sql.Open("sqlite", dsn)
	if err != nil {
		return nil, err
	}
	conn.SetMaxOpenConns(4)
	if err := conn.Ping(); err != nil {
		conn.Close()
		return nil, err
	}
	return &DB{conn: conn}, nil
}

// Close releases the connection pool.
func (d *DB) Close() error { return d.conn.Close() }

// Setting returns a stored setting, or "" when it was never written. Values are
// stored as JSON scalars, so a string arrives quoted and has to be decoded.
func (d *DB) Setting(key string) string {
	var raw string
	if err := d.conn.QueryRow("SELECT value FROM settings WHERE key = ?", key).Scan(&raw); err != nil {
		return ""
	}
	var value any
	if err := json.Unmarshal([]byte(raw), &value); err == nil {
		switch typed := value.(type) {
		case string:
			return typed
		case bool:
			if typed {
				return "true"
			}
			return "false"
		case float64:
			return strconv.FormatFloat(typed, 'f', -1, 64)
		}
	}
	return raw
}

// Media is one catalogue row.
type Media struct {
	ID          int64
	SiteID      int64
	PageURL     string
	URL         string
	Title       string
	Tags        string
	Filename    string
	Size        int64
	Duration    float64
	Status      string
	ThumbURL    string
	ThumbSplash bool
	LocalPath   string
	Source      string
	Views       int64
	RemoteViews int64
	CreatedAt   string
}

const mediaColumns = `m.id, COALESCE(m.site_id,0), m.page_url, m.url, m.title, m.tags, m.filename,
	m.size, m.duration, m.status, m.thumb_url, m.thumb_splash, m.local_path, m.source,
	m.views, m.remote_views, m.created_at`

func scanMedia(row interface{ Scan(...any) error }) (Media, error) {
	var m Media
	err := row.Scan(&m.ID, &m.SiteID, &m.PageURL, &m.URL, &m.Title, &m.Tags, &m.Filename,
		&m.Size, &m.Duration, &m.Status, &m.ThumbURL, &m.ThumbSplash, &m.LocalPath, &m.Source,
		&m.Views, &m.RemoteViews, &m.CreatedAt)
	return m, err
}

// HostRow is one hoster's record for a media row.
type HostRow struct {
	Host     string
	RemoteID string
	URL      string
	Embed    string
	Page     string
	Thumb    string
	Status   string
}

// Catalogue is one page of the public catalogue.
type Catalogue struct {
	Rows  []Media
	Total int
}

const publicStatuses = "('uploaded','purged','downloaded','uploading')"
const mirrored = "EXISTS (SELECT 1 FROM media_hosts h WHERE h.media_id = m.id AND h.status = 'uploaded')"

// PublicMedia answers the catalogue query: mirrored rows in the requested order.
func (d *DB) PublicMedia(page, limit int, q, tag, sort string) (Catalogue, error) {
	where := []string{"m.status IN " + publicStatuses, mirrored}
	var args []any
	if q != "" {
		where = append(where, "m.title LIKE ?")
		args = append(args, "%"+q+"%")
	}
	if tag != "" {
		where = append(where, "(',' || lower(m.tags) || ',') LIKE ?")
		args = append(args, "%"+strings.ToLower(tag)+"%")
	}
	order := "m.created_at DESC, m.id DESC"
	switch sort {
	case "old":
		order = "m.created_at ASC, m.id ASC"
	case "best":
		order = "m.views DESC, m.remote_views DESC, m.id DESC"
	}
	clause := strings.Join(where, " AND ")
	var total int
	if err := d.conn.QueryRow("SELECT COUNT(*) FROM media m WHERE "+clause, args...).Scan(&total); err != nil {
		return Catalogue{}, err
	}
	if limit < 1 {
		limit = 24
	}
	if limit > 100 {
		limit = 100
	}
	if page < 1 {
		page = 1
	}
	rows, err := d.conn.Query(
		"SELECT "+mediaColumns+" FROM media m WHERE "+clause+" ORDER BY "+order+" LIMIT ? OFFSET ?",
		append(args, limit, (page-1)*limit)...)
	if err != nil {
		return Catalogue{}, err
	}
	defer rows.Close()
	out := Catalogue{Total: total}
	for rows.Next() {
		m, err := scanMedia(rows)
		if err != nil {
			return Catalogue{}, err
		}
		out.Rows = append(out.Rows, m)
	}
	return out, rows.Err()
}

// PublicItem returns one browseable row, or sql.ErrNoRows.
func (d *DB) PublicItem(id int64) (Media, error) {
	row := d.conn.QueryRow(
		"SELECT "+mediaColumns+" FROM media m WHERE m.id = ? AND m.status IN "+publicStatuses, id)
	return scanMedia(row)
}

// Media returns any row, whatever its status.
func (d *DB) Media(id int64) (Media, error) {
	row := d.conn.QueryRow("SELECT "+mediaColumns+" FROM media m WHERE m.id = ?", id)
	return scanMedia(row)
}

// HostsFor returns the hoster ledger of one row keyed by host name.
func (d *DB) HostsFor(id int64) (map[string]HostRow, error) {
	rows, err := d.conn.Query(
		"SELECT host, remote_id, url, embed, page, thumb, status FROM media_hosts WHERE media_id = ?", id)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	out := map[string]HostRow{}
	for rows.Next() {
		var h HostRow
		if err := rows.Scan(&h.Host, &h.RemoteID, &h.URL, &h.Embed, &h.Page, &h.Thumb, &h.Status); err != nil {
			return nil, err
		}
		out[h.Host] = h
	}
	return out, rows.Err()
}

// HostsByMedia returns the ledger for a whole page in one query.
func (d *DB) HostsByMedia(ids []int64) (map[int64]map[string]HostRow, error) {
	out := map[int64]map[string]HostRow{}
	if len(ids) == 0 {
		return out, nil
	}
	placeholders := make([]string, len(ids))
	args := make([]any, len(ids))
	for i, id := range ids {
		placeholders[i] = "?"
		args[i] = id
	}
	rows, err := d.conn.Query(
		"SELECT media_id, host, remote_id, url, embed, page, thumb, status FROM media_hosts "+
			"WHERE media_id IN ("+strings.Join(placeholders, ",")+")", args...)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	for rows.Next() {
		var id int64
		var h HostRow
		if err := rows.Scan(&id, &h.Host, &h.RemoteID, &h.URL, &h.Embed, &h.Page, &h.Thumb, &h.Status); err != nil {
			return nil, err
		}
		if out[id] == nil {
			out[id] = map[string]HostRow{}
		}
		out[id][h.Host] = h
	}
	return out, rows.Err()
}

// Counts is the media and hoster tally behind /api/public/status.
type Counts struct {
	Media  map[string]int
	Total  int
	Remote map[string]int
}

// Tally reads the status counters in one pass.
func (d *DB) Tally() (Counts, error) {
	out := Counts{Media: map[string]int{}, Remote: map[string]int{
		"total": 0, "hd1": 0, "hd2": 0, "hd3": 0, "hd4": 0, "hd5": 0, "backup": 0,
	}}
	rows, err := d.conn.Query("SELECT status, COUNT(*) FROM media GROUP BY status")
	if err != nil {
		return out, err
	}
	for rows.Next() {
		var status string
		var n int
		if err := rows.Scan(&status, &n); err != nil {
			rows.Close()
			return out, err
		}
		out.Media[status] = n
		out.Total += n
	}
	rows.Close()
	if err := rows.Err(); err != nil {
		return out, err
	}
	hosts, err := d.conn.Query(
		"SELECT host, COUNT(*) FROM media_hosts WHERE status = 'uploaded' GROUP BY host")
	if err != nil {
		return out, err
	}
	defer hosts.Close()
	for hosts.Next() {
		var host string
		var n int
		if err := hosts.Scan(&host, &n); err != nil {
			return out, err
		}
		switch host {
		case "doodstream":
			out.Remote["hd1"] = n
		case "streamtape":
			out.Remote["hd2"] = n
		case "upvid":
			out.Remote["hd3"] += n
		case "byse":
			out.Remote["hd4"] = n
		case "hoster3":
			out.Remote["hd4"] += n
		case "byse_backup":
			out.Remote["backup"] = n
			out.Remote["hd5"] = n
		}
	}
	out.Remote["total"] = out.Total
	return out, hosts.Err()
}

// Coverage is the mirror tally the website's footer and the meta endpoint show.
type Coverage struct {
	Total    int            `json:"total"`
	HD1      int            `json:"hd1"`
	HD2      int            `json:"hd2"`
	HD3      int            `json:"hd3"`
	HD4      int            `json:"hd4"`
	HD5      int            `json:"hd5"`
	Backup   int            `json:"backup"`
	Both     int            `json:"both"`
	AllHosts int            `json:"all_hosts"`
	Hosts    map[string]int `json:"hosts"`
}

// Coverage counts playable rows, how many carry two or three copies, and the
// per-hoster tally. It matches Db.catalogue_coverage in the control plane.
func (d *DB) Coverage() (Coverage, error) {
	out := Coverage{Hosts: map[string]int{}}
	rows, err := d.conn.Query(
		"SELECT m.id, COUNT(DISTINCT h.host) FROM media m " +
			"JOIN media_hosts h ON h.media_id = m.id AND h.status = 'uploaded' GROUP BY m.id")
	if err != nil {
		return out, err
	}
	for rows.Next() {
		var id int64
		var hosts int
		if err := rows.Scan(&id, &hosts); err != nil {
			rows.Close()
			return out, err
		}
		out.Total++
		if hosts >= 2 {
			out.Both++
		}
		if hosts >= 3 {
			out.AllHosts++
		}
	}
	rows.Close()
	if err := rows.Err(); err != nil {
		return out, err
	}
	perHost, err := d.conn.Query(
		"SELECT host, COUNT(*) FROM media_hosts WHERE status = 'uploaded' GROUP BY host")
	if err != nil {
		return out, err
	}
	defer perHost.Close()
	for perHost.Next() {
		var host string
		var n int
		if err := perHost.Scan(&host, &n); err != nil {
			return out, err
		}
		out.Hosts[host] = n
	}
	out.HD1 = out.Hosts["doodstream"]
	out.HD2 = out.Hosts["streamtape"]
	out.HD3 = out.Hosts["upvid"]
	if out.Hosts["byse"] > 0 {
		out.HD4 = out.Hosts["byse"]
	} else {
		out.HD4 = out.Hosts["hoster3"]
	}
	out.HD5 = out.Hosts["byse_backup"]
	if out.HD5 > 0 {
		out.Backup = out.HD5
	} else {
		out.Backup = out.Hosts["upvid"]
	}
	return out, perHost.Err()
}

// Tag is one catalogue tag and how many rows carry it.
type Tag struct {
	Tag   string `json:"tag"`
	Count int    `json:"count"`
}

// TagCounts ranks the tags of published rows, the same order the control plane
// uses (count desc, then name) so the tag rail does not reshuffle.
func (d *DB) TagCounts(limit int) ([]Tag, error) {
	rows, err := d.conn.Query(
		"SELECT tags FROM media WHERE status IN " + publicStatuses + " AND tags != ''")
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	counts := map[string]int{}
	for rows.Next() {
		var tags string
		if err := rows.Scan(&tags); err != nil {
			return nil, err
		}
		for _, tag := range strings.Split(tags, ",") {
			tag = strings.ToLower(strings.TrimSpace(tag))
			if tag != "" {
				counts[tag]++
			}
		}
	}
	out := make([]Tag, 0, len(counts))
	for tag, n := range counts {
		out = append(out, Tag{Tag: tag, Count: n})
	}
	sort.Slice(out, func(i, j int) bool {
		if out[i].Count != out[j].Count {
			return out[i].Count > out[j].Count
		}
		return out[i].Tag < out[j].Tag
	})
	if limit > 0 && len(out) > limit {
		out = out[:limit]
	}
	return out, rows.Err()
}

// Queue is the job tally per kind.
func (d *DB) Queue() (map[string]map[string]int, error) {
	out := map[string]map[string]int{}
	rows, err := d.conn.Query("SELECT kind, status, COUNT(*) FROM jobs GROUP BY kind, status")
	if err != nil {
		return out, err
	}
	defer rows.Close()
	for rows.Next() {
		var kind, status string
		var n int
		if err := rows.Scan(&kind, &status, &n); err != nil {
			return out, err
		}
		if out[kind] == nil {
			out[kind] = map[string]int{}
		}
		out[kind][status] = n
	}
	return out, rows.Err()
}
