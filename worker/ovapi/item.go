package ovapi

import (
	"fmt"
	"net/url"
	"strings"
)

// Item is the catalogue shape the website reads. It mirrors the key contract
// of the Python control plane (hd1..hd5 plus the backup alias), so a client
// cannot tell which process answered.
type Item struct {
	ID          int64    `json:"id"`
	Title       string   `json:"title"`
	Tags        []string `json:"tags"`
	Filename    string   `json:"filename"`
	Source      string   `json:"source"`
	Site        string   `json:"site"`
	PageURL     string   `json:"page_url"`
	Size        int64    `json:"size"`
	Duration    int64    `json:"duration"`
	Views       int64    `json:"views"`
	CreatedAt   string   `json:"created_at"`
	Thumb       string   `json:"thumb"`
	ThumbSplash bool     `json:"thumb_splash"`

	HD1Embed string `json:"hd1_embed"`
	HD1Open  string `json:"hd1_open"`

	HD2Embed  string `json:"hd2_embed"`
	HD2Open   string `json:"hd2_open"`
	HD2Stream string `json:"hd2_stream"`
	HD2Type   string `json:"hd2_type"`

	HD3Embed  string `json:"hd3_embed"`
	HD3Open   string `json:"hd3_open"`
	HD3Stream string `json:"hd3_stream"`
	HD3Type   string `json:"hd3_type"`

	HD4Embed string `json:"hd4_embed"`
	HD4Open  string `json:"hd4_open"`
	HD4Type  string `json:"hd4_type,omitempty"`

	HD5Embed string `json:"hd5_embed"`
	HD5Open  string `json:"hd5_open"`

	BackupEmbed  string `json:"backup_embed"`
	BackupOpen   string `json:"backup_open"`
	BackupStream string `json:"backup_stream"`
	BackupType   string `json:"backup_type"`
}

// PageHost is the site name the catalogue shows for a row.
func PageHost(m Media) string {
	if u, err := url.Parse(m.PageURL); err == nil && u.Hostname() != "" {
		return u.Hostname()
	}
	return m.Source
}

// PublicItem builds the website item from a media row and its ledger. Hosts in
// `live` are the only ones advertised; a hoster whose playback domain no longer
// answers is dropped so the player never points at a dead mirror.
func PublicItem(m Media, rows map[string]HostRow, live map[string]bool) Item {
	if live != nil {
		filtered := make(map[string]HostRow, len(rows))
		for host, row := range rows {
			if live[host] {
				filtered[host] = row
			}
		}
		rows = filtered
	}
	host := PageHost(m)
	item := Item{
		ID:          m.ID,
		Title:       m.Title,
		Tags:        splitTags(m.Tags),
		Filename:    m.Filename,
		Source:      host,
		Site:        host,
		PageURL:     m.PageURL,
		Size:        m.Size,
		Duration:    int64(m.Duration),
		Views:       m.Views,
		CreatedAt:   m.CreatedAt,
		ThumbSplash: m.ThumbSplash,
	}
	if m.ThumbURL != "" {
		item.Thumb = fmt.Sprintf("/api/public/thumb/%d", m.ID)
	}
	if rows["doodstream"].URL != "" {
		item.HD1Embed = fmt.Sprintf("/api/public/embed/%d/1", m.ID)
		item.HD1Open = item.HD1Embed
	}
	if rows["streamtape"].URL != "" {
		item.HD2Embed = fmt.Sprintf("/api/public/embed/%d/2", m.ID)
		item.HD2Open = item.HD2Embed
		if m.URL != "" {
			item.HD2Stream = fmt.Sprintf("/api/public/stream/%d", m.ID)
			item.HD2Type = "hls"
		}
	}
	if rows["upvid"].URL != "" {
		item.HD3Embed = fmt.Sprintf("/api/public/embed/%d/4", m.ID)
		item.HD3Open = item.HD3Embed
		item.BackupEmbed = item.HD3Embed
		item.BackupOpen = item.HD3Open
		item.HD3Stream = fmt.Sprintf("/api/public/upvid/%d", m.ID)
		item.HD3Type = "video"
		item.BackupStream = item.HD3Stream
		item.BackupType = "video"
	}
	if byse := rows["byse"]; byse.Embed != "" || byse.URL != "" {
		// Byse owns a player, so the copy is frameable instead of a download page.
		item.HD4Open = firstNonEmpty(byse.Embed, byse.URL)
		item.HD4Embed = fmt.Sprintf("/api/public/embed/%d/6", m.ID)
		item.HD4Type = "iframe"
	}
	if spare := rows["byse_backup"]; spare.Embed != "" || spare.URL != "" {
		item.HD5Open = firstNonEmpty(spare.Embed, spare.URL)
		item.HD5Embed = fmt.Sprintf("/api/public/embed/%d/7", m.ID)
		item.BackupEmbed = item.HD5Embed
		item.BackupOpen = item.HD5Open
		item.BackupType = "iframe"
		item.BackupStream = ""
	}
	third := HostRow{}
	if rows["byse"].URL == "" {
		third = rows["hoster3"]
	}
	if third.URL != "" {
		// A keyless mirror answers with a download page, not a player, so it is
		// only exposed as an open-in-a-tab source.
		item.HD4Open = firstNonEmpty(third.Embed, third.URL)
		if third.Embed != "" {
			item.HD4Type = "iframe"
			item.HD4Embed = fmt.Sprintf("/api/public/embed/%d/5", m.ID)
		} else {
			item.HD4Type = "page"
		}
	}
	return item
}

func splitTags(tags string) []string {
	out := []string{}
	for _, tag := range strings.Split(tags, ",") {
		if trimmed := strings.TrimSpace(tag); trimmed != "" {
			out = append(out, trimmed)
		}
	}
	return out
}

func firstNonEmpty(values ...string) string {
	for _, value := range values {
		if value != "" {
			return value
		}
	}
	return ""
}
