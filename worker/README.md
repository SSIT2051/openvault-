# ovworker — the Go data plane

`worker/` is the OnionVault media worker written in Go: it leases a job from the
control plane, downloads the video, checks it with `ffprobe`, mirrors it to every
upload host the control plane offers, and reports the mirrors back. The Python
control plane keeps the database, crawler and dashboard; the heavy per-file work
(download, verify, upload) also runs in this single static binary.

```
go build -o /tmp/ovworker ./worker

OV_WORKER_TOKEN=$(cat .runtime/ov/worker_token) /tmp/ovworker \
  -control http://127.0.0.1:12000 -node go-worker -dir /tmp/ov-worker
```

Flags: `-once` claims at most one job (useful for a smoke test), `-idle` sets the
pause when the queue is dry, `-kind` picks the queue.

## Job lifecycle

1. `POST /api/worker/claim` with `X-Worker-Token` — the answer carries the job,
   the media row, the per-hoster upload credentials and the size limit.
2. Heartbeat `download`, then fetch:
   * a direct media URL is fetched as-is, unless it names a rendition below 720p,
   * everything else goes through `yt-dlp` with `bv*+ba/b` and `--format-sort res,br`,
     so the site's best ladder is downloaded rather than whatever the markup held.
3. `ffprobe` must report a video stream with a duration, otherwise the job fails
   instead of shipping an error page to the hosters.
4. Heartbeat `upload`, then upload to Doodstream, Streamtape and the third slot
   (GoFile/XFileSharing clone) — files over the worker limit are skipped, not failed.
5. `POST /api/worker/remote-complete` with size, duration and each mirror, then the
   local file is deleted.

## Tests

```
cd worker && go test ./...
```

The suite covers the control protocol (auth header, empty queue, mirrors, failure
reasons), the three upload protocols against stand-in servers, and the whole
download → probe → mirror → report loop with a real one-second clip rendered by
`ffmpeg` (skipped when ffmpeg is missing).
