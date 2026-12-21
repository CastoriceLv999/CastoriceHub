package hub

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"testing"
)

func TestCommonPermissionScope(t *testing.T) {
	c := Capabilities{Configured: true, RouteID: strings.Repeat("a", 64), Tools: []string{"launch_app", "run_host_code", "web_search", "open_url"}}
	c.Dispatch.Version = 1
	c.Dispatch.Auto = []string{"launch_app", "run_host_code", "search_apps", "web_search"}
	c.Dispatch.Common = []string{"launch_app", "run_host_code", "search_apps", "open_url"}
	turn, err := c.PlanCommon("space", "session", "打开桌面的云原神")
	if err != nil || !slices.Equal(turn.Tools, []string{"launch_app"}) {
		t.Fatal(turn, err)
	}
	c.Dispatch.Common = nil
	if !slices.Equal(c.CommonTools(), []string{"launch_app", "web_search"}) {
		t.Fatal(c.CommonTools())
	}
	plain, err := c.PlanChat("space", "session", "hello")
	if err != nil || plain.Dispatch != "explicit" || len(plain.Tools) != 0 {
		t.Fatal(plain, err)
	}
	none, err := c.Plan("space", "session", "hello", "auto")
	b, _ := json.Marshal(none)
	if err != nil || !strings.Contains(string(b), `"tools":[]`) {
		t.Fatal(string(b), err)
	}
	c.Dispatch.Common = []string{}
	hint, err := c.PlanCommon("space", "session", "打开云原神")
	b, _ = json.Marshal(hint)
	if err != nil || strings.Contains(string(b), `"tools"`) {
		t.Fatal(string(b), err)
	}
	ev := Event{Type: "step.end", Tool: "tool_access", Output: json.RawMessage(`{"reason":"permission_required","tools":["launch_app"],"page":"#settings/clients"}`)}
	if n, ok := ev.AccessNotice(); !ok || n.Tools[0] != "launch_app" {
		t.Fatal(n)
	}
	ev.Tool = "other"
	if _, ok := ev.AccessNotice(); ok {
		t.Fatal("non-policy output")
	}
}

func TestAccessNoticeOverSSE(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		fmt.Fprint(w, `data: {"type":"message.start"}

data: {"type":"step.start","step_id":"p1","tool":"tool_access"}

data: {"type":"step.end","step_id":"p1","status":"completed","output":{"reason":"not_selected","tools":["launch_app"],"page":"#settings/clients"}}

data: {"type":"message.end","status":"completed"}

`)
	}))
	defer server.Close()
	client := public(server.URL + "/api/v1/host")
	defer client.Close()
	c := Capabilities{Configured: true, RouteID: digest(nil)}
	c.Dispatch.Version = 1
	tr, err := c.PlanCommon("space", "session", "打开应用")
	if err != nil {
		t.Fatal(err)
	}
	found := 0
	err = client.Start(context.Background(), tr, func(e Event) error {
		if p, ok := e.AccessNotice(); ok && p.Reason == "not_selected" {
			found++
		}
		return nil
	})
	if err != nil || found != 1 {
		t.Fatal(err, found)
	}
}

func TestNativeReviewWindow(t *testing.T) {
	c := Capabilities{Configured: true, RouteID: digest(nil)}
	c.Dispatch.Version = 1
	turn, err := c.PlanCommon("space", "session", "打开微信")
	if err != nil {
		t.Fatal(err)
	}
	if c.AttachWindow(&turn, 42) == nil {
		t.Fatal("unexpected support")
	}
	c.Dispatch.NativeReview = 1
	if c.AttachWindow(&turn, 0) == nil {
		t.Fatal("invalid handle")
	}
	if err := c.AttachWindow(&turn, 42); err != nil {
		t.Fatal(err)
	}
	raw, err := json.Marshal(turn)
	if err != nil || !strings.Contains(string(raw), `"owner_window":42`) {
		t.Fatal(string(raw))
	}
	turn.Route = digest([]byte("another route"))
	if c.AttachWindow(&turn, 1234) == nil {
		t.Fatal("changed route")
	}
}
