package ovapi

import (
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"net/http"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"time"
)

// Options wires the service to the control plane's data.
type Options struct {
	DB          *DB
	Version     string
	MediaDir    string
	Secret      string
	Domains     map[string]string // hoster -> embed domain a viewer needs
	BudgetBytes int64
	Now         func() time.Time
	// Ops turns on the worker protocol; nil keeps the server read-only.
	Ops   *Ops
	Hosts []string // hoster names a node may report a mirror for
}

// Server answers the read-only API. Any state it needs (DNS answers, directory
// sizes) is cached, so a request costs a query or two.
type Server struct {
	opts    Options
	dns     *DNS
	mu      sync.Mutex
	used    int64
	usedAt  time.Time
	handler http.Handler
	now     func() time.Time
}

// NewServer builds the routes.
func NewServer(opts Options) *Server {
	if opts.Now == nil {
		opts.Now = time.Now
	}
	s := &Server{opts: opts, dns: NewDNS(5 * time.Minute), now: opts.Now}
	mux := http.NewServeMux()
	mux.HandleFunc("/api/health", s.health)
	mux.HandleFunc("/api/public/catalog", s.catalog)
	mux.HandleFunc("/api/public/catalog/meta", s.meta)
	mux.HandleFunc("/api/public/catalog/", s.item)
	mux.HandleFunc("/api/public/status", s.status)
	mux.HandleFunc("/api/public/embed/", s.embed)
	mux.HandleFunc("/api/public/pull/", s.pull)
	if opts.Ops != nil {
		s.workerAPI(mux)
	}
	s.handler = logRequests(mux)
	return s
}

// ServeHTTP lets the server run under any listener.
func (s *Server) ServeHTTP(w http.ResponseWriter, r *http.Request) { s.handler.ServeHTTP(w, r) }

func logRequests(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Cache-Control", "no-store")
		next.ServeHTTP(w, r)
	})
}

func writeJSON(w http.ResponseWriter, status int, payload any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(payload)
}

func fail(w http.ResponseWriter, status int, message string) {
	writeJSON(w, status, map[string]any{"ok": false, "error": message})
}

// isoNow matches the control plane's timestamp form (+00:00, not Z), so a
// client cannot tell which process answered.
func isoNow(now time.Time) string {
	return now.UTC().Format("2006-01-02T15:04:05+00:00")
}

// isRunning reports whether the local workers are enabled.
func (s *Server) isRunning() bool {
	return s.opts.DB.Setting("local_workers_enabled") != "false"
}

func (s *Server) liveHosts() map[string]bool {
	return s.dns.PlaybackHosts(s.opts.Domains)
}

// health proves the process is up and the catalogue is readable.
func (s *Server) health(w http.ResponseWriter, r *http.Request) {
	counts, err := s.opts.DB.Tally()
	if err != nil {
		fail(w, http.StatusInternalServerError, "database: "+err.Error())
		return
	}
	// The Cloudflare cron keepalive stamp is written by the control plane, so the
	// reader answers with the stored value instead of inventing its own.
	w.Header().Set("X-OV-API", "go")
	writeJSON(w, http.StatusOK, map[string]any{
		"ok":           true,
		"version":      s.opts.Version,
		"time":         isoNow(s.now()),
		"media":        counts.Total,
		"pipeline":     s.isRunning(),
		"keepalive_at": s.opts.DB.Setting("keepalive_at"),
	})
}

func (s *Server) catalog(w http.ResponseWriter, r *http.Request) {
	q := r.URL.Query()
	page := atoi(q.Get("page"), 1)
	limit := atoi(q.Get("limit"), 24)
	sort := q.Get("sort")
	if sort == "" {
		sort = "latest"
	}
	result, err := s.opts.DB.PublicMedia(page, limit, q.Get("q"), q.Get("tag"), sort)
	if err != nil {
		fail(w, http.StatusInternalServerError, "database: "+err.Error())
		return
	}
	ids := make([]int64, len(result.Rows))
	for i, row := range result.Rows {
		ids[i] = row.ID
	}
	ledgers, err := s.opts.DB.HostsByMedia(ids)
	if err != nil {
		fail(w, http.StatusInternalServerError, "database: "+err.Error())
		return
	}
	live := s.liveHosts()
	items := make([]Item, 0, len(result.Rows))
	for _, row := range result.Rows {
		items = append(items, PublicItem(row, ledgers[row.ID], live))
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
	pages := (result.Total + limit - 1) / limit
	if pages < 1 {
		pages = 1
	}
	writeJSON(w, http.StatusOK, map[string]any{
		"items": items, "page": page, "limit": limit, "total": result.Total, "pages": pages, "sort": sort,
	})
}

func (s *Server) meta(w http.ResponseWriter, r *http.Request) {
	coverage, err := s.opts.DB.Coverage()
	if err != nil {
		fail(w, http.StatusInternalServerError, "database: "+err.Error())
		return
	}
	tags, err := s.opts.DB.TagCounts(24)
	if err != nil {
		fail(w, http.StatusInternalServerError, "database: "+err.Error())
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{
		"total":    coverage.Total,
		"coverage": coverage,
		"tags":     tags,
	})
}

func (s *Server) item(w http.ResponseWriter, r *http.Request) {
	id, err := strconv.ParseInt(strings.TrimPrefix(r.URL.Path, "/api/public/catalog/"), 10, 64)
	if err != nil {
		fail(w, http.StatusNotFound, "not found")
		return
	}
	row, err := s.opts.DB.PublicItem(id)
	if err != nil {
		fail(w, http.StatusNotFound, "not found")
		return
	}
	ledger, err := s.opts.DB.HostsFor(id)
	if err != nil {
		fail(w, http.StatusInternalServerError, "database: "+err.Error())
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"item": PublicItem(row, ledger, s.liveHosts())})
}

func (s *Server) status(w http.ResponseWriter, r *http.Request) {
	counts, err := s.opts.DB.Tally()
	if err != nil {
		fail(w, http.StatusInternalServerError, "database: "+err.Error())
		return
	}
	queue, err := s.opts.DB.Queue()
	if err != nil {
		fail(w, http.StatusInternalServerError, "database: "+err.Error())
		return
	}
	used := s.diskUsed()
	budget := s.opts.BudgetBytes
	media := map[string]int{}
	for status, n := range counts.Media {
		media[status] = n
	}
	media["total"] = counts.Total
	queues := map[string]map[string]int{}
	for _, kind := range []string{"download", "upload", "crawl", "monitor"} {
		counts := queue[kind]
		queues[kind] = map[string]int{
			"queued": counts["queued"], "running": counts["running"],
			"done": counts["done"], "failed": counts["failed"],
		}
	}
	playback := map[string]bool{}
	for host := range s.opts.Domains {
		live := s.dns.Live(s.opts.Domains[host])
		playback[host] = live == nil || *live
	}
	writeJSON(w, http.StatusOK, map[string]any{
		"source":     "control",
		"updated_at": isoNow(s.now()),
		"version":    "catalogue-2",
		"pipeline": map[string]any{
			"running":        s.isRunning(),
			"storage_ok":     budget == 0 || used <= budget,
			"upload_blocked": "",
			"storage": map[string]any{
				"used_bytes":   used,
				"used_human":   human(used),
				"budget_bytes": budget,
				"budget_human": human(budget),
			},
			"queue": queue,
			"mode":  "control",
		},
		"media":        media,
		"remote":       counts.Remote,
		"keepalive_at": s.opts.DB.Setting("keepalive_at"),
		"hosts":        map[string]any{"playback": playback},
		"queues":       queues,
	})
}

// diskUsed walks the media directory, cached for half a minute: the number only
// moves when a download finishes or a purge runs.
func (s *Server) diskUsed() int64 {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.opts.MediaDir == "" {
		return 0
	}
	if !s.usedAt.IsZero() && s.now().Sub(s.usedAt) < 30*time.Second {
		return s.used
	}
	var total int64
	_ = filepath.WalkDir(s.opts.MediaDir, func(path string, d fs.DirEntry, err error) error {
		if err != nil || d.IsDir() {
			return nil
		}
		if info, err := d.Info(); err == nil {
			total += info.Size()
		}
		return nil
	})
	s.used, s.usedAt = total, s.now()
	return total
}

// embed redirects to the hoster's player for a slot, the same mapping the
// website's player uses.
func (s *Server) embed(w http.ResponseWriter, r *http.Request) {
	rest := strings.TrimPrefix(r.URL.Path, "/api/public/embed/")
	parts := strings.Split(rest, "/")
	if len(parts) != 2 {
		fail(w, http.StatusNotFound, "bad slot")
		return
	}
	id, err := strconv.ParseInt(parts[0], 10, 64)
	if err != nil {
		fail(w, http.StatusNotFound, "bad slot")
		return
	}
	slot := map[string]string{
		"1": "doodstream", "2": "streamtape", "3": "upvid", "4": "upvid",
		"5": "hoster3", "6": "byse", "7": "byse_backup",
	}[parts[1]]
	if slot == "" {
		fail(w, http.StatusNotFound, "bad slot")
		return
	}
	ledger, err := s.opts.DB.HostsFor(id)
	if err != nil {
		fail(w, http.StatusInternalServerError, "database: "+err.Error())
		return
	}
	target := firstNonEmpty(ledger[slot].Embed, ledger[slot].URL)
	if target == "" {
		fail(w, http.StatusNotFound, "not mirrored")
		return
	}
	http.Redirect(w, r, target, http.StatusFound)
}

// pull hands a local file to a hoster that has to fetch it itself, guarded by
// the same signed link the control plane mints.
func (s *Server) pull(w http.ResponseWriter, r *http.Request) {
	id, err := strconv.ParseInt(strings.TrimPrefix(r.URL.Path, "/api/public/pull/"), 10, 64)
	if err != nil {
		fail(w, http.StatusNotFound, "expired link")
		return
	}
	q := r.URL.Query()
	expires := int64(atoi(q.Get("e"), 0))
	if !VerifyPull(s.opts.Secret, id, expires, q.Get("s"), s.now().Unix()) {
		fail(w, http.StatusNotFound, "expired link")
		return
	}
	row, err := s.opts.DB.Media(id)
	if err != nil || row.LocalPath == "" {
		fail(w, http.StatusNotFound, "no local file")
		return
	}
	file, err := os.Open(row.LocalPath)
	if err != nil {
		fail(w, http.StatusNotFound, "no local file")
		return
	}
	defer file.Close()
	info, err := file.Stat()
	if err != nil || info.IsDir() {
		fail(w, http.StatusNotFound, "no local file")
		return
	}
	w.Header().Set("Content-Type", "video/mp4")
	w.Header().Set("Content-Disposition", fmt.Sprintf("attachment; filename=%q", filepath.Base(row.LocalPath)))
	w.Header().Set("Accept-Ranges", "bytes")
	w.Header().Set("X-Robots-Tag", "noindex")
	http.ServeContent(w, r, filepath.Base(row.LocalPath), info.ModTime(), file)
}

func atoi(value string, fallback int) int {
	if value == "" {
		return fallback
	}
	n, err := strconv.Atoi(value)
	if err != nil {
		return fallback
	}
	return n
}

// ErrNotFound is returned by helpers that could not resolve a row.
var ErrNotFound = errors.New("not found")

// human is the byte formatter the dashboard and website both expect.
func human(bytes int64) string {
	const unit = 1024
	if bytes < unit {
		return fmt.Sprintf("%d B", bytes)
	}
	div, exp := int64(unit), 0
	for n := bytes / unit; n >= unit; n /= unit {
		div *= unit
		exp++
	}
	return fmt.Sprintf("%.1f %ciB", float64(bytes)/float64(div), "KMGTPE"[exp])
}
