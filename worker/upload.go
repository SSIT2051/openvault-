package main

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"mime/multipart"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"time"
)

var (
	// Overridable so tests can point at a local stand-in.
	gofileServersURL = "https://api.gofile.io/servers"
	gofileUploadURL  = func(server string) string {
		return fmt.Sprintf("https://%s.gofile.io/contents/uploadfile", server)
	}
)

// UploadTo pushes one file to one hoster and returns its mirror.
func UploadTo(ctx context.Context, host string, cfg HostConfig, path, title string) (Uploaded, error) {
	switch host {
	case "doodstream":
		return uploadDood(ctx, cfg, path)
	case "streamtape":
		return uploadStreamtape(ctx, cfg, path)
	case "hoster3", "gofile":
		return uploadGofile(ctx, cfg, path)
	}
	if cfg.API != "" {
		return uploadDood(ctx, cfg, path)
	}
	return Uploaded{}, fmt.Errorf("%s: no upload protocol", host)
}

func uploadHTTP() *http.Client {
	return &http.Client{Timeout: 90 * time.Minute}
}

func getJSON(ctx context.Context, target string, query url.Values, out any) error {
	if len(query) > 0 {
		target += "?" + query.Encode()
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, target, nil)
	if err != nil {
		return err
	}
	resp, err := uploadHTTP().Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	body, err := io.ReadAll(io.LimitReader(resp.Body, 1<<20))
	if err != nil {
		return err
	}
	if resp.StatusCode >= 400 {
		return fmt.Errorf("%s: HTTP %d: %s", target, resp.StatusCode, strings.TrimSpace(string(body)))
	}
	return json.Unmarshal(body, out)
}

func multipartBody(path string, field string, values map[string]string) (*bytes.Buffer, string, error) {
	buf := &bytes.Buffer{}
	writer := multipart.NewWriter(buf)
	for key, value := range values {
		if err := writer.WriteField(key, value); err != nil {
			return nil, "", err
		}
	}
	file, err := os.Open(path)
	if err != nil {
		return nil, "", err
	}
	defer file.Close()
	part, err := writer.CreateFormFile(field, filepath.Base(path))
	if err != nil {
		return nil, "", err
	}
	if _, err := io.Copy(part, file); err != nil {
		return nil, "", err
	}
	if err := writer.Close(); err != nil {
		return nil, "", err
	}
	return buf, writer.FormDataContentType(), nil
}

func postFile(ctx context.Context, target string, path string, values map[string]string, out any) error {
	body, contentType, err := multipartBody(path, "file", values)
	if err != nil {
		return err
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, target, body)
	if err != nil {
		return err
	}
	req.Header.Set("Content-Type", contentType)
	resp, err := uploadHTTP().Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	payload, err := io.ReadAll(io.LimitReader(resp.Body, 1<<20))
	if err != nil {
		return err
	}
	if resp.StatusCode >= 400 {
		return fmt.Errorf("%s: HTTP %d: %s", target, resp.StatusCode, strings.TrimSpace(string(payload)))
	}
	return json.Unmarshal(payload, out)
}

// doodResult digs the file code out of Dood's dict-or-list answer.
func doodResult(result any) (code, embed string) {
	for _, item := range asList(result) {
		row, ok := item.(map[string]any)
		if !ok {
			continue
		}
		for _, key := range []string{"filecode", "file_code"} {
			if value, ok := row[key].(string); ok && value != "" {
				code = value
			}
		}
		if value, ok := row["embed"].(string); ok && embed == "" {
			embed = value
		}
	}
	if code == "" {
		if value, ok := result.(string); ok {
			code = value
		}
	}
	return code, embed
}

func asList(value any) []any {
	switch typed := value.(type) {
	case []any:
		return typed
	case nil:
		return nil
	default:
		return []any{typed}
	}
}

func uploadDood(ctx context.Context, cfg HostConfig, path string) (Uploaded, error) {
	api := strings.TrimRight(cfg.API, "/")
	if api == "" || cfg.Key == "" {
		return Uploaded{}, fmt.Errorf("doodstream: missing api or key")
	}
	var server struct {
		Result any `json:"result"`
	}
	if err := getJSON(ctx, api+"/upload/server", url.Values{"key": {cfg.Key}}, &server); err != nil {
		return Uploaded{}, err
	}
	uploadURL, _ := server.Result.(string)
	if !strings.HasPrefix(uploadURL, "http") {
		return Uploaded{}, fmt.Errorf("doodstream: no upload server")
	}
	var answer map[string]any
	if err := postFile(ctx, uploadURL, path, map[string]string{"api_key": cfg.Key}, &answer); err != nil {
		return Uploaded{}, err
	}
	code, embed := doodResult(answer["result"])
	if code == "" {
		return Uploaded{}, fmt.Errorf("doodstream: upload rejected")
	}
	domain := strings.TrimRight(cfg.Domain, "/")
	if embed == "" {
		embed = "https://doodstream.com/e/" + code
	}
	return Uploaded{
		RemoteID: code,
		URL:      embed,
		Embed:    embed,
		Page:     domain + "/d/" + code,
	}, nil
}

func uploadStreamtape(ctx context.Context, cfg HostConfig, path string) (Uploaded, error) {
	api := strings.TrimRight(cfg.API, "/")
	if api == "" || cfg.Key == "" {
		return Uploaded{}, fmt.Errorf("streamtape: missing api or key")
	}
	query := url.Values{"key": {cfg.Key}}
	if cfg.Login != "" {
		query.Set("login", cfg.Login)
	}
	var ticket map[string]any
	if err := getJSON(ctx, api+"/file/ul", query, &ticket); err != nil {
		return Uploaded{}, err
	}
	uploadURL, _ := ticket["result"].(string)
	if uploadURL == "" {
		if row, ok := ticket["result"].(map[string]any); ok {
			uploadURL, _ = row["url"].(string)
		}
	}
	if !strings.HasPrefix(uploadURL, "http") {
		return Uploaded{}, fmt.Errorf("streamtape: no upload url")
	}
	var answer map[string]any
	if err := postFile(ctx, uploadURL, path, nil, &answer); err != nil {
		return Uploaded{}, err
	}
	remoteID := ""
	if row, ok := answer["result"].(map[string]any); ok {
		if value, ok := row["id"].(string); ok {
			remoteID = value
		}
		if remoteID == "" {
			if value, ok := row["linkid"].(string); ok {
				remoteID = value
			}
		}
	} else if value, ok := answer["result"].(string); ok {
		remoteID = value
	}
	if remoteID == "" {
		return Uploaded{}, fmt.Errorf("streamtape: upload rejected")
	}
	domain := strings.TrimRight(cfg.Domain, "/")
	return Uploaded{
		RemoteID: remoteID,
		URL:      domain + "/v/" + remoteID,
		Embed:    domain + "/e/" + remoteID,
		Page:     domain + "/v/" + remoteID,
	}, nil
}

func uploadGofile(ctx context.Context, cfg HostConfig, path string) (Uploaded, error) {
	var servers struct {
		Data struct {
			Servers []struct {
				Name string `json:"name"`
			} `json:"servers"`
		} `json:"data"`
	}
	if err := getJSON(ctx, gofileServersURL, nil, &servers); err != nil {
		return Uploaded{}, err
	}
	if len(servers.Data.Servers) == 0 {
		return Uploaded{}, fmt.Errorf("gofile: no server available")
	}
	values := map[string]string{}
	if cfg.Key != "" {
		values["token"] = cfg.Key
	}
	target := gofileUploadURL(servers.Data.Servers[0].Name)
	var answer struct {
		Data struct {
			ID           string `json:"id"`
			DownloadPage string `json:"downloadPage"`
		} `json:"data"`
	}
	if err := postFile(ctx, target, path, values, &answer); err != nil {
		return Uploaded{}, err
	}
	if answer.Data.ID == "" && answer.Data.DownloadPage == "" {
		return Uploaded{}, fmt.Errorf("gofile: unexpected answer")
	}
	return Uploaded{
		RemoteID: answer.Data.ID,
		URL:      answer.Data.DownloadPage,
		Page:     answer.Data.DownloadPage,
	}, nil
}

// excerpt keeps an error readable: hosters answer a 404 with a whole ad page.
func excerpt(body []byte) string {
	text := strings.Join(strings.Fields(string(body)), " ")
	if len(text) > 160 {
		text = text[:160] + "..."
	}
	return text
}
