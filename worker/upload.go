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
	case "byse", "byse_backup":
		return uploadByse(ctx, cfg, path, title)
	case "upvid":
		return uploadUpvid(ctx, cfg, path)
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

// multipartBody streams the body while it uploads instead of building it first.
//
// A 2.7 GB file used to be copied into a bytes.Buffer before the request went
// out, so the node held the whole thing in memory and the kernel killed it at
// the 4 GiB cgroup ceiling. Piping the parts keeps memory flat at any size, and
// the length is measured from the same envelope so the request can still say
// how big it is: a bare pipe sends a chunked body, which Streamtape answers
// with 500 and Dood's nginx with 400.
func multipartBody(path string, field string, values map[string]string) (io.ReadCloser, string, int64, error) {
	info, err := os.Stat(path)
	if err != nil {
		return nil, "", 0, err
	}
	probe := multipart.NewWriter(io.Discard)
	boundary := probe.Boundary()

	counting := &countingWriter{}
	measure := multipart.NewWriter(counting)
	if err := measure.SetBoundary(boundary); err != nil {
		return nil, "", 0, err
	}
	for key, value := range values {
		if err := measure.WriteField(key, value); err != nil {
			return nil, "", 0, err
		}
	}
	if _, err := measure.CreateFormFile(field, filepath.Base(path)); err != nil {
		return nil, "", 0, err
	}
	size := counting.n + info.Size() + int64(len("\r\n--"+boundary+"--\r\n"))

	reader, pipe := io.Pipe()
	writer := multipart.NewWriter(pipe)
	if err := writer.SetBoundary(boundary); err != nil {
		return nil, "", 0, err
	}
	contentType := writer.FormDataContentType()
	go func() {
		for key, value := range values {
			if err := writer.WriteField(key, value); err != nil {
				pipe.CloseWithError(err)
				return
			}
		}
		file, err := os.Open(path)
		if err != nil {
			pipe.CloseWithError(err)
			return
		}
		defer file.Close()
		part, err := writer.CreateFormFile(field, filepath.Base(path))
		if err != nil {
			pipe.CloseWithError(err)
			return
		}
		if _, err := io.Copy(part, file); err != nil {
			pipe.CloseWithError(err)
			return
		}
		pipe.CloseWithError(writer.Close())
	}()
	return reader, contentType, size, nil
}

type countingWriter struct{ n int64 }

func (c *countingWriter) Write(p []byte) (int, error) {
	c.n += int64(len(p))
	return len(p), nil
}

func postFile(ctx context.Context, target string, path string, values map[string]string, out any) error {
	body, contentType, size, err := multipartBody(path, "file", values)
	if err != nil {
		return err
	}
	defer body.Close()
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, target, body)
	if err != nil {
		return err
	}
	req.Header.Set("Content-Type", contentType)
	req.ContentLength = size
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

// upvidCall sends one JSON request to the UpVid API the site documents at
// /developers: a Bearer key, a JSON body, and a JSON answer.
func upvidCall(ctx context.Context, cfg HostConfig, method, target string, body any) (map[string]any, error) {
	var reader io.Reader
	if body != nil {
		blob, err := json.Marshal(body)
		if err != nil {
			return nil, err
		}
		reader = bytes.NewReader(blob)
	}
	req, err := http.NewRequestWithContext(ctx, method, target, reader)
	if err != nil {
		return nil, err
	}
	req.Header.Set("Authorization", "Bearer "+cfg.Key)
	req.Header.Set("Accept", "application/json")
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	resp, err := uploadHTTP().Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	payload, err := io.ReadAll(io.LimitReader(resp.Body, 1<<20))
	if err != nil {
		return nil, err
	}
	if resp.StatusCode == http.StatusTooManyRequests {
		return nil, fmt.Errorf("upvid: rate limited")
	}
	if resp.StatusCode >= 400 {
		return nil, fmt.Errorf("upvid %s %s: HTTP %d: %s", method, target, resp.StatusCode, excerpt(payload))
	}
	out := map[string]any{}
	if len(bytes.TrimSpace(payload)) == 0 {
		return out, nil
	}
	if err := json.Unmarshal(payload, &out); err != nil {
		return nil, fmt.Errorf("upvid %s: non-JSON answer: %s", target, excerpt(payload))
	}
	return out, nil
}

// uploadUpvid starts a multipart upload, PUTs the parts UpVid presigned (keeping
// every ETag), completes it, and waits for the file to go live.
//
// Until this existed every remote job sent UpVid a Dood-style
// /upload/server?key= call, which UpVid answers with its 404 page, so HD3 never
// filled from a node.
func uploadUpvid(ctx context.Context, cfg HostConfig, path string) (Uploaded, error) {
	if cfg.Key == "" {
		return Uploaded{}, fmt.Errorf("upvid: missing api key")
	}
	info, err := os.Stat(path)
	if err != nil {
		return Uploaded{}, err
	}
	api := strings.TrimRight(orString(cfg.API, "https://upvid.io/api"), "/")
	started, err := upvidCall(ctx, cfg, http.MethodPost, api+"/uploads", map[string]any{
		"name": filepath.Base(path),
		"size": info.Size(),
		"mime": orString(mimeOf(path), "video/mp4"),
	})
	if err != nil {
		return Uploaded{}, err
	}
	uploadID := fmt.Sprint(started["uploadId"])
	publicID := fmt.Sprint(started["publicId"])
	partSize := int64(asFloat(started["partSize"]))
	parts := asList(started["parts"])
	if uploadID == "" || uploadID == "<nil>" || publicID == "" || publicID == "<nil>" || partSize <= 0 || len(parts) == 0 {
		return Uploaded{}, fmt.Errorf("upvid: bad upload ticket: %s", excerpt([]byte(fmt.Sprint(started))))
	}

	file, err := os.Open(path)
	if err != nil {
		return Uploaded{}, err
	}
	defer file.Close()
	etags := make([]map[string]any, 0, len(parts))
	for _, raw := range parts {
		part, ok := raw.(map[string]any)
		if !ok {
			continue
		}
		number := int(asFloat(part["partNumber"]))
		target := fmt.Sprint(part["url"])
		if number < 1 || !strings.HasPrefix(target, "http") {
			return Uploaded{}, fmt.Errorf("upvid: bad part %v", part)
		}
		if _, err := file.Seek(int64(number-1)*partSize, io.SeekStart); err != nil {
			return Uploaded{}, err
		}
		chunk := make([]byte, partSize)
		read, err := io.ReadFull(file, chunk)
		if err != nil && err != io.ErrUnexpectedEOF && err != io.EOF {
			return Uploaded{}, err
		}
		if read == 0 {
			break
		}
		req, err := http.NewRequestWithContext(ctx, http.MethodPut, target, bytes.NewReader(chunk[:read]))
		if err != nil {
			return Uploaded{}, err
		}
		req.Header.Set("Content-Type", "application/octet-stream")
		resp, err := uploadHTTP().Do(req)
		if err != nil {
			return Uploaded{}, fmt.Errorf("upvid part %d: %w", number, err)
		}
		payload, _ := io.ReadAll(io.LimitReader(resp.Body, 1<<16))
		resp.Body.Close()
		if resp.StatusCode >= 400 {
			return Uploaded{}, fmt.Errorf("upvid part %d: HTTP %d: %s", number, resp.StatusCode, excerpt(payload))
		}
		etag := resp.Header.Get("ETag")
		if etag == "" {
			return Uploaded{}, fmt.Errorf("upvid part %d: no ETag", number)
		}
		etags = append(etags, map[string]any{"partNumber": number, "etag": etag})
	}
	if _, err := upvidCall(ctx, cfg, http.MethodPost, api+"/uploads/"+uploadID+"/complete",
		map[string]any{"parts": etags}); err != nil {
		return Uploaded{}, err
	}

	// UpVid processes the file after the last part and only a live file plays.
	deadline := time.Now().Add(20 * time.Minute)
	for {
		state, err := upvidCall(ctx, cfg, http.MethodGet, api+"/files/"+publicID+"/status", nil)
		if err != nil {
			return Uploaded{}, err
		}
		switch fmt.Sprint(state["status"]) {
		case "live":
			goto ready
		case "rejected":
			return Uploaded{}, fmt.Errorf("upvid rejected the file: %v", orString(fmt.Sprint(state["reason"]), "no reason given"))
		}
		if time.Now().After(deadline) {
			return Uploaded{}, fmt.Errorf("upvid: still processing after 20 minutes")
		}
		select {
		case <-ctx.Done():
			return Uploaded{}, ctx.Err()
		case <-time.After(5 * time.Second):
		}
	}
ready:
	meta, err := upvidCall(ctx, cfg, http.MethodGet, api+"/files/"+publicID, nil)
	if err != nil {
		return Uploaded{}, err
	}
	media := fmt.Sprint(meta["url"])
	if media == "<nil>" {
		media = ""
	}
	page := fmt.Sprint(meta["pageUrl"])
	if page == "<nil>" || page == "" {
		page = strings.TrimRight(orString(cfg.Domain, "https://upvid.io"), "/") + "/f/" + publicID
	}
	embed := fmt.Sprint(meta["embedUrl"])
	if embed == "<nil>" || embed == "" {
		embed = orString(media, page)
	}
	thumb := fmt.Sprint(meta["thumbnailUrl"])
	if thumb == "<nil>" {
		thumb = ""
	}
	return Uploaded{RemoteID: publicID, URL: orString(media, page), Embed: embed, Page: page, Thumb: thumb}, nil
}

// mimeOf names the file's type for the upload ticket.
func mimeOf(path string) string {
	switch strings.ToLower(filepath.Ext(path)) {
	case ".mp4", ".m4v":
		return "video/mp4"
	case ".webm":
		return "video/webm"
	case ".mkv":
		return "video/x-matroska"
	case ".mov":
		return "video/quicktime"
	}
	return ""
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

// byseAPI is the hoster's REST base; the account key travels as a bearer.
const byseAPI = "https://api.byse.sx/v2"

type byseAnswer struct {
	Data   map[string]any `json:"data"`
	State  string         `json:"state"`
	Code   string         `json:"code"`
	Error  string         `json:"error"`
	Detail map[string]any `json:"detail"`
}

// callByse sends one JSON request and unwraps the {"data": ...} envelope.
func callByse(ctx context.Context, cfg HostConfig, method, target string, body any) (map[string]any, error) {
	api := strings.TrimRight(orString(cfg.API, byseAPI), "/")
	if !strings.HasPrefix(target, "http") {
		target = api + target
	}
	var reader io.Reader
	if body != nil {
		blob, err := json.Marshal(body)
		if err != nil {
			return nil, err
		}
		reader = bytes.NewReader(blob)
	}
	req, err := http.NewRequestWithContext(ctx, method, target, reader)
	if err != nil {
		return nil, err
	}
	req.Header.Set("Authorization", "Bearer "+cfg.Key)
	req.Header.Set("Accept", "application/json")
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	resp, err := uploadHTTP().Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	payload, err := io.ReadAll(io.LimitReader(resp.Body, 1<<20))
	if err != nil {
		return nil, err
	}
	if resp.StatusCode >= 400 {
		return nil, fmt.Errorf("byse %s %s: HTTP %d: %s", method, target, resp.StatusCode, excerpt(payload))
	}
	if len(bytes.TrimSpace(payload)) == 0 {
		return map[string]any{}, nil
	}
	var answer byseAnswer
	if err := json.Unmarshal(payload, &answer); err != nil {
		return nil, err
	}
	if answer.Data != nil {
		return answer.Data, nil
	}
	return map[string]any{"state": answer.State, "code": answer.Code, "error": answer.Error}, nil
}

// uploadByse sends the file in the parts Byse sizes itself, then waits for the
// code its state endpoint reports.
func uploadByse(ctx context.Context, cfg HostConfig, path, title string) (Uploaded, error) {
	if cfg.Key == "" {
		return Uploaded{}, fmt.Errorf("byse: missing api key")
	}
	info, err := os.Stat(path)
	if err != nil {
		return Uploaded{}, err
	}
	started, err := callByse(ctx, cfg, http.MethodPost, "/uploads", map[string]any{
		"file_name":  filepath.Base(path),
		"size_bytes": info.Size(),
		"title":      orString(strings.TrimSpace(title), filepath.Base(path)),
		"folder_id":  0,
	})
	if err != nil {
		return Uploaded{}, err
	}
	partURL := fmt.Sprint(started["part_url"])
	partSize := int64(asFloat(started["part_size"]))
	parts := int(asFloat(started["parts"]))
	stateURL := fmt.Sprint(started["state_url"])
	if partURL == "" || partSize <= 0 || parts <= 0 {
		return Uploaded{}, fmt.Errorf("byse: upload start answered without part details")
	}

	file, err := os.Open(path)
	if err != nil {
		return Uploaded{}, err
	}
	defer file.Close()
	chunk := make([]byte, partSize)
	for number := 0; number < parts; number++ {
		read, err := io.ReadFull(file, chunk)
		if err != nil && err != io.ErrUnexpectedEOF && err != io.EOF {
			return Uploaded{}, err
		}
		if read == 0 {
			break
		}
		target := strings.ReplaceAll(partURL, "{n}", fmt.Sprint(number))
		req, err := http.NewRequestWithContext(ctx, http.MethodPut, target, bytes.NewReader(chunk[:read]))
		if err != nil {
			return Uploaded{}, err
		}
		req.Header.Set("Content-Type", "application/octet-stream")
		resp, err := uploadHTTP().Do(req)
		if err != nil {
			return Uploaded{}, fmt.Errorf("byse part %d: %w", number, err)
		}
		payload, _ := io.ReadAll(io.LimitReader(resp.Body, 1<<16))
		resp.Body.Close()
		if resp.StatusCode >= 400 {
			return Uploaded{}, fmt.Errorf("byse part %d: HTTP %d: %s", number, resp.StatusCode, excerpt(payload))
		}
		if err == io.EOF {
			break
		}
	}

	code := ""
	for attempt := 0; stateURL != "" && stateURL != "<nil>" && attempt < 100; attempt++ {
		state, err := callByse(ctx, cfg, http.MethodGet, stateURL, nil)
		if err != nil {
			break
		}
		if fmt.Sprint(state["state"]) == "failed" {
			return Uploaded{}, fmt.Errorf("byse: upload state failed: %v", state["error"])
		}
		if value := orString(fmt.Sprint(state["code"]), fmt.Sprint(state["file_code"])); value != "" && value != "<nil>" {
			code = value
			break
		}
		select {
		case <-ctx.Done():
			return Uploaded{}, ctx.Err()
		case <-time.After(3 * time.Second):
		}
	}
	if code == "" {
		return Uploaded{}, fmt.Errorf("byse: upload finished without a file code")
	}
	data, err := callByse(ctx, cfg, http.MethodGet, "/files/"+code, nil)
	if err != nil {
		data = map[string]any{}
	}
	watch, embed := fmt.Sprint(data["watch_url"]), fmt.Sprint(data["embed_url"])
	thumb := ""
	if images, ok := data["images"].(map[string]any); ok {
		thumb = fmt.Sprint(images["thumb"])
	}
	if watch == "<nil>" {
		watch = ""
	}
	if embed == "<nil>" {
		embed = ""
	}
	if thumb == "<nil>" {
		thumb = ""
	}
	domain := strings.TrimRight(orString(cfg.Domain, "https://byse.sx"), "/")
	if !strings.HasPrefix(watch, "http") {
		watch = domain + "/watch/" + code
	}
	if !strings.HasPrefix(embed, "http") {
		embed = domain + "/embed/" + code
	}
	return Uploaded{RemoteID: code, URL: watch, Embed: embed, Page: watch, Thumb: thumb}, nil
}

// asFloat reads a JSON number that arrived as any of the numeric shapes.
func asFloat(value any) float64 {
	switch typed := value.(type) {
	case float64:
		return typed
	case int64:
		return float64(typed)
	case string:
		var out float64
		_, _ = fmt.Sscan(typed, &out)
		return out
	}
	return 0
}

// excerpt keeps an error readable: hosters answer a 404 with a whole ad page.
func excerpt(body []byte) string {
	text := strings.Join(strings.Fields(string(body)), " ")
	if len(text) > 160 {
		text = text[:160] + "..."
	}
	return text
}

// orString returns the first value that is not blank.
func orString(values ...string) string {
	for _, value := range values {
		if strings.TrimSpace(value) != "" {
			return value
		}
	}
	return ""
}
