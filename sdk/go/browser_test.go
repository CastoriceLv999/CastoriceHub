package hub

import (
	"context"
	"testing"
)

func TestBrowserActions(t *testing.T) {
	h := Host{Browser: "background"}
	called := 0
	actions := BrowserActions{
		Media: func(_ context.Context, s Scope, q BrowserMedia) (BrowserPlayback, error) {
			called++
			return BrowserPlayback{BrowserOpened: BrowserOpened{URL: "https://video.example/", Visible: true, Playback: "playing"}, BeforeMS: 1, AfterMS: int64(called)}, nil
		},
		Interact: func(_ context.Context, s Scope, q BrowserInteraction) (BrowserOpened, error) {
			called++
			return BrowserOpened{URL: q.URL, Visible: true}, nil
		},
	}
	if actions.Register(&h) == nil {
		t.Fatal("background browser accepted")
	}
	h.Browser = "visible"
	if err := actions.Register(&h); err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	for _, raw := range []string{`{"action":"js"}`, `{"action":"play","script":"x"}`, `{"action":"pause","url":"file:///tmp"}`} {
		if _, e := h.Handlers["browser.media"](ctx, Scope{}, []byte(raw)); e == nil {
			t.Fatal(raw)
		}
	}
	if _, e := h.Handlers["browser.interact"](ctx, Scope{}, []byte(`{"action":"key","text":"Ctrl+L","url":"https://video.example/"}`)); e == nil || called != 0 {
		t.Fatal("unsafe key")
	}
	for i := 0; i < 2; i++ {
		_, e := h.Handlers["browser.media"](ctx, Scope{}, []byte(`{"action":"play","url":null}`))
		if (i == 0) != (e != nil) {
			t.Fatal("unexpected progress validation", e)
		}
	}
	if _, e := h.Handlers["browser.interact"](ctx, Scope{}, []byte(`{"action":"type","text":"hello","url":"https://video.example/"}`)); e != nil {
		t.Fatal(e)
	}
}
