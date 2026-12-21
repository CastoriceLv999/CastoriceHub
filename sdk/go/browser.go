package hub

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"net/url"
	"strings"
)

// BrowserMedia is bound to a reviewed tab scope. Empty URL means the current
// visible player in that exact scope, never a different or background tab.
type BrowserMedia struct {
	Action string `json:"action"`
	URL    string `json:"url"`
}

type BrowserInteraction struct {
	Action string `json:"action"`
	URL    string `json:"url"`
	Text   string `json:"text"`
}

type BrowserOpened struct {
	URL      string `json:"url"`
	Visible  bool   `json:"visible"`
	Playback string `json:"playback,omitempty"`
}

type BrowserPlayback struct {
	BrowserOpened
	BeforeMS   int64 `json:"before_ms"`
	AfterMS    int64 `json:"after_ms"`
	Fullscreen bool  `json:"fullscreen"`
}

// BrowserActions extends Host. The client remains responsible for rechecking
// its scope, the page origin and the exact URL immediately before acting.
type BrowserActions struct {
	Media    func(context.Context, Scope, BrowserMedia) (BrowserPlayback, error)
	Interact func(context.Context, Scope, BrowserInteraction) (BrowserOpened, error)
}

func browserURL(raw string) bool {
	u, err := url.Parse(raw)
	return err == nil && u.Scheme == "https" && u.User == nil && u.Port() == "" && strings.Contains(u.Hostname(), ".")
}

func decodeBrowser(raw json.RawMessage, dest any) bool {
	d := json.NewDecoder(bytes.NewReader(raw))
	d.DisallowUnknownFields()
	return d.Decode(dest) == nil && d.Decode(new(any)) == io.EOF
}

// Register only operations available in the current visible host.
// Calling this on a background host is an error.
func (b BrowserActions) Register(h *Host) error {
	if h == nil || h.Browser != "visible" || (b.Media == nil && b.Interact == nil) {
		return ErrProtocol
	}
	if h.Handlers == nil {
		h.Handlers = map[string]func(context.Context, Scope, json.RawMessage) (any, error){}
	}
	if b.Media != nil && h.Handlers["browser.media"] != nil || b.Interact != nil && h.Handlers["browser.interact"] != nil {
		return ErrProtocol
	}
	if b.Media != nil {
		h.Handlers["browser.media"] = func(ctx context.Context, scope Scope, raw json.RawMessage) (any, error) {
			var a BrowserMedia
			if !decodeBrowser(raw, &a) || (a.URL != "" && !browserURL(a.URL)) {
				return nil, ErrProtocol
			}
			switch a.Action {
			case "status", "pause", "play", "fullscreen", "exit_fullscreen":
			default:
				return nil, ErrProtocol
			}
			r, e := b.Media(ctx, scope, a)
			if e != nil {
				return nil, e
			}
			if !r.Visible || !browserURL(r.URL) || (a.URL != "" && r.URL != a.URL) || r.BeforeMS < 0 || r.AfterMS < 0 || r.BeforeMS > 1<<53-1 || r.AfterMS > 1<<53-1 {
				return nil, ErrProtocol
			}
			switch r.Playback {
			case "playing":
				if r.AfterMS <= r.BeforeMS {
					return nil, ErrProtocol
				}
			case "paused", "waiting", "blocked", "missing", "ended", "error", "unknown":
			default:
				return nil, ErrProtocol
			}
			return r, nil
		}
	}
	if b.Interact != nil {
		h.Handlers["browser.interact"] = func(ctx context.Context, scope Scope, raw json.RawMessage) (any, error) {
			var a BrowserInteraction
			if !decodeBrowser(raw, &a) || !browserURL(a.URL) || strings.TrimSpace(a.Text) == "" || len([]rune(a.Text)) > 96 {
				return nil, ErrProtocol
			}
			switch a.Action {
			case "type", "click":
			case "key":
				switch a.Text {
				case "ArrowDown", "ArrowUp", "PageDown", "PageUp", "Escape", "Home", "End":
				default:
					return nil, ErrProtocol
				}
			default:
				return nil, ErrProtocol
			}
			r, e := b.Interact(ctx, scope, a)
			if e != nil {
				return nil, e
			}
			if !r.Visible || r.URL != a.URL {
				return nil, ErrProtocol
			}
			switch r.Playback {
			case "", "unknown", "playing", "paused":
				return r, nil
			}
			return nil, ErrProtocol
		}
	}
	return nil
}
