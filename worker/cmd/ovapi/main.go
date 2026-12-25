// Command ovapi is the compiled read path for the OnionVault catalogue: it
// serves the public API straight from the control plane's SQLite file.
package main

import (
	"flag"
	"fmt"
	"log"
	"net/http"
	"os"
	"strings"
	"time"

	"onionvault/worker/ovapi"
)

func main() {
	home := flag.String("home", env("OV_HOME", ".runtime/ov"), "control plane home (holds ov.db)")
	dbPath := flag.String("db", env("OV_DB", ""), "database path (default <home>/ov.db)")
	addr := flag.String("addr", env("OV_API_ADDR", "127.0.0.1:12001"), "listen address")
	version := flag.String("version", "2.0.0", "version reported by /api/health")
	secret := flag.String("secret", env("OV_PULL_SECRET", ""), "pull-link secret (default read from settings)")
	domainsFlag := flag.String("domains", env("OV_PLAYBACK_DOMAINS", ""),
		"host=domain pairs, comma separated (default read from settings)")
	flag.Parse()

	if *dbPath == "" {
		*dbPath = *home + "/ov.db"
	}
	db, err := ovapi.Open(*dbPath)
	if err != nil {
		log.Fatalf("ovapi: open %s: %v", *dbPath, err)
	}
	defer db.Close()

	if *secret == "" {
		*secret = firstNonEmpty(db.Setting("auth_secret"), db.Setting("backup_passphrase"), "onionvault")
	}
	domains := parseDomains(*domainsFlag)
	if len(domains) == 0 {
		domains = map[string]string{
			"doodstream":  db.Setting("doodstream_domain"),
			"streamtape":  db.Setting("streamtape_domain"),
			"upvid":       db.Setting("upvid_domain"),
			"byse":        db.Setting("byse_playback_domain"),
			"byse_backup": db.Setting("byse_playback_domain"),
			"hoster3":     db.Setting("hoster3_domain"),
		}
	}

	server := ovapi.NewServer(ovapi.Options{
		DB:          db,
		Version:     *version,
		MediaDir:    *home + "/media",
		Secret:      *secret,
		Domains:     domains,
		BudgetBytes: budgetBytes(db.Setting("storage_budget_gb")),
	})

	httpServer := &http.Server{
		Addr:              *addr,
		Handler:           server,
		ReadHeaderTimeout: 10 * time.Second,
	}
	log.Printf("ovapi: listening on %s (db %s)", *addr, *dbPath)
	if err := httpServer.ListenAndServe(); err != nil && err != http.ErrServerClosed {
		fmt.Fprintf(os.Stderr, "ovapi: %v\n", err)
		os.Exit(1)
	}
}

func parseDomains(value string) map[string]string {
	out := map[string]string{}
	for _, pair := range strings.Split(value, ",") {
		host, domain, ok := strings.Cut(strings.TrimSpace(pair), "=")
		if !ok || host == "" {
			continue
		}
		out[strings.TrimSpace(host)] = strings.TrimSpace(domain)
	}
	return out
}

func budgetBytes(gigabytes string) int64 {
	var gb float64
	if _, err := fmt.Sscanf(strings.TrimSpace(gigabytes), "%g", &gb); err != nil || gb <= 0 {
		return 0
	}
	return int64(gb * 1024 * 1024 * 1024)
}

func env(key, fallback string) string {
	if value := os.Getenv(key); value != "" {
		return value
	}
	return fallback
}

func firstNonEmpty(values ...string) string {
	for _, value := range values {
		if value != "" {
			return value
		}
	}
	return ""
}
