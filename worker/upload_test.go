package main

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func tempFile(t *testing.T) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), "000001__clip.mp4")
	if err := os.WriteFile(path, []byte("fake video bytes"), 0o644); err != nil {
		t.Fatalf("write: %v", err)
	}
	return path
}

func TestDoodUploadTakesTheServerUrlAndReturnsTheCode(t *testing.T) {
	mux := http.NewServeMux()
	upload := httptest.NewServer(mux)
	defer upload.Close()

	mux.HandleFunc("/upload/server", func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Query().Get("key") != "dood-key" {
			t.Errorf("key = %q", r.URL.Query().Get("key"))
		}
		_ = json.NewEncoder(w).Encode(map[string]any{"result": upload.URL + "/upload/01"})
	})
	mux.HandleFunc("/upload/01", func(w http.ResponseWriter, r *http.Request) {
		if err := r.ParseMultipartForm(1 << 20); err != nil {
			t.Errorf("multipart: %v", err)
			return
		}
		if r.FormValue("api_key") != "dood-key" {
			t.Errorf("api_key = %q", r.FormValue("api_key"))
		}
		if _, _, err := r.FormFile("file"); err != nil {
			t.Errorf("file part: %v", err)
		}
		_ = json.NewEncoder(w).Encode(map[string]any{
			"result": []any{map[string]any{"filecode": "abc123", "embed": "https://dsvplay.com/e/abc123"}},
		})
	})

	mirror, err := UploadTo(context.Background(), "doodstream", HostConfig{
		API: upload.URL, Domain: "https://dsvplay.com", Key: "dood-key",
	}, tempFile(t), "clip")
	if err != nil {
		t.Fatalf("upload: %v", err)
	}
	if mirror.RemoteID != "abc123" || mirror.URL != "https://dsvplay.com/e/abc123" {
		t.Fatalf("mirror = %+v", mirror)
	}
	if mirror.Page != "https://dsvplay.com/d/abc123" {
		t.Fatalf("page = %q", mirror.Page)
	}
}

func TestStreamtapeUploadUsesTheTicket(t *testing.T) {
	mux := http.NewServeMux()
	server := httptest.NewServer(mux)
	defer server.Close()

	mux.HandleFunc("/file/ul", func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Query().Get("key") != "tape-key" || r.URL.Query().Get("login") != "me" {
			t.Errorf("query = %q", r.URL.RawQuery)
		}
		_ = json.NewEncoder(w).Encode(map[string]any{"result": server.URL + "/upload/02"})
	})
	mux.HandleFunc("/upload/02", func(w http.ResponseWriter, r *http.Request) {
		if err := r.ParseMultipartForm(1 << 20); err != nil {
			t.Errorf("multipart: %v", err)
			return
		}
		_ = json.NewEncoder(w).Encode(map[string]any{"result": map[string]any{"id": "tape99"}})
	})

	mirror, err := UploadTo(context.Background(), "streamtape", HostConfig{
		API: server.URL, Domain: "https://streamtape.com", Key: "tape-key", Login: "me",
	}, tempFile(t), "clip")
	if err != nil {
		t.Fatalf("upload: %v", err)
	}
	if mirror.RemoteID != "tape99" || mirror.URL != "https://streamtape.com/v/tape99" {
		t.Fatalf("mirror = %+v", mirror)
	}
}

func TestGofileUploadAsksForAServerFirst(t *testing.T) {
	mux := http.NewServeMux()
	server := httptest.NewServer(mux)
	defer server.Close()

	mux.HandleFunc("/servers", func(w http.ResponseWriter, _ *http.Request) {
		_ = json.NewEncoder(w).Encode(map[string]any{
			"data": map[string]any{"servers": []any{map[string]any{"name": "store1"}}},
		})
	})
	mux.HandleFunc("/contents/uploadfile", func(w http.ResponseWriter, r *http.Request) {
		if err := r.ParseMultipartForm(1 << 20); err != nil {
			t.Errorf("multipart: %v", err)
			return
		}
		_ = json.NewEncoder(w).Encode(map[string]any{
			"data": map[string]any{"id": "gofile-id", "downloadPage": "https://gofile.io/d/gofile-id"},
		})
	})

	originalServers, originalUpload := gofileServersURL, gofileUploadURL
	defer func() { gofileServersURL, gofileUploadURL = originalServers, originalUpload }()
	gofileServersURL = server.URL + "/servers"
	gofileUploadURL = func(string) string { return server.URL + "/contents/uploadfile" }

	mirror, err := UploadTo(context.Background(), "hoster3", HostConfig{}, tempFile(t), "clip")
	if err != nil {
		t.Fatalf("upload: %v", err)
	}
	if mirror.RemoteID != "gofile-id" || mirror.URL != "https://gofile.io/d/gofile-id" {
		t.Fatalf("mirror = %+v", mirror)
	}
}

func TestUnknownHostIsRefusedInsteadOfSentDoodProtocol(t *testing.T) {
	// Guessing a hoster's protocol from the presence of an API URL is how every
	// remote job sent UpVid a Dood-style /upload/server call and got its 404 page.
	if _, err := UploadTo(context.Background(), "newhost", HostConfig{API: "https://example.test", Key: "k"}, tempFile(t), "clip"); err == nil {
		t.Fatal("an unknown host should be refused")
	} else if !strings.Contains(err.Error(), "no upload protocol") {
		t.Fatalf("error = %v", err)
	}
}

func TestUpvidUploadsPresignedPartsAndWaitsForLive(t *testing.T) {
	mux := http.NewServeMux()
	srv := httptest.NewServer(mux)
	defer srv.Close()

	parts, completes, polls := 0, 0, 0
	mux.HandleFunc("/api/uploads", func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			t.Errorf("start method = %s", r.Method)
		}
		if r.Header.Get("Authorization") != "Bearer upk-test" {
			t.Errorf("authorization = %q", r.Header.Get("Authorization"))
		}
		var body map[string]any
		_ = json.NewDecoder(r.Body).Decode(&body)
		if body["name"] == nil || body["size"] == nil || body["mime"] != "video/mp4" {
			t.Errorf("start body = %v", body)
		}
		_ = json.NewEncoder(w).Encode(map[string]any{
			"uploadId": "up_1",
			"publicId": "pub_1",
			"partSize": 5,
			"parts": []any{
				map[string]any{"partNumber": 1, "url": srv.URL + "/s3/1"},
				map[string]any{"partNumber": 2, "url": srv.URL + "/s3/2"},
			},
		})
	})
	mux.HandleFunc("/s3/", func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPut {
			t.Errorf("part method = %s", r.Method)
		}
		blob, _ := io.ReadAll(r.Body)
		if len(blob) == 0 {
			t.Errorf("empty part %s", r.URL.Path)
		}
		parts++
		w.Header().Set("ETag", `"tag-`+r.URL.Path[len(r.URL.Path)-1:]+`"`)
		w.WriteHeader(http.StatusOK)
	})
	mux.HandleFunc("/api/uploads/up_1/complete", func(w http.ResponseWriter, r *http.Request) {
		completes++
		var body struct {
			Parts []map[string]any `json:"parts"`
		}
		_ = json.NewDecoder(r.Body).Decode(&body)
		if len(body.Parts) != 2 || body.Parts[0]["etag"] == "" || body.Parts[1]["partNumber"] == nil {
			t.Errorf("complete body = %+v", body)
		}
		_ = json.NewEncoder(w).Encode(map[string]any{"ok": true})
	})
	mux.HandleFunc("/api/files/pub_1/status", func(w http.ResponseWriter, r *http.Request) {
		polls++
		if polls < 2 {
			_ = json.NewEncoder(w).Encode(map[string]any{"status": "processing", "progress": 40})
			return
		}
		_ = json.NewEncoder(w).Encode(map[string]any{"status": "live"})
	})
	mux.HandleFunc("/api/files/pub_1", func(w http.ResponseWriter, r *http.Request) {
		_ = json.NewEncoder(w).Encode(map[string]any{
			"publicId":     "pub_1",
			"url":          "https://cdn.upvid.io/pub_1.mp4",
			"pageUrl":      "https://upvid.io/f/pub_1",
			"thumbnailUrl": "https://cdn.upvid.io/pub_1.jpg",
		})
	})

	mirror, err := UploadTo(context.Background(), "upvid", HostConfig{
		API: srv.URL + "/api", Domain: "upvid.io", Key: "upk-test",
	}, tempFile(t), "clip")
	if err != nil {
		t.Fatalf("upload: %v", err)
	}
	if parts != 2 || completes != 1 || polls != 2 {
		t.Fatalf("parts=%d completes=%d polls=%d", parts, completes, polls)
	}
	if mirror.RemoteID != "pub_1" || mirror.URL != "https://cdn.upvid.io/pub_1.mp4" {
		t.Fatalf("mirror = %+v", mirror)
	}
	if mirror.Embed != "https://cdn.upvid.io/pub_1.mp4" || mirror.Thumb != "https://cdn.upvid.io/pub_1.jpg" {
		t.Fatalf("mirror = %+v", mirror)
	}
}

func TestUpvidRejectedFileIsAnError(t *testing.T) {
	mux := http.NewServeMux()
	srv := httptest.NewServer(mux)
	defer srv.Close()
	mux.HandleFunc("/api/uploads", func(w http.ResponseWriter, r *http.Request) {
		_ = json.NewEncoder(w).Encode(map[string]any{
			"uploadId": "up_2", "publicId": "pub_2", "partSize": 1024,
			"parts": []any{map[string]any{"partNumber": 1, "url": srv.URL + "/s3/1"}},
		})
	})
	mux.HandleFunc("/s3/1", func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("ETag", `"a"`)
	})
	mux.HandleFunc("/api/uploads/up_2/complete", func(w http.ResponseWriter, _ *http.Request) {
		_ = json.NewEncoder(w).Encode(map[string]any{"ok": true})
	})
	mux.HandleFunc("/api/files/pub_2/status", func(w http.ResponseWriter, _ *http.Request) {
		_ = json.NewEncoder(w).Encode(map[string]any{"status": "rejected", "reason": "This file type isn't allowed"})
	})

	_, err := UploadTo(context.Background(), "upvid", HostConfig{
		API: srv.URL + "/api", Domain: "upvid.io", Key: "upk-test",
	}, tempFile(t), "clip")
	if err == nil || !strings.Contains(err.Error(), "file type isn't allowed") {
		t.Fatalf("error = %v", err)
	}
}

func TestByseUploadsInPartsThenPollsForTheCode(t *testing.T) {
	mux := http.NewServeMux()
	srv := httptest.NewServer(mux)
	defer srv.Close()

	parts := 0
	stateCalls := 0
	mux.HandleFunc("/uploads", func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer byse-key" {
			t.Errorf("authorization = %q", r.Header.Get("Authorization"))
		}
		var body map[string]any
		_ = json.NewDecoder(r.Body).Decode(&body)
		if body["file_name"] == "" || body["size_bytes"] == nil {
			t.Errorf("start body = %v", body)
		}
		_ = json.NewEncoder(w).Encode(map[string]any{"data": map[string]any{
			"id":        "up_1",
			"part_url":  srv.URL + "/part/{n}",
			"part_size": 5,
			"parts":     3,
			"state_url": srv.URL + "/state",
		}})
	})
	mux.HandleFunc("/part/", func(w http.ResponseWriter, r *http.Request) {
		// Byse takes the parts with POST and drops a PUT mid-body.
		if r.Method != http.MethodPost {
			t.Errorf("part method = %s, want POST", r.Method)
			http.Error(w, "method_not_allowed", http.StatusMethodNotAllowed)
			return
		}
		blob, _ := io.ReadAll(r.Body)
		if len(blob) == 0 {
			t.Errorf("empty part %s", r.URL.Path)
		}
		parts++
		w.WriteHeader(http.StatusOK)
	})
	mux.HandleFunc("/state", func(w http.ResponseWriter, r *http.Request) {
		stateCalls++
		if stateCalls < 2 {
			_ = json.NewEncoder(w).Encode(map[string]any{"data": map[string]any{"state": "processing"}})
			return
		}
		_ = json.NewEncoder(w).Encode(map[string]any{"data": map[string]any{"code": "code123"}})
	})
	mux.HandleFunc("/files/code123", func(w http.ResponseWriter, r *http.Request) {
		_ = json.NewEncoder(w).Encode(map[string]any{"data": map[string]any{
			"watch_url": "https://byse.sx/watch/code123",
			"embed_url": "https://byse.sx/embed/code123",
			"images":    map[string]any{"thumb": "https://byse.sx/t/code123.jpg"},
		}})
	})

	mirror, err := UploadTo(context.Background(), "byse", HostConfig{
		API: srv.URL, Key: "byse-key",
	}, tempFile(t), "a clip")
	if err != nil {
		t.Fatalf("upload: %v", err)
	}
	if mirror.RemoteID != "code123" || mirror.Embed != "https://byse.sx/embed/code123" {
		t.Fatalf("mirror = %+v", mirror)
	}
	if mirror.Thumb != "https://byse.sx/t/code123.jpg" {
		t.Fatalf("thumb = %q", mirror.Thumb)
	}
	if parts != 3 || stateCalls < 2 {
		t.Fatalf("parts %d state calls %d", parts, stateCalls)
	}
}

func TestByseFindsTheCodeInTheListingWhenTheStateStaysQuiet(t *testing.T) {
	path := tempFile(t)
	info, err := os.Stat(path)
	if err != nil {
		t.Fatalf("stat: %v", err)
	}
	mux := http.NewServeMux()
	srv := httptest.NewServer(mux)
	defer srv.Close()

	mux.HandleFunc("/uploads", func(w http.ResponseWriter, r *http.Request) {
		_ = json.NewEncoder(w).Encode(map[string]any{"data": map[string]any{
			"id":        "up_2",
			"part_url":  srv.URL + "/part/{n}",
			"part_size": info.Size(),
			"parts":     1,
			"state_url": srv.URL + "/state",
		}})
	})
	mux.HandleFunc("/part/", func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			http.Error(w, "method_not_allowed", http.StatusMethodNotAllowed)
			return
		}
		w.WriteHeader(http.StatusOK)
	})
	// The state answer never reports the code, which is what a big upload does.
	mux.HandleFunc("/state", func(w http.ResponseWriter, r *http.Request) {
		_ = json.NewEncoder(w).Encode(map[string]any{"state": "receiving"})
	})
	mux.HandleFunc("/files", func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Query().Get("search") == "" {
			t.Errorf("listing asked without a search word")
		}
		_ = json.NewEncoder(w).Encode(map[string]any{"data": []any{
			map[string]any{"code": "byselate", "size_bytes": info.Size(), "status": "ready"},
		}})
	})
	mux.HandleFunc("/files/byselate", func(w http.ResponseWriter, r *http.Request) {
		_ = json.NewEncoder(w).Encode(map[string]any{"data": map[string]any{
			"watch_url": "https://byse.sx/watch/byselate",
			"embed_url": "https://byse.sx/embed/byselate",
		}})
	})

	mirror, err := UploadTo(context.Background(), "byse", HostConfig{
		API: srv.URL, Key: "byse-key",
	}, path, "a clip")
	if err != nil {
		t.Fatalf("upload: %v", err)
	}
	if mirror.RemoteID != "byselate" || mirror.Embed != "https://byse.sx/embed/byselate" {
		t.Fatalf("mirror = %+v", mirror)
	}
}

func TestUploadSendsAContentLengthNotAChunkedBody(t *testing.T) {
	// A bare pipe sends a chunked body; Streamtape answers that with 500 and
	// Dood's nginx with 400, which failed every remote upload for a while.
	mux := http.NewServeMux()
	srv := httptest.NewServer(mux)
	defer srv.Close()

	var declared int64 = -1
	var received int64 = -1
	var chunked []string
	mux.HandleFunc("/upload/server", func(w http.ResponseWriter, _ *http.Request) {
		_ = json.NewEncoder(w).Encode(map[string]any{"result": srv.URL + "/up"})
	})
	mux.HandleFunc("/up", func(w http.ResponseWriter, r *http.Request) {
		declared = r.ContentLength
		chunked = r.TransferEncoding
		blob, _ := io.ReadAll(r.Body)
		received = int64(len(blob))
		_ = json.NewEncoder(w).Encode(map[string]any{"result": map[string]any{"filecode": "c1"}})
	})

	if _, err := UploadTo(context.Background(), "doodstream", HostConfig{API: srv.URL, Key: "k"}, tempFile(t), "clip"); err != nil {
		t.Fatalf("upload: %v", err)
	}
	if len(chunked) != 0 {
		t.Fatalf("transfer encoding = %v", chunked)
	}
	if declared <= 0 || declared != received {
		t.Fatalf("declared %d bytes, sent %d", declared, received)
	}
}
