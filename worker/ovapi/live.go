package ovapi

import (
	"net"
	"strings"
	"sync"
	"time"
)

// DNS answers are cached because the catalogue asks for liveness on every
// request and a lookup burst would be the slowest part of an otherwise local
// query.
type DNS struct {
	mu    sync.Mutex
	ttl   time.Duration
	seen  map[string]entry
	nowFn func() time.Time
}

type entry struct {
	live bool
	at   time.Time
}

// NewDNS builds a cache with the given lifetime.
func NewDNS(ttl time.Duration) *DNS {
	return &DNS{ttl: ttl, seen: map[string]entry{}, nowFn: time.Now}
}

// Live reports whether a playback domain resolves. An empty host is "unknown"
// (nil), because an unset domain is not evidence that its links are broken.
func (d *DNS) Live(host string) *bool {
	host = strings.TrimSpace(strings.ToLower(host))
	if host == "" {
		return nil
	}
	if i := strings.Index(host, "://"); i >= 0 {
		host = host[i+3:]
	}
	if i := strings.IndexAny(host, "/:"); i >= 0 {
		host = host[:i]
	}
	now := d.nowFn()
	d.mu.Lock()
	if hit, ok := d.seen[host]; ok && now.Sub(hit.at) < d.ttl {
		d.mu.Unlock()
		live := hit.live
		return &live
	}
	d.mu.Unlock()
	_, err := net.LookupHost(host)
	live := err == nil
	d.mu.Lock()
	d.seen[host] = entry{live: live, at: now}
	d.mu.Unlock()
	return &live
}

// PlaybackHosts turns per-host domains into the set the catalogue may advertise.
func (d *DNS) PlaybackHosts(domains map[string]string) map[string]bool {
	out := make(map[string]bool, len(domains))
	for host, domain := range domains {
		if live := d.Live(domain); live == nil || *live {
			out[host] = true
		}
	}
	return out
}
