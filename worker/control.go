package main

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"strings"
	"time"
)

// HostConfig is the upload material the control plane hands out per hoster.
type HostConfig struct {
	API    string `json:"api"`
	Domain string `json:"domain"`
	Login  string `json:"login"`
	Key    string `json:"key"`
}

// Media is the row a download job belongs to.
type Media struct {
	ID       int64   `json:"id"`
	PageURL  string  `json:"page_url"`
	URL      string  `json:"url"`
	Title    string  `json:"title"`
	Size     int64   `json:"size"`
	Duration float64 `json:"duration"`
}

// Job is one leased unit of work.
type Job struct {
	ID       int64          `json:"id"`
	Kind     string         `json:"kind"`
	LeaseID  string         `json:"lease_id"`
	Attempts int            `json:"attempts"`
	Payload  map[string]any `json:"payload"`
}

// Claim is the answer to a claim: either an empty slot or a full assignment.
type Claim struct {
	Job    *Job                  `json:"job"`
	Media  *Media                `json:"media"`
	Upload map[string]HostConfig `json:"upload"`
	Limits struct {
		MaxFileBytes      int64 `json:"max_file_bytes"`
		JobTimeoutSeconds int   `json:"job_timeout_seconds"`
	} `json:"limits"`
}

// Uploaded is one hoster's result, in the shape remote-complete reads.
type Uploaded struct {
	RemoteID string `json:"remote_id"`
	URL      string `json:"url"`
	Embed    string `json:"embed"`
	Page     string `json:"page"`
	Thumb    string `json:"thumb"`
	Error    string `json:"error,omitempty"`
}

// RemoteResult is the remote-complete payload.
type RemoteResult struct {
	JobID    int64               `json:"job_id"`
	Node     string              `json:"node"`
	Size     int64               `json:"size"`
	Duration float64             `json:"duration"`
	Thumb    string              `json:"thumb"`
	Hosts    map[string]Uploaded `json:"hosts"`
}

// Control talks to the OnionVault control plane.
type Control struct {
	Base  string
	Token string
	Node  string
	HTTP  *http.Client
}

func NewControl(base, token, node string) *Control {
	return &Control{
		Base:  strings.TrimRight(base, "/"),
		Token: token,
		Node:  node,
		HTTP:  &http.Client{Timeout: 120 * time.Second},
	}
}

func (c *Control) do(ctx context.Context, method, path string, body any, out any) error {
	var reader io.Reader
	if body != nil {
		blob, err := json.Marshal(body)
		if err != nil {
			return err
		}
		reader = bytes.NewReader(blob)
	}
	req, err := http.NewRequestWithContext(ctx, method, c.Base+path, reader)
	if err != nil {
		return err
	}
	req.Header.Set("X-Worker-Token", c.Token)
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	resp, err := c.HTTP.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	payload, err := io.ReadAll(io.LimitReader(resp.Body, 1<<20))
	if err != nil {
		return err
	}
	if resp.StatusCode >= 400 {
		return fmt.Errorf("%s %s: HTTP %d: %s", method, path, resp.StatusCode, strings.TrimSpace(string(payload)))
	}
	if out == nil {
		return nil
	}
	if err := json.Unmarshal(payload, out); err != nil {
		return fmt.Errorf("%s %s: bad json: %w", method, path, err)
	}
	return nil
}

// Claim leases one job, or returns a Claim with a nil Job when the queue is dry.
func (c *Control) Claim(ctx context.Context, kind string) (*Claim, error) {
	out := &Claim{}
	err := c.do(ctx, http.MethodPost, "/api/worker/claim", map[string]string{"node": c.Node, "kind": kind}, out)
	return out, err
}

// Alive tells the control plane an idle node is up. Claiming work used to be
// the only way to become visible, so an empty queue made a healthy box vanish
// from the dashboard after five minutes.
func (c *Control) Alive(ctx context.Context, version string) error {
        return c.do(ctx, http.MethodPost, "/api/worker/alive", map[string]any{
                "node": c.Node, "kind": "worker", "version": version,
        }, nil)
}

func (c *Control) Heartbeat(ctx context.Context, jobID int64, lease, phase string) error {
	return c.do(ctx, http.MethodPost, "/api/worker/heartbeat", map[string]any{
		"job_id": jobID, "lease_id": lease, "phase": phase, "node": c.Node,
	}, nil)
}

func (c *Control) Fail(ctx context.Context, jobID int64, mediaID int64, reason string, retry bool) error {
	return c.do(ctx, http.MethodPost, "/api/worker/fail", map[string]any{
		"job_id": jobID, "media_id": mediaID, "error": reason, "retry": retry,
	}, nil)
}

// Resolved is what the control plane found on a page its site adapters own.
type Resolved struct {
	OK         bool              `json:"ok"`
	StreamURL  string            `json:"stream_url"`
	Candidates []string          `json:"candidates"`
	Referer    string            `json:"referer"`
	Headers    map[string]string `json:"headers"`
	Duration   float64           `json:"duration"`
	Error      string            `json:"error"`
}

// Resolve asks the control plane for the stream links of one media row. The
// plane holds the site adapters; this node only speaks yt-dlp and plain links.
func (c *Control) Resolve(ctx context.Context, mediaID int64) (*Resolved, error) {
	out := &Resolved{}
	if err := c.do(ctx, http.MethodPost, "/api/worker/resolve", map[string]any{
		"media_id": mediaID,
	}, out); err != nil {
		return nil, err
	}
	return out, nil
}

func (c *Control) Defer(ctx context.Context, jobID int64, reason string) error {
	return c.do(ctx, http.MethodPost, "/api/worker/defer", map[string]any{
		"job_id": jobID, "reason": reason,
	}, nil)
}

func (c *Control) RemoteComplete(ctx context.Context, result RemoteResult) error {
	result.Node = c.Node
	return c.do(ctx, http.MethodPost, "/api/worker/remote-complete", result, nil)
}
