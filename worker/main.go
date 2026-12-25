// Command ovworker is the Go data plane for OnionVault: it leases a download
// job, fetches the video, verifies it with ffprobe, mirrors it to the upload
// hosts the control plane hands out, and reports the mirrors back.
package main

import (
	"context"
	"flag"
	"fmt"
	"os"
	"os/signal"
	"syscall"
	"time"
)

func main() {
	control := flag.String("control", env("OV_CONTROL", "http://127.0.0.1:12000"), "control plane base URL")
	token := flag.String("token", env("OV_WORKER_TOKEN", ""), "worker bearer token")
	node := flag.String("node", env("OV_NODE", "go-worker"), "node id shown in the dashboard")
	dir := flag.String("dir", env("OV_WORKER_DIR", "/tmp/ov-worker"), "scratch dir for downloads")
	kind := flag.String("kind", "download", "job kind to claim")
	idle := flag.Duration("idle", 15*time.Second, "pause when the queue is dry")
	once := flag.Bool("once", false, "claim at most one job and exit")
	flag.Parse()

	if *token == "" {
		fmt.Fprintln(os.Stderr, "ovworker: worker token is required (flag or OV_WORKER_TOKEN)")
		os.Exit(2)
	}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	if err := RunLoop(ctx, NewControl(*control, *token, *node), *dir, *kind, *idle, *once); err != nil {
		fmt.Fprintf(os.Stderr, "ovworker: %v\n", err)
		os.Exit(1)
	}
}

func env(key, fallback string) string {
	if value := os.Getenv(key); value != "" {
		return value
	}
	return fallback
}
