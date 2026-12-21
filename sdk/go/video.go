package hub

import (
	"context"
	"encoding/json"
	"net"
	"net/url"
	"regexp"
	"slices"
	"strings"
	"time"
)

// VideoPlayer describes one host-owned surface. Change Scope.Revision if the
// user switches players or tabs. ID is an opaque handle, never a window handle.
type VideoPlayer struct {
	ID        string   `json:"id"`
	Visible   bool     `json:"visible"`
	Providers []string `json:"providers"`
}

type VideoLink struct {
	Title string `json:"title"`
	URL   string `json:"url"`
}

type VideoUpload struct {
	Name          string `json:"name"`
	UID           int64  `json:"uid"`
	BVID          string `json:"bvid"`
	Title         string `json:"title"`
	PublishedUnix int64  `json:"published_unix"`
	Verified      bool   `json:"verified"`
	Latest        bool   `json:"latest"`
}

type VideoPlayback struct {
	BrowserPlayback
	PlayerID    string `json:"player_id"`
	Advertising bool   `json:"advertising"`
}

type VideoFinder func(context.Context, Scope, string) ([]VideoLink, error)

// VideoActions registers only callbacks implemented and granted by the host.
// Resolve without playing. Check the current player ID immediately before any
// UI action. Return an error on lost scope or uncertain completion.
type VideoActions struct {
	Player         VideoPlayer
	Search, Series VideoFinder
	Latest         func(context.Context, Scope, string) (VideoUpload, error)
	Play           func(context.Context, Scope, string, string) (VideoPlayback, error)
	Status         func(context.Context, Scope, string) (VideoPlayback, error)
	Control        func(context.Context, Scope, string, string) (VideoPlayback, error)
	Fullscreen     func(context.Context, Scope, string, bool) (VideoPlayback, error)
}

var playerID = regexp.MustCompile(`^[A-Za-z0-9_.-]{1,96}$`)
var videoBV = regexp.MustCompile(`^BV1[A-Za-z0-9]{9}$`)
var providerPaths = []struct {
	provider string
	pattern  *regexp.Regexp
}{
	{"bilibili", regexp.MustCompile(`^((www|m)\.)?bilibili\.com/video/BV1[A-Za-z0-9]{9}/?$`)},
	{"mango", regexp.MustCompile(`^www\.mgtv\.com/b/\d+/\d+\.html$`)},
	{"tencent", regexp.MustCompile(`^v\.qq\.com/x/(cover|page)/[\w/-]+\.html$`)},
	{"iqiyi", regexp.MustCompile(`^www\.iqiyi\.com/v_[\w-]+\.html$`)},
	{"youku", regexp.MustCompile(`^v\.youku\.com/v_show/id_[\w=-]+\.html$`)},
}

func videoProvider(raw string) string {
	if !browserURL(raw) || len(raw) > 1200 {
		return ""
	}
	u, _ := url.Parse(raw)
	domain := strings.ToLower(u.Hostname())
	if net.ParseIP(domain) != nil || strings.HasSuffix(domain, ".localhost") || strings.HasSuffix(domain, ".local") || strings.HasSuffix(domain, ".internal") {
		return ""
	}
	for _, p := range providerPaths {
		if p.pattern.MatchString(domain + u.EscapedPath()) {
			return p.provider
		}
	}
	return "web"
}

type videoHandler = func(context.Context, Scope, json.RawMessage) (any, error)

func videoLookup(fn VideoFinder) videoHandler {
	return func(ctx context.Context, s Scope, raw json.RawMessage) (any, error) {
		var q struct {
			Query string `json:"query"`
		}
		if !decodeBrowser(raw, &q) || strings.TrimSpace(q.Query) == "" || len([]rune(q.Query)) > 200 {
			return nil, ErrProtocol
		}
		rows, err := fn(ctx, s, q.Query)
		if err != nil {
			return nil, err
		}
		if len(rows) > 10 {
			return nil, ErrProtocol
		}
		for _, r := range rows {
			if videoProvider(r.URL) == "" || strings.TrimSpace(r.Title) == "" || len([]rune(r.Title)) > 200 {
				return nil, ErrProtocol
			}
		}
		if rows == nil {
			rows = []VideoLink{}
		}
		return map[string]any{"sources": rows}, nil
	}
}

func (v VideoActions) Register(h *Host) error {
	if h == nil {
		return ErrProtocol
	}
	methods := map[string]videoHandler{}
	if v.Search != nil {
		methods["video.search"] = videoLookup(v.Search)
	}
	if v.Series != nil {
		methods["video.series"] = videoLookup(v.Series)
	}
	if v.Latest != nil {
		methods["video.latest"] = func(ctx context.Context, s Scope, raw json.RawMessage) (any, error) {
			var q struct {
				Name string `json:"name"`
			}
			if !decodeBrowser(raw, &q) || strings.TrimSpace(q.Name) == "" || len([]rune(q.Name)) > 48 {
				return nil, ErrProtocol
			}
			r, err := v.Latest(ctx, s, q.Name)
			if err != nil {
				return nil, err
			}
			if r.Name != q.Name || r.UID <= 0 || r.UID > 1<<53-1 || r.Name == "原神" && r.UID != 401742377 || !videoBV.MatchString(r.BVID) || !r.Verified || !r.Latest || strings.TrimSpace(r.Title) == "" || len([]rune(r.Title)) > 240 || r.PublishedUnix <= 0 || r.PublishedUnix > time.Now().Unix() {
				return nil, ErrProtocol
			}
			return r, nil
		}
	}
	p := v.Player
	p.Providers = slices.Clone(p.Providers)
	controls := v.Play != nil || v.Status != nil || v.Control != nil || v.Fullscreen != nil
	if controls {
		if h.Player != nil || !p.Visible || !playerID.MatchString(p.ID) || len(p.Providers) == 0 {
			return ErrProtocol
		}
		for i, name := range p.Providers {
			if !slices.Contains([]string{"bilibili", "mango", "tencent", "iqiyi", "youku", "web"}, name) || slices.Contains(p.Providers[:i], name) {
				return ErrProtocol
			}
		}
		for name, enabled := range map[string]bool{"video.play": v.Play != nil, "video.status": v.Status != nil, "video.control": v.Control != nil, "video.fullscreen": v.Fullscreen != nil} {
			if enabled {
				methods[name] = v.command(name, p)
			}
		}
	}
	if len(methods) == 0 {
		return ErrProtocol
	}
	for name := range methods {
		if h.Handlers[name] != nil {
			return ErrProtocol
		}
	}
	if h.Handlers == nil {
		h.Handlers = map[string]videoHandler{}
	}
	for name, fn := range methods {
		h.Handlers[name] = fn
	}
	if controls {
		h.Player = &p
	}
	return nil
}

func (v VideoActions) command(name string, p VideoPlayer) videoHandler {
	return func(ctx context.Context, s Scope, raw json.RawMessage) (any, error) {
		var a struct {
			ID      string `json:"player_id"`
			URL     string `json:"url"`
			Action  string `json:"action"`
			Enabled *bool  `json:"enabled"`
		}
		if !decodeBrowser(raw, &a) || a.ID != p.ID || (a.URL != "") != (name == "video.play") || (a.Action != "") != (name == "video.control") || (a.Enabled != nil) != (name == "video.fullscreen") {
			return nil, ErrProtocol
		}
		var r VideoPlayback
		var err error
		switch name {
		case "video.play":
			if !slices.Contains(p.Providers, videoProvider(a.URL)) {
				return nil, ErrProtocol
			}
			r, err = v.Play(ctx, s, a.ID, a.URL)
		case "video.status":
			r, err = v.Status(ctx, s, a.ID)
		case "video.control":
			if a.Action != "play" && a.Action != "pause" {
				return nil, ErrProtocol
			}
			r, err = v.Control(ctx, s, a.ID, a.Action)
		case "video.fullscreen":
			r, err = v.Fullscreen(ctx, s, a.ID, *a.Enabled)
		default:
			return nil, ErrProtocol
		}
		if err != nil {
			return nil, err
		}
		if !r.Visible || r.PlayerID != p.ID || !slices.Contains(p.Providers, videoProvider(r.URL)) || a.URL != "" && r.URL != a.URL || r.BeforeMS < 0 || r.AfterMS < 0 || r.BeforeMS > 1<<53-1 || r.AfterMS > 1<<53-1 {
			return nil, ErrProtocol
		}
		switch r.Playback {
		case "playing":
			if r.Advertising || r.AfterMS <= r.BeforeMS {
				return nil, ErrProtocol
			}
		case "paused", "waiting", "blocked", "missing", "ended", "error", "unknown":
		default:
			return nil, ErrProtocol
		}
		return r, nil
	}
}
