package main

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
)

// makeClip renders a one second test video, so ffprobe has real work to do.
func makeClip(t *testing.T) string {
	t.Helper()
	target := filepath.Join(t.TempDir(), "clip.mp4")
	cmd := exec.Command("ffmpeg", "-v", "error", "-y",
		"-f", "lavfi", "-i", "testsrc=size=320x240:rate=15:duration=1",
		"-pix_fmt", "yuv420p", "-c:v", "libx264", "-preset", "ultrafast", target)
	if output, err := cmd.CombinedOutput(); err != nil {
		t.Skipf("ffmpeg unavailable: %v: %s", err, output)
	}
	return target
}

func TestProbeFileRejectsBytesThatAreNotVideo(t *testing.T) {
	path := filepath.Join(t.TempDir(), "notvideo.mp4")
	if err := os.WriteFile(path, []byte("<html>nope</html>"), 0o644); err != nil {
		t.Fatal(err)
	}
	if _, err := ProbeFile(context.Background(), path); err == nil {
		t.Fatal("expected a rejection for non-video bytes")
	}
}

func TestProbeFileAcceptsARealClip(t *testing.T) {
	probe, err := ProbeFile(context.Background(), makeClip(t))
	if err != nil {
		t.Fatalf("probe: %v", err)
	}
	if probe.Duration <= 0 || probe.Height != 240 || probe.Size == 0 {
		t.Fatalf("probe = %+v", probe)
	}
}

// TestRunJobDownloadsVerifiesMirrorsAndReports proves the whole Go data plane:
// claim, fetch, ffprobe, upload to three hosts, remote-complete.
func TestRunJobDownloadsVerifiesMirrorsAndReports(t *testing.T) {
	clip, err := os.ReadFile(makeClip(t))
	if err != nil {
		t.Fatal(err)
	}

	// A fake CDN that serves the clip as a direct .mp4 link.
	cdn := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		_, _ = w.Write(clip)
	}))
	defer cdn.Close()

	// Three fake hosters with the real response shapes.
	mux := http.NewServeMux()
	hosters := httptest.NewServer(mux)
	defer hosters.Close()
	mux.HandleFunc("/dood/upload/server", func(w http.ResponseWriter, _ *http.Request) {
		_ = json.NewEncoder(w).Encode(map[string]any{"result": hosters.URL + "/dood/upload"})
	})
	mux.HandleFunc("/dood/upload", func(w http.ResponseWriter, r *http.Request) {
		_ = r.ParseMultipartForm(1 << 24)
		_ = json.NewEncoder(w).Encode(map[string]any{"result": map[string]any{"filecode": "dood-1"}})
	})
	mux.HandleFunc("/tape/file/ul", func(w http.ResponseWriter, _ *http.Request) {
		_ = json.NewEncoder(w).Encode(map[string]any{"result": hosters.URL + "/tape/upload"})
	})
	mux.HandleFunc("/tape/upload", func(w http.ResponseWriter, r *http.Request) {
		_ = r.ParseMultipartForm(1 << 24)
		_ = json.NewEncoder(w).Encode(map[string]any{"result": map[string]any{"id": "tape-1"}})
	})
	mux.HandleFunc("/gofile/servers", func(w http.ResponseWriter, _ *http.Request) {
		_ = json.NewEncoder(w).Encode(map[string]any{"data": map[string]any{"servers": []any{map[string]any{"name": "s1"}}}})
	})
	mux.HandleFunc("/gofile/upload", func(w http.ResponseWriter, r *http.Request) {
		_ = r.ParseMultipartForm(1 << 24)
		_ = json.NewEncoder(w).Encode(map[string]any{"data": map[string]any{"id": "gofile-1", "downloadPage": "https://gofile.io/d/gofile-1"}})
	})
	originalServers, originalUpload := gofileServersURL, gofileUploadURL
	defer func() { gofileServersURL, gofileUploadURL = originalServers, originalUpload }()
	gofileServersURL = hosters.URL + "/gofile/servers"
	gofileUploadURL = func(string) string { return hosters.URL + "/gofile/upload" }

	// A fake control plane that hands out the job and records the report.
	var reported RemoteResult
	var phases []string
	control := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/api/worker/claim":
			_ = json.NewEncoder(w).Encode(map[string]any{
				"job":   map[string]any{"id": 12, "kind": "download", "lease_id": "lease-12", "attempts": 1, "payload": map[string]any{}},
				"media": map[string]any{"id": 88, "page_url": "https://jav.guru/88/x/", "url": cdn.URL + "/v/clip.mp4", "title": "Test: clip / one"},
				"upload": map[string]any{
					"doodstream": map[string]string{"api": hosters.URL + "/dood", "domain": "https://dsvplay.com", "key": "k"},
					"streamtape": map[string]string{"api": hosters.URL + "/tape", "domain": "https://streamtape.com", "key": "k"},
					"hoster3":    map[string]string{},
				},
				"limits": map[string]any{"max_file_bytes": 1 << 30, "job_timeout_seconds": 900},
			})
		case "/api/worker/heartbeat":
			var body map[string]any
			_ = json.NewDecoder(r.Body).Decode(&body)
			phases = append(phases, body["phase"].(string))
			_, _ = io.WriteString(w, `{"ok": true}`)
		case "/api/worker/fail":
			var body map[string]any
			_ = json.NewDecoder(r.Body).Decode(&body)
			t.Errorf("unexpected failure: %v", body["error"])
			_, _ = io.WriteString(w, `{"ok": true}`)
		case "/api/worker/remote-complete":
			_ = json.NewDecoder(r.Body).Decode(&reported)
			_, _ = io.WriteString(w, `{"ok": true}`)
		default:
			t.Errorf("unexpected path %s", r.URL.Path)
		}
	}))
	defer control.Close()

	worker := NewControl(control.URL, "token", "go-worker")
	if err := RunLoop(context.Background(), worker, t.TempDir(), "download", 0, true); err != nil {
		t.Fatalf("run loop: %v", err)
	}

	if len(phases) != 2 || phases[0] != "download" || phases[1] != "upload" {
		t.Fatalf("phases = %v", phases)
	}
	if reported.JobID != 12 || reported.Duration <= 0 {
		t.Fatalf("report = %+v", reported)
	}
	if reported.Hosts["doodstream"].RemoteID != "dood-1" {
		t.Fatalf("dood = %+v", reported.Hosts["doodstream"])
	}
	if reported.Hosts["streamtape"].RemoteID != "tape-1" {
		t.Fatalf("streamtape = %+v", reported.Hosts["streamtape"])
	}
	if reported.Hosts["hoster3"].RemoteID != "gofile-1" {
		t.Fatalf("hoster3 = %+v", reported.Hosts["hoster3"])
	}
}

func TestDirectURLOnlyAcceptsRealFiles(t *testing.T) {
	cases := map[string]bool{
		"https://cdn.example.com/a/b.mp4":                  true,
		"https://cdn.example.com/a/b.m3u8?token=1":         false,
		"https://www.pornhub.com/view_video.php?viewkey=1": false,
		"https://www.xvideos.com/video.abc/title":          false,
		"https://cosplaytele.com/some-post/":               false,
	}
	for url, want := range cases {
		if got := directURL(&Media{URL: url}); got != want {
			t.Errorf("directURL(%q) = %v, want %v", url, got, want)
		}
	}
}

func TestSafeNameKeepsItReadable(t *testing.T) {
	if got := safeName(`a/b\c:d*e?"f<>g|`); got != "a b c d e f g" {
		t.Fatalf("safeName = %q", got)
	}
	if got := safeName("   "); got != "video" {
		t.Fatalf("empty title = %q", got)
	}
}

func TestNeedsSiteResolverSeparatesAMissingExtractorFromANetworkError(t *testing.T) {
	unsupported := errors.New("yt-dlp: exit status 1: ERROR: Unsupported URL: https://jav.guru/1093475/aarm-047/")
	if !needsSiteResolver(unsupported) {
		t.Fatalf("an unsupported page must go back to the resolver")
	}
	network := errors.New("yt-dlp: exit status 1: ERROR: unable to download: connection reset by peer")
	if needsSiteResolver(network) {
		t.Fatalf("a network error is this node's own failure")
	}
}

func TestBestCandidatePrefersTheManifestOverThePagesRendition(t *testing.T) {
	resolved := &Resolved{
		StreamURL: "https://cdn.example.com/hls2/01/15356/x_240p.m3u8",
		Candidates: []string{
			"https://cdn.example.com/hls2/01/15356/x_240p.m3u8",
			"https://cdn.example.com/hls2/01/15356/x_,l,n,h,.urlset/master.m3u8",
		},
	}
	if got := bestCandidate(resolved); !strings.Contains(got, "master.m3u8") {
		t.Fatalf("bestCandidate = %q, want the master manifest", got)
	}
	if got := bestCandidate(&Resolved{StreamURL: "https://cdn.example.com/a.mp4"}); got != "https://cdn.example.com/a.mp4" {
		t.Fatalf("bestCandidate = %q, want the page stream", got)
	}
}
