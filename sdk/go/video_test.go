package hub

import (
	"context"
	"encoding/json"
	"testing"
)

func TestNativeVideo(t *testing.T) {
	ctx := context.Background()
	scope := Scope{ID: "s", Revision: 4}
	const target = "https://www.bilibili.com/video/BV1TESTONLY1/"
	h := Host{Browser: "background"}
	count := 0
	var controls []string
	record := func(id string) (VideoPlayback, error) {
		count++
		return VideoPlayback{PlayerID: id, BrowserPlayback: BrowserPlayback{
			BrowserOpened: BrowserOpened{URL: target, Visible: true, Playback: "playing"}, BeforeMS: 5, AfterMS: 1200}}, nil
	}
	find := func(_ context.Context, s Scope, q string) ([]VideoLink, error) {
		return []VideoLink{{"Video", target}}, nil
	}
	actions := VideoActions{
		Player: VideoPlayer{"screen", true, []string{"bilibili"}},
		Play: func(_ context.Context, s Scope, id, url string) (VideoPlayback, error) {
			if s != scope || url != target {
				t.Fatal("changed destination")
			}
			return record(id)
		},
		Latest: func(_ context.Context, _ Scope, name string) (VideoUpload, error) {
			return VideoUpload{name, 401742377, "BV1TESTONLY1", "sample", 1704067200, true, true}, nil
		},
		Search: find, Series: find,
		Control: func(_ context.Context, s Scope, id, verb string) (VideoPlayback, error) {
			controls = append(controls, verb)
			return record(id)
		},
		Status: func(_ context.Context, s Scope, id string) (VideoPlayback, error) { return record(id) },
		Fullscreen: func(_ context.Context, s Scope, id string, on bool) (VideoPlayback, error) {
			r, e := record(id)
			r.Fullscreen = on
			return r, e
		},
	}
	if err := actions.Register(&h); err != nil || h.Player == nil || len(h.Handlers) != 7 {
		t.Fatal(err)
	}
	if actions.Register(&h) == nil {
		t.Fatal("duplicate handlers")
	}
	for _, raw := range []string{
		`{"player_id":"other","url":"` + target + `"}`,
		`{"player_id":"screen","url":"https://www.bilibili.com.evil.example/video/BV1TESTONLY1/"}`,
		`{"player_id":"screen","url":"https://www.bilibili.com/video/fake"}`,
		`{"player_id":"screen","url":"file:///tmp/x"}`,
	} {
		if _, e := h.Handlers["video.play"](ctx, scope, []byte(raw)); e == nil {
			t.Fatal(raw)
		}
	}
	if count != 0 {
		t.Fatal("called before validation")
	}
	for name, raw := range map[string]string{
		"video.latest": `{"name":"原神"}`, "video.search": `{"query":"sample"}`, "video.series": `{"query":"test"}`,
		"video.play": `{"player_id":"screen","url":"` + target + `"}`, "video.status": `{"player_id":"screen"}`,
		"video.control": `{"player_id":"screen","action":"pause"}`, "video.fullscreen": `{"player_id":"screen","enabled":true}`,
	} {
		r, e := h.Handlers[name](ctx, scope, json.RawMessage(raw))
		if e != nil || r == nil {
			t.Fatalf("%s: %v", name, e)
		}
	}
	if count != 4 || len(controls) != 1 || controls[0] != "pause" {
		t.Fatal("unexpected callbacks")
	}
	actions.Player.Visible = false
	if actions.Register(&Host{}) == nil {
		t.Fatal("hidden player accepted")
	}
}

func TestVideoReceiptRequiresEvidence(t *testing.T) {
	for _, state := range []string{"advertisement", "stalled", "wrong-player"} {
		h := Host{}
		a := VideoActions{Player: VideoPlayer{"slot", true, []string{"mango"}}, Status: func(_ context.Context, _ Scope, id string) (VideoPlayback, error) {
			out := VideoPlayback{PlayerID: id, BrowserPlayback: BrowserPlayback{BrowserOpened: BrowserOpened{URL: "https://www.mgtv.com/b/123/456.html", Visible: true, Playback: "playing"}, BeforeMS: 20, AfterMS: 80}}
			switch state {
			case "advertisement":
				out.Advertising = true
			case "stalled":
				out.AfterMS = 20
			case "wrong-player":
				out.PlayerID = "different"
			}
			return out, nil
		}}
		if err := a.Register(&h); err != nil {
			t.Fatal(err)
		}
		if _, e := h.Handlers["video.status"](context.Background(), Scope{}, json.RawMessage(`{"player_id":"slot"}`)); e == nil {
			t.Fatal(state)
		}
	}
}
