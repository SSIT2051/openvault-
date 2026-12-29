package main

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"log"
	"net/http"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"sync/atomic"
	"time"
)

// NodeVersion is sent with every idle report, so the dashboard can tell which
// build a node is running.
const NodeVersion = "onionvault-worker/2"

// VideoExts are the containers a direct link may hand back.
var VideoExts = map[string]bool{
	".mp4": true, ".m4v": true, ".webm": true, ".mkv": true, ".mov": true, ".avi": true, ".flv": true,
}

// directURL decides whether a URL can be fetched as-is or needs yt-dlp.
func directURL(media *Media) bool {
	if strings.TrimSpace(media.URL) == "" {
		return false
	}
	parsed, err := url.Parse(media.URL)
	if err != nil {
		return false
	}
	ext := strings.ToLower(filepath.Ext(parsed.Path))
	if VideoExts[ext] {
		return true
	}
	// Platform pages that only yt-dlp understands.
	for _, host := range []string{"pornhub.com", "xvideos.com", "youporn.com", "redtube.com"} {
		if strings.Contains(parsed.Host, host) && (strings.Contains(parsed.Path, "view_video") || strings.Contains(parsed.Path, "/video")) {
			return false
		}
	}
	return ext == "" && !strings.Contains(parsed.Path, "/")
}

// Download fetches the media to dir and returns the written file.
func Download(ctx context.Context, control *Control, media *Media, dir string, maxBytes int64) (string, error) {
	if err := os.MkdirAll(dir, 0o755); err != nil {
		return "", err
	}
	target := filepath.Join(dir, fmt.Sprintf("%06d__%s.mp4", media.ID, safeName(media.Title)))
	if directURL(media) {
		if err := fetchFile(ctx, media.URL, target, maxBytes); err != nil {
			return "", err
		}
		return target, nil
	}
	if err := ytdlp(ctx, media.PageURL, target, maxBytes, ""); err != nil {
		// yt-dlp has no extractor for this page; the plane does.
		if needsSiteResolver(err) && control != nil {
			resolved, rerr := control.Resolve(ctx, media.ID)
			if rerr == nil && resolved.OK {
				if source := bestCandidate(resolved); source != "" {
					log.Printf("media %d: no yt-dlp extractor, downloading the plane's stream %s", media.ID, shortURL(source))
					if ferr := ytdlp(ctx, source, target, maxBytes, resolved.Referer); ferr == nil {
						return producedFile(target)
					} else {
						err = ferr
					}
				}
			}
		}
		return "", err
	}
	found, err := producedFile(target)
	if err != nil {
		return "", err
	}
	return found, nil
}

var unsafeChars = regexp.MustCompile(`[^\p{L}\p{N} ._-]+`)

func safeName(title string) string {
	cleaned := strings.TrimSpace(unsafeChars.ReplaceAllString(title, " "))
	cleaned = strings.Join(strings.Fields(cleaned), " ")
	if cleaned == "" {
		cleaned = "video"
	}
	if len(cleaned) > 90 {
		cleaned = cleaned[:90]
	}
	return cleaned
}

func fetchFile(ctx context.Context, source, target string, maxBytes int64) error {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, source, nil)
	if err != nil {
		return err
	}
	req.Header.Set("User-Agent", "onionvault-worker/1.0")
	resp, err := (&http.Client{Timeout: 0}).Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if resp.StatusCode >= 400 {
		return fmt.Errorf("download: HTTP %d", resp.StatusCode)
	}
	if maxBytes > 0 && resp.ContentLength > maxBytes {
		return fmt.Errorf("download: %d bytes over the %d limit", resp.ContentLength, maxBytes)
	}
	out, err := os.Create(target)
	if err != nil {
		return err
	}
	defer out.Close()
	written, err := io.Copy(out, resp.Body)
	if err != nil {
		return err
	}
	if written == 0 {
		return fmt.Errorf("download: empty body")
	}
	return nil
}

func ytdlp(ctx context.Context, page, target string, maxBytes int64, referer string) error {
	limit := ""
	if maxBytes > 0 {
		limit = strconv.FormatInt(maxBytes, 10)
	}
	args := []string{
		"--no-playlist", "--no-progress", "--newline",
		"-f", "bv*+ba/b",
		"--format-sort", "res,br",
		"--merge-output-format", "mp4",
		"--retries", "3",
		"-o", target,
	}
	if limit != "" {
		args = append(args, "--max-filesize", limit)
	}
	if referer != "" {
		args = append(args, "--referer", referer)
	}
	args = append(args, page)
	cmd := exec.CommandContext(ctx, "yt-dlp", args...)
	output, err := cmd.CombinedOutput()
	if err != nil {
		tail := string(output)
		if len(tail) > 300 {
			tail = tail[len(tail)-300:]
		}
		return fmt.Errorf("yt-dlp: %w: %s", err, strings.TrimSpace(tail))
	}
	return nil
}

func producedFile(target string) (string, error) {
	if info, err := os.Stat(target); err == nil && info.Size() > 0 {
		return target, nil
	}
	stem := strings.TrimSuffix(target, filepath.Ext(target))
	matches, _ := filepath.Glob(stem + ".*")
	for _, match := range matches {
		if strings.Contains(match, ".part") {
			continue
		}
		if info, err := os.Stat(match); err == nil && info.Size() > 0 {
			return match, nil
		}
	}
	return "", fmt.Errorf("download produced no file")
}

// Probe describes the file: ffprobe must see a video stream with a duration.
type Probe struct {
	Duration float64
	Height   int
	Size     int64
	Format   string
}

func ProbeFile(ctx context.Context, path string) (Probe, error) {
	info, err := os.Stat(path)
	if err != nil {
		return Probe{}, err
	}
	out := Probe{Size: info.Size()}
	cmd := exec.CommandContext(ctx, "ffprobe",
		"-v", "error", "-print_format", "json", "-show_format", "-show_streams", path)
	body, err := cmd.Output()
	if err != nil {
		return out, fmt.Errorf("ffprobe: %w", err)
	}
	var data struct {
		Streams []struct {
			CodecType string `json:"codec_type"`
			Height    int    `json:"height"`
		} `json:"streams"`
		Format struct {
			Duration   string `json:"duration"`
			FormatName string `json:"format_name"`
		} `json:"format"`
	}
	if err := json.Unmarshal(body, &data); err != nil {
		return out, err
	}
	hasVideo := false
	for _, stream := range data.Streams {
		if stream.CodecType == "video" {
			hasVideo = true
			if stream.Height > out.Height {
				out.Height = stream.Height
			}
		}
	}
	if !hasVideo {
		return out, fmt.Errorf("ffprobe: no video stream")
	}
	out.Duration, _ = strconv.ParseFloat(data.Format.Duration, 64)
	out.Format = data.Format.FormatName
	if out.Duration <= 0 {
		return out, fmt.Errorf("ffprobe: no duration")
	}
	return out, nil
}

// masterHints marks a manifest that lists every rendition, which is what a
// viewer's best quality comes from.
var masterHints = regexp.MustCompile(`(?i)(master|_TPL_|index\.m3u8|playlist\.m3u8|manifest)`)

// shortURL keeps a long signed manifest readable in the log.
func shortURL(url string) string {
	if len(url) > 120 {
		return url[:120] + "..."
	}
	return url
}

// bestCandidate picks the manifest first, otherwise the page's own stream.
func bestCandidate(resolved *Resolved) string {
	if resolved == nil {
		return ""
	}
	for _, url := range resolved.Candidates {
		if masterHints.MatchString(url) {
			return url
		}
	}
	if resolved.StreamURL != "" {
		return resolved.StreamURL
	}
	for _, url := range resolved.Candidates {
		if url != "" {
			return url
		}
	}
	return ""
}

// needsSiteResolver tells a site this node cannot read from a transient error.
// yt-dlp has no extractor for the page, so retrying here would only burn the
// job's attempts; the Python control plane has an adapter for it.
func needsSiteResolver(err error) bool {
	if err == nil {
		return false
	}
	message := strings.ToLower(err.Error())
	for _, hint := range []string{"unsupported url", "no video formats found", "is not a valid url"} {
		if strings.Contains(message, hint) {
			return true
		}
	}
	return false
}

// keepAlive reports the job is still running until the returned stop is called.
//
// A heartbeat used to go out only when a job changed phase, so a long download
// left the node silent for as long as the transfer took: the dashboard showed a
// working box as lost, and its lease could expire under it. The ticker sends the
// phase the job is really in, so a slow upload does not read as a download.
func keepAlive(ctx context.Context, control *Control, job *Job, lease string, phase *atomic.Value) context.CancelFunc {
	beat, cancel := context.WithCancel(ctx)
	go func() {
		ticker := time.NewTicker(45 * time.Second)
		defer ticker.Stop()
		for {
			select {
			case <-beat.Done():
				return
			case <-ticker.C:
				current, _ := phase.Load().(string)
				beatCtx, done := context.WithTimeout(beat, 20*time.Second)
				if err := control.Heartbeat(beatCtx, job.ID, lease, current); err != nil {
					log.Printf("job %d: heartbeat: %v", job.ID, err)
				}
				done()
			}
		}
	}()
	return cancel
}

// RunJob handles one claimed download job from end to end.
func RunJob(ctx context.Context, control *Control, claim *Claim, dir string) error {
	media, job := claim.Media, claim.Job
	if media == nil || job == nil {
		return fmt.Errorf("claim without media")
	}
	if err := control.Heartbeat(ctx, job.ID, job.LeaseID, "download"); err != nil {
		return err
	}
	phase := &atomic.Value{}
	phase.Store("download")
	stop := keepAlive(ctx, control, job, job.LeaseID, phase)
	defer stop()
	log.Printf("job %d: fetching %s", job.ID, media.PageURL)
	path, err := Download(ctx, control, media, dir, claim.Limits.MaxFileBytes)
	if err != nil {
		log.Printf("job %d: download failed: %v", job.ID, err)
		if needsSiteResolver(err) {
			// This node only speaks yt-dlp and plain links. A site the control
			// plane resolves itself has to go back to the queue for a node
			// that runs the resolvers, and deferring leaves its attempts alone.
			_ = control.Defer(ctx, job.ID, "needs the site resolver: "+err.Error())
			return nil
		}
		_ = control.Fail(ctx, job.ID, media.ID, err.Error(), true)
		return err
	}
	defer os.Remove(path)

	probe, err := ProbeFile(ctx, path)
	if err != nil {
		log.Printf("job %d: probe failed: %v", job.ID, err)
		_ = control.Fail(ctx, job.ID, media.ID, err.Error(), false)
		return err
	}
	log.Printf("job %d: %d bytes, %.1fs, %dp", job.ID, probe.Size, probe.Duration, probe.Height)
	if err := control.Heartbeat(ctx, job.ID, job.LeaseID, "upload"); err != nil {
		return err
	}
	phase.Store("upload")

	hosts := map[string]Uploaded{}
	for host, cfg := range claim.Upload {
		if claim.Limits.MaxFileBytes > 0 && probe.Size > claim.Limits.MaxFileBytes {
			hosts[host] = Uploaded{Error: "file is larger than the worker limit"}
			continue
		}
		mirror, err := UploadTo(ctx, host, cfg, path, media.Title)
		if err != nil {
			log.Printf("job %d: %s rejected the file: %v", job.ID, host, err)
			mirror = Uploaded{Error: err.Error()}
		} else {
			log.Printf("job %d: %s accepted it as %s", job.ID, host, mirror.RemoteID)
		}
		hosts[host] = mirror
	}
	// The uploads are finished at this point. Losing the result to one slow
	// answer means the same file is fetched and uploaded all over again, which
	// is how duplicates get made, so the report is retried before giving up.
	result := RemoteResult{
		JobID:    job.ID,
		Size:     probe.Size,
		Duration: probe.Duration,
		Hosts:    hosts,
	}
	for attempt := 1; attempt <= 3; attempt++ {
		if err = control.RemoteComplete(ctx, result); err == nil {
			break
		}
		log.Printf("job %d: complete failed (attempt %d of 3): %v", job.ID, attempt, err)
		select {
		case <-ctx.Done():
			return err
		case <-time.After(5 * time.Second):
		}
	}
	return err
}

// RunLoop keeps claiming jobs until ctx is cancelled.
func RunLoop(ctx context.Context, control *Control, dir, kind string, idle time.Duration, once bool) error {
	for {
		if err := ctx.Err(); err != nil {
			return nil
		}
		claim, err := control.Claim(ctx, kind)
		if err != nil {
			// The control plane restarts on every deploy; a node that exited on
			// the first refused connection would stay missing from the dashboard
			// until somebody noticed.
			if once {
				return err
			}
			fmt.Fprintf(os.Stderr, "ovworker: claim: %v (retrying)\n", err)
			select {
			case <-ctx.Done():
				return nil
			case <-time.After(idle):
				continue
			}
		}
		if claim.Job == nil {
			if once {
				return nil
			}
			// A node used to become visible only by claiming work, so an
			// empty queue hid a healthy box from the dashboard.
			if err := control.Alive(ctx, NodeVersion); err != nil {
				fmt.Fprintf(os.Stderr, "ovworker: alive: %v\n", err)
			}
			select {
			case <-ctx.Done():
				return nil
			case <-time.After(idle):
				continue
			}
		}
		_ = RunJob(ctx, control, claim, dir)
		if once {
			return nil
		}
	}
}
