package main

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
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

func TestUnknownHostWithApiFallsBackToDoodProtocol(t *testing.T) {
	mux := http.NewServeMux()
	server := httptest.NewServer(mux)
	defer server.Close()
	mux.HandleFunc("/upload/server", func(w http.ResponseWriter, _ *http.Request) {
		_ = json.NewEncoder(w).Encode(map[string]any{"result": server.URL + "/up"})
	})
	mux.HandleFunc("/up", func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
		_ = json.NewEncoder(w).Encode(map[string]any{"result": map[string]any{"filecode": "gen1"}})
	})

	mirror, err := UploadTo(context.Background(), "newhost", HostConfig{API: server.URL, Key: "k"}, tempFile(t), "clip")
	if err != nil {
		t.Fatalf("upload: %v", err)
	}
	if mirror.RemoteID != "gen1" {
		t.Fatalf("mirror = %+v", mirror)
	}
}
