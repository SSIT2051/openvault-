// HTTP surface of the worker protocol, so a node can be driven by this binary
// alone: claim, heartbeat, defer, fail, remote-complete and the node report.
package ovapi

import (
	"encoding/json"
	"net/http"
	"time"
)

// workerAPI mounts the protocol under /api/worker/.
func (s *Server) workerAPI(mux *http.ServeMux) {
	mux.HandleFunc("/api/worker/claim", s.opsClaim)
	mux.HandleFunc("/api/worker/heartbeat", s.opsHeartbeat)
	mux.HandleFunc("/api/worker/defer", s.opsDefer)
	mux.HandleFunc("/api/worker/fail", s.opsFail)
	mux.HandleFunc("/api/worker/remote-complete", s.opsRemoteComplete)
	mux.HandleFunc("/api/worker/nodes", s.opsNodes)
}

// authorized reads the node token from the header or the query string, the two
// places the Go node and curl use.
func (s *Server) authorized(r *http.Request) bool {
	if s.opts.Ops == nil {
		return false
	}
	token := r.Header.Get("X-Worker-Token")
	if token == "" {
		token = r.URL.Query().Get("token")
	}
	return s.opts.Ops.Authorized(token)
}

func (s *Server) workerOnly(w http.ResponseWriter, r *http.Request) bool {
	if s.opts.Ops == nil {
		fail(w, http.StatusNotImplemented, "worker protocol disabled")
		return false
	}
	if !s.authorized(r) {
		fail(w, http.StatusUnauthorized, "bad worker token")
		return false
	}
	if r.Method != http.MethodPost {
		fail(w, http.StatusMethodNotAllowed, "POST only")
		return false
	}
	return true
}

func decode(w http.ResponseWriter, r *http.Request, out any) bool {
	body := http.MaxBytesReader(w, r.Body, 1<<20)
	if err := json.NewDecoder(body).Decode(out); err != nil && err.Error() != "EOF" {
		fail(w, http.StatusBadRequest, "bad json")
		return false
	}
	return true
}

func (s *Server) opsClaim(w http.ResponseWriter, r *http.Request) {
	if !s.workerOnly(w, r) {
		return
	}
	var body struct {
		Node string `json:"node"`
		Kind string `json:"kind"`
	}
	if !decode(w, r, &body) {
		return
	}
	if body.Node == "" {
		body.Node = "remote"
	}
	if body.Kind == "" {
		body.Kind = "download"
	}
	job, err := s.opts.Ops.Claim(body.Kind, body.Node)
	if err != nil {
		fail(w, http.StatusInternalServerError, err.Error())
		return
	}
	if job == nil {
		writeJSON(w, http.StatusOK, map[string]any{"job": nil})
		return
	}
	_ = s.opts.Ops.TouchNode(body.Node, "worker", map[string]any{"kind": body.Kind})
	var media *WorkerMedia
	if job.MediaID.Valid {
		media, _ = s.opts.Ops.Media(job.MediaID.Int64)
	}
	upload, err := s.opts.Ops.UploadConfig()
	if err != nil {
		fail(w, http.StatusInternalServerError, err.Error())
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{
		"job": map[string]any{
			"id":       job.ID,
			"kind":     job.Kind,
			"lease_id": job.LeaseID,
			"attempts": job.Attempts,
			"payload":  job.Payload,
		},
		"media":  media,
		"upload": upload,
		"limits": map[string]any{
			"max_file_bytes":      s.opts.Ops.opts.MaxFileBytes,
			"job_timeout_seconds": 900,
		},
	})
}

func (s *Server) opsHeartbeat(w http.ResponseWriter, r *http.Request) {
	if !s.workerOnly(w, r) {
		return
	}
	var body struct {
		JobID   int64  `json:"job_id"`
		LeaseID string `json:"lease_id"`
		Phase   string `json:"phase"`
		Node    string `json:"node"`
	}
	if !decode(w, r, &body) {
		return
	}
	if err := s.opts.Ops.Heartbeat(body.JobID, body.LeaseID, body.Phase); err != nil {
		fail(w, http.StatusInternalServerError, err.Error())
		return
	}
	if body.Node != "" {
		_ = s.opts.Ops.TouchNode(body.Node, "worker", map[string]any{"phase": body.Phase})
	}
	writeJSON(w, http.StatusOK, map[string]any{"ok": true})
}

func (s *Server) opsDefer(w http.ResponseWriter, r *http.Request) {
	if !s.workerOnly(w, r) {
		return
	}
	var body struct {
		JobID  int64  `json:"job_id"`
		Reason string `json:"reason"`
	}
	if !decode(w, r, &body) {
		return
	}
	if err := s.opts.Ops.Defer(body.JobID, body.Reason); err != nil {
		fail(w, http.StatusInternalServerError, err.Error())
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"ok": true})
}

func (s *Server) opsFail(w http.ResponseWriter, r *http.Request) {
	if !s.workerOnly(w, r) {
		return
	}
	var body struct {
		JobID   int64  `json:"job_id"`
		MediaID int64  `json:"media_id"`
		Error   string `json:"error"`
		Retry   *bool  `json:"retry"`
	}
	if !decode(w, r, &body) {
		return
	}
	retry := true
	if body.Retry != nil {
		retry = *body.Retry
	}
	status, err := s.opts.Ops.Fail(body.JobID, body.MediaID, body.Error, retry)
	if err != nil {
		fail(w, http.StatusInternalServerError, err.Error())
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"ok": true, "status": status})
}

func (s *Server) opsRemoteComplete(w http.ResponseWriter, r *http.Request) {
	if !s.workerOnly(w, r) {
		return
	}
	var body struct {
		JobID    int64                 `json:"job_id"`
		Node     string                `json:"node"`
		Size     int64                 `json:"size"`
		Duration float64               `json:"duration"`
		Thumb    string                `json:"thumb"`
		Hosts    map[string]HostResult `json:"hosts"`
	}
	if !decode(w, r, &body) {
		return
	}
	mediaID, err := s.opts.Ops.RemoteComplete(
		body.JobID, body.Size, body.Duration, body.Thumb, body.Hosts)
	if err != nil {
		fail(w, http.StatusInternalServerError, err.Error())
		return
	}
	if mediaID == 0 {
		fail(w, http.StatusNotFound, "job not found")
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"ok": true, "media_id": mediaID})
}

func (s *Server) opsNodes(w http.ResponseWriter, r *http.Request) {
	if s.opts.Ops == nil {
		fail(w, http.StatusNotImplemented, "worker protocol disabled")
		return
	}
	if !s.authorized(r) {
		fail(w, http.StatusUnauthorized, "bad worker token")
		return
	}
	nodes, err := s.opts.Ops.Nodes()
	if err != nil {
		fail(w, http.StatusInternalServerError, err.Error())
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{
		"nodes": nodes,
		"now":   s.now().UTC().Format(time.RFC3339),
		"count": len(nodes),
	})
}
