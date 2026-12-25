package main

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestClaimSendsTokenAndNodeAndReadsTheJob(t *testing.T) {
	var gotAuth, gotKind string
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		gotAuth = r.Header.Get("X-Worker-Token")
		var body map[string]string
		_ = json.NewDecoder(r.Body).Decode(&body)
		gotKind = body["kind"]
		if body["node"] != "go-test" {
			t.Errorf("node = %q", body["node"])
		}
		_, _ = io.WriteString(w, `{
          "job": {"id": 7, "kind": "download", "lease_id": "abc", "attempts": 1, "payload": {}},
          "media": {"id": 41, "page_url": "https://jav.guru/1/x/", "url": "https://cdn/1.mp4", "title": "T"},
          "upload": {"doodstream": {"api": "https://api.dood", "domain": "https://dsvplay.com", "key": "k"}},
          "limits": {"max_file_bytes": 1024, "job_timeout_seconds": 900}
        }`)
	}))
	defer server.Close()

	claim, err := NewControl(server.URL, "secret", "go-test").Claim(context.Background(), "download")
	if err != nil {
		t.Fatalf("claim: %v", err)
	}
	if gotAuth != "secret" || gotKind != "download" {
		t.Fatalf("auth=%q kind=%q", gotAuth, gotKind)
	}
	if claim.Job == nil || claim.Job.ID != 7 || claim.Job.LeaseID != "abc" {
		t.Fatalf("job = %+v", claim.Job)
	}
	if claim.Media == nil || claim.Media.URL != "https://cdn/1.mp4" {
		t.Fatalf("media = %+v", claim.Media)
	}
	if claim.Upload["doodstream"].Key != "k" || claim.Limits.MaxFileBytes != 1024 {
		t.Fatalf("upload/limits = %+v %+v", claim.Upload, claim.Limits)
	}
}

func TestEmptyQueueIsNotAnError(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		_, _ = io.WriteString(w, `{"job": null}`)
	}))
	defer server.Close()

	claim, err := NewControl(server.URL, "t", "n").Claim(context.Background(), "download")
	if err != nil {
		t.Fatalf("claim: %v", err)
	}
	if claim.Job != nil {
		t.Fatalf("job = %+v, want nil", claim.Job)
	}
}

func TestRemoteCompletePostsEveryMirror(t *testing.T) {
	var received RemoteResult
	var path string
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		path = r.URL.Path
		_ = json.NewDecoder(r.Body).Decode(&received)
		_, _ = io.WriteString(w, `{"ok": true}`)
	}))
	defer server.Close()

	control := NewControl(server.URL, "t", "node-1")
	err := control.RemoteComplete(context.Background(), RemoteResult{
		JobID: 9, Size: 512, Duration: 12.5,
		Hosts: map[string]Uploaded{
			"doodstream": {RemoteID: "abc", URL: "https://dood/e/abc"},
			"hoster3":    {RemoteID: "g1", URL: "https://gofile.io/d/g1"},
		},
	})
	if err != nil {
		t.Fatalf("remote complete: %v", err)
	}
	if path != "/api/worker/remote-complete" {
		t.Fatalf("path = %q", path)
	}
	if received.Node != "node-1" || received.Hosts["doodstream"].RemoteID != "abc" {
		t.Fatalf("payload = %+v", received)
	}
	if received.Duration != 12.5 || received.Size != 512 {
		t.Fatalf("probe fields = %+v", received)
	}
}

func TestFailuresAreReportedWithTheReason(t *testing.T) {
	var body map[string]any
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_ = json.NewDecoder(r.Body).Decode(&body)
		_, _ = io.WriteString(w, `{"ok": true, "status": "queued"}`)
	}))
	defer server.Close()

	control := NewControl(server.URL, "t", "n")
	if err := control.Fail(context.Background(), 3, 55, "ffprobe: no video stream", true); err != nil {
		t.Fatalf("fail: %v", err)
	}
	if body["error"] != "ffprobe: no video stream" || body["retry"] != true {
		t.Fatalf("body = %+v", body)
	}
	if !strings.Contains(server.URL, "http") {
		t.Fatal("unreachable")
	}
}
