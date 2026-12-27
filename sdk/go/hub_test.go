package hub

import (
	"bytes"
	"context"
	"crypto/ed25519"
	"crypto/rand"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func TestLimitsAndTrustedCatalog(t *testing.T) {
	pub, key, _ := ed25519.GenerateKey(rand.Reader)
	m := index{Service: "castorice-agent", Schema: 1, Version: "1.2.0", Min: 1, Max: 1, Platform: "windows-x64", Channel: "stable", Published: 100, Expires: 500, KeyID: digest(pub)}
	for _, item := range []string{"Lite", "Full"} {
		m.Targets = append(m.Targets, Target{Name: "CastoriceHub-1.2.0-" + item + "-win-x64.zip", Edition: strings.ToLower(item), SHA256: digest(nil), Manifest: digest(nil), Size: 32, Expanded: 64})
	}
	b, _ := json.Marshal(m)
	sig := []byte(base64.StdEncoding.EncodeToString(ed25519.Sign(key, append([]byte("CastoriceHub.release.v1\x00"), b...))))
	if _, e := verify(b, sig, pub, 150, false); e != nil {
		t.Fatal(e)
	}
	if _, e := verify(b, sig, pub, 501, false); e == nil {
		t.Fatal("expired")
	}
	if _, e := VerifyRelease(b, sig); e == nil {
		t.Fatal("untrusted signer")
	}
	b[11] ^= 1
	if _, e := verify(b, sig, pub, 150, false); e == nil {
		t.Fatal("modified catalog")
	}
	for _, name := range []string{"../x", "a/../x", "C:/x", "a\\b", "web//a", "/absolute", "dir./payload"} {
		if safePath(name) {
			t.Fatal(name)
		}
	}
	if compareVersion("1.10.1", "1.2.9") <= 0 {
		t.Fatal("version ordering")
	}
}

func TestNoSecretBeforeProof(t *testing.T) {
	var seen atomic.Bool
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "" {
			seen.Store(true)
		}
		fmt.Fprint(w, `{"proof":"invalid"}`)
	}))
	defer server.Close()
	link := &Link{linkRecord{1, server.URL + "/api/v1/host", NewID(), "tester", NewID(), "sample"}}
	c, err := link.Connect(context.Background())
	if err == nil || seen.Load() || c != nil {
		t.Fatal("untrusted server accepted")
	}
	for _, url := range []string{"https://example.org/api/v1/host", "http://127.0.0.1:123/other", "http://example.org:8000/api/v1/host", "http://x@127.0.0.1:8000/api/v1/host"} {
		if endpoint(url) {
			t.Fatal("bad endpoint")
		}
	}
}

func TestTurnScopeStreamAndRecovery(t *testing.T) {
	calls := 0
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == "POST" {
			calls++
			w.Header().Set("Content-Type", "text/event-stream")
			fmt.Fprint(w, "data: {\"type\":\"message.start\"}\n\ndata: {\"type\":\"text.delta\",\"text\":\"hello\"}\n\n")
		} else {
			fmt.Fprint(w, "{}")
		}
	}))
	defer server.Close()
	client := public(server.URL + "/api/v1/host")
	defer client.Close()
	caps := Capabilities{Configured: true, RouteID: digest(nil), Tools: []string{"search_apps"}}
	if _, e := caps.Plan("space", "session", "hello", "explicit", "open_url"); e == nil {
		t.Fatal("widened")
	}
	turn, e := caps.Plan("space", "session", "hello", "explicit")
	if e != nil {
		t.Fatal(e)
	}
	ctx := context.Background()
	if e = client.Start(ctx, turn, func(ev Event) error { return nil }); e == nil {
		t.Fatal("incomplete stream")
	}
	if _, e = client.Recover(ctx, turn.ID); e != nil || calls != 1 {
		t.Fatal(e, calls)
	}
	if e = client.Decide(ctx, turn.ID, Event{Type: "step.progress", ReviewAt: "hub"}, true, ""); e == nil {
		t.Fatal("self approved")
	}
	if _, e := client.SettingsURL("https://outside"); e == nil {
		t.Fatal("unsafe link")
	}
}

func TestDPAPI(t *testing.T) {
	if os.Getenv("OS") != "Windows_NT" {
		t.Skip("Windows only")
	}
	link := &Link{linkRecord{1, Desktop, NewID(), "test-app", NewID(), strings.Repeat("z", 43)}}
	file := filepath.Join(t.TempDir(), "session")
	if err := link.Save(file); err != nil {
		t.Fatal(err)
	}
	bytesSaved, e := os.ReadFile(file)
	if e != nil || bytes.Contains(bytesSaved, []byte(link.record.Secret)) {
		t.Fatal("plain credential")
	}
	copy, e := Load(file, Desktop, "test-app")
	if e != nil || copy.record != link.record {
		t.Fatal("load failure", e)
	}
	if _, e = Load(file, Development, "test-app"); e == nil {
		t.Fatal("identity changed")
	}
}

func TestInstallSignedPackages(t *testing.T) {
	dir := os.Getenv("CASTORICE_TEST_RELEASE")
	if dir == "" {
		t.Skip("opt-in isolated Windows package test")
	}
	if os.Getenv("CASTORICE_HUB_PORT") == "" || os.Getenv("CASTORICE_DATA_DIR") == "" {
		t.Fatal("isolated settings required")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 6*time.Minute)
	defer cancel()
	preview := os.Getenv("CASTORICE_TEST_CHANNEL") == "preview"
	open := OpenRelease
	if preview {
		open = OpenPreviewRelease
	}
	r, e := open(dir)
	if e != nil {
		t.Fatal(e)
	}
	if expected := os.Getenv("CASTORICE_TEST_VERSION"); expected != "" && r.Version() != expected {
		t.Fatal("unexpected release", r.Version())
	}
	s := Store{Dir: t.TempDir(), Preview: preview}
	install := func(edition string) Installation {
		asset, e := r.Target(edition)
		if e != nil {
			t.Fatal(e)
		}
		app, e := s.Install(ctx, r, edition, filepath.Join(dir, asset.Name))
		if e != nil {
			t.Fatal("install", edition, e)
		}
		return app
	}
	lite := install("lite")
	defer func() {
		if _, err := os.Stat(lite.Directory); errors.Is(err, os.ErrNotExist) {
			return
		}
		if _, e := run(ctx, lite, "stop"); e != nil {
			t.Error("stop", e)
		}
	}()
	if _, e = s.Wake(ctx); e != nil {
		t.Fatal(e)
	}
	root := "http://127.0.0.1:" + os.Getenv("CASTORICE_HUB_PORT")
	hub, e := Probe(ctx, root+"/api/v1/host")
	if e != nil {
		t.Fatal(e)
	}
	// The isolated test harness acts as the owner page. Shipped clients never approve pairing.
	pairClient := func(name string) *Client {
		l, e := Pair(ctx, hub, name, []string{"host_browser_open"}, func(code string, ttl time.Duration) error {
			local := &http.Client{Transport: &http.Transport{Proxy: nil}, Timeout: 5 * time.Second}
			defer local.CloseIdleConnections()
			do := func(method, path string, b []byte, out any) error {
				req, _ := http.NewRequestWithContext(ctx, method, root+"/api/settings/clients"+path, bytes.NewReader(b))
				req.Header.Set("X-Castorice-Settings", "1")
				req.Header.Set("Origin", root)
				req.Header.Set("Content-Type", "application/json")
				res, e := local.Do(req)
				if e != nil {
					return e
				}
				defer res.Body.Close()
				if res.StatusCode != 200 {
					return fmt.Errorf("test owner %d", res.StatusCode)
				}
				if out != nil {
					return json.NewDecoder(res.Body).Decode(out)
				}
				return nil
			}
			var list struct {
				Pending []struct {
					ID   string `json:"pairing_id"`
					Code string
				}
			}
			if e := do("GET", "", nil, &list); e != nil {
				return e
			}
			if len(list.Pending) != 1 || list.Pending[0].Code != code {
				return ErrIdentity
			}
			b, _ := json.Marshal(map[string]any{"approve": true, "code": code, "tools": []string{"host_browser_open"}})
			return do("POST", "/"+list.Pending[0].ID+"/review", b, nil)
		})
		if e != nil {
			t.Fatal("pair", e)
		}
		path := filepath.Join(t.TempDir(), "secret")
		if e = l.Save(path); e != nil {
			t.Fatal(e)
		}
		saved, e := Load(path, hub.Root, name)
		if e != nil {
			t.Fatal(e)
		}
		c, e := saved.Connect(ctx)
		if e != nil {
			t.Fatal("connect", e)
		}
		t.Cleanup(c.Close)
		return c
	}
	a, b := pairClient("demo-md"), pairClient("demo-app")
	la, e := a.Acquire(ctx)
	if e != nil {
		t.Fatal(e)
	}
	lb, e := b.Acquire(ctx)
	if e != nil {
		t.Fatal(e)
	}
	if e = a.Release(ctx, la); e != nil {
		t.Fatal(e)
	}
	if _, e = run(ctx, lite, "stop-if-idle"); !errors.Is(e, ErrBusy) {
		t.Fatal("shared stop should fail", e)
	}
	if err := s.Uninstall(ctx); !errors.Is(err, ErrBusy) {
		t.Fatal("busy uninstall", err)
	}
	lb, e = b.Renew(ctx, lb)
	if e != nil {
		t.Fatal(e)
	}
	if _, e = b.Service(ctx); e != nil {
		t.Fatal(e)
	}
	if _, e = b.Suggest(ctx, "hybrid", "modelbest"); e != nil {
		t.Fatal(e)
	}
	if e = b.Release(ctx, lb); e != nil {
		t.Fatal(e)
	}
	full := install("full")
	team, e := a.Team(ctx)
	if e != nil || len(team.Cards) != 7 {
		t.Fatal("restart and reuse", e)
	}
	gif, e := a.Avatar(ctx, team.Cards[0])
	if e != nil || len(gif) == 0 {
		t.Fatal("full avatar", e)
	}
	if os.Getenv("CASTORICE_TEST_OLLAMA") == "1" {
		caps, e := a.Capabilities(ctx)
		if e != nil || caps.Provider != "ollama" || !caps.Loopback {
			t.Fatal("unexpected route", e)
		}
		turn, e := caps.Plan("space", "session", "Open https://example.org/", "explicit")
		if e != nil {
			t.Fatal(e)
		}
		count := 0
		host := Host{Browser: "visible", Current: func() Scope { return Scope{"sample", 1} },
			Handlers: map[string]func(context.Context, Scope, json.RawMessage) (any, error){
				"browser.open": func(_ context.Context, _ Scope, args json.RawMessage) (any, error) {
					count++
					return map[string]any{"url": "https://example.org/", "visible": true}, nil
				}},
			Review: func(_ context.Context, e Event) bool { return e.Tool == "host_browser_open" }}
		if e = a.Negotiate(ctx, &turn, host); e != nil {
			t.Fatal("negotiate", e)
		}
		if e = a.RunHost(ctx, turn, host, nil); e != nil || count != 1 {
			t.Fatal("host action", e, count)
		}
		if _, e = a.Recover(ctx, turn.ID); e != nil {
			t.Fatal(e)
		}
		if _, e = a.Snapshot(ctx, turn.ID); e != nil {
			t.Fatal(e)
		}
		if e = a.Watch(ctx, turn.ID, "", func(v TeamUpdate) error { return nil }); e != nil {
			t.Fatal(e)
		}
		if e = a.Start(ctx, turn, func(Event) error { return nil }); !IsStatus(e, 409) {
			t.Fatal("replay", e)
		}
	}
	back, e := s.Rollback(ctx)
	if e != nil || back != lite {
		t.Fatal("rollback", e)
	}
	if _, e = b.Service(ctx); e != nil {
		t.Fatal("pairing lost", e)
	}
	html := filepath.Join(full.Directory, "web", "index.html")
	original, err := os.ReadFile(html)
	if err != nil {
		t.Fatal(err)
	}
	if e = os.WriteFile(html, []byte("tampered"), 0600); e != nil {
		t.Fatal(e)
	}
	if _, e = s.Rollback(ctx); !errors.Is(e, ErrUntrusted) {
		t.Fatal("accepted tampering", e)
	}
	if current, e := s.Current(); e != nil || current != lite {
		t.Fatal("changed healthy selection", e)
	}
	if e = os.WriteFile(html, original, 0600); e != nil {
		t.Fatal(e)
	}
	user := filepath.Join(s.Dir, "user-note")
	if e = os.WriteFile(user, []byte("keep"), 0600); e != nil {
		t.Fatal(e)
	}
	if e = s.Uninstall(ctx); e != nil {
		t.Fatal(e)
	}
	if _, e = os.Stat(user); e != nil {
		t.Fatal(e)
	}
	if _, e = s.Current(); !errors.Is(e, os.ErrNotExist) {
		t.Fatal("still installed")
	}
}
