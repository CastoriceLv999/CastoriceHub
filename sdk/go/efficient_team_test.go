package hub

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"slices"
	"sync/atomic"
	"testing"
)

func TestTeamMemoryExplicitControlOnly(t *testing.T) {
	var requests atomic.Int32
	var changes atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		requests.Add(1)
		if r.Header.Get("Authorization") != "Bearer temporary-client" {
			t.Error("missing test identity")
		}
		if r.URL.Path == "/api/v1/host/capabilities" && r.Method == http.MethodGet {
			fmt.Fprintf(w, `{"protocol":1,"version":1,"route_id":"%s","dispatch":{"version":1,"team_work":1,"adaptive_team":1,"efficient_team":1}}`, digest(nil))
			return
		}
		if r.URL.Path != "/api/v1/host/team/memory" || r.URL.RawQuery != "" {
			t.Error("unexpected control route", r.URL)
			return
		}
		switch r.Method {
		case http.MethodGet:
			fmt.Fprint(w, `{"enabled":true,"samples":4,"persistent":true}`)
		case http.MethodPost:
			var data map[string]string
			if json.NewDecoder(r.Body).Decode(&data) != nil || len(data) != 1 {
				t.Error("unexpected identity or body")
				return
			}
			i := int(changes.Add(1)) - 1
			if i >= 3 || data["action"] != []string{"disable", "clear", "enable"}[i] {
				t.Error("unexpected write", data)
				return
			}
			fmt.Fprintf(w, `{"enabled":%t,"samples":%d,"persistent":false}`, i == 2, []int{4, 0, 0}[i])
		default:
			t.Error("unexpected method", r.Method)
		}
	}))
	defer server.Close()
	client := public(server.URL + "/api/v1/host")
	defer client.Close()
	ctx := t.Context()
	if _, err := client.TeamMemory(ctx); err != ErrIdentity {
		t.Fatal("unpaired read", err)
	}
	if _, err := client.ChangeTeamMemory(ctx, "clear"); err != ErrIdentity {
		t.Fatal("unpaired mutation", err)
	}
	client.token, client.client = "temporary-client", "studio"
	for _, action := range []string{"", "Enable", "delete", "enable ", "../../turns", "disable?p=other"} {
		if _, err := client.ChangeTeamMemory(ctx, action); err != ErrProtocol {
			t.Fatal("unexpected action", action, err)
		}
	}
	if requests.Load() != 0 {
		t.Fatal("invalid call reached transport")
	}
	c, err := client.Capabilities(ctx)
	if err != nil || !c.SupportsEfficientTeam() || !c.SupportsTeamMemory() {
		t.Fatal(c, err)
	}
	if _, err := c.PlanTeamCoding("a", "b", "go", CodingOptions{Mode: "sandbox"}, TeamOptions{Mode: "on"}); err == nil {
		t.Fatal("memory granted coding")
	}
	status, err := client.TeamMemory(ctx)
	if err != nil || status != (TeamMemoryStatus{true, 4, true}) || changes.Load() != 0 {
		t.Fatal(status, err)
	}
	for i, action := range []string{"disable", "clear", "enable"} {
		status, err = client.ChangeTeamMemory(ctx, action)
		if err != nil || status.Enabled != (i == 2) || status.Samples != []int{4, 0, 0}[i] || status.Persistent || changes.Load() != int32(i+1) {
			t.Fatal(status, err)
		}
	}
}

func TestTeamMemoryLegacyAndInvalidReceipts(t *testing.T) {
	var posts atomic.Int32
	replies := []string{`{"enabled":false,"samples":7}`, `{"enabled":false,"samples":-1,"persistent":false}`, `{"enabled":false,"samples":3,"persistent":true}`, `{"enabled":false,"samples":0,"persistent":true}`}
	var version atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodGet && r.URL.Path == "/api/v1/host/capabilities" {
			fmt.Fprintf(w, `{"protocol":1,"version":1,"route_id":"%s","dispatch":{"version":1,"team_work":1,"adaptive_team":1,"efficient_team":%d}}`, digest(nil), version.Load())
			return
		}
		if r.Method != http.MethodPost || r.URL.Path != "/api/v1/host/team/memory" {
			t.Error("unexpected request")
			return
		}
		n := int(posts.Add(1)) - 1
		if n >= len(replies) {
			t.Error("automatic retry")
			return
		}
		fmt.Fprint(w, replies[n])
	}))
	defer server.Close()
	c := public(server.URL + "/api/v1/host")
	c.token, c.client = "token", "test"
	defer c.Close()
	ctx := t.Context()
	for _, v := range []int32{0, 2} {
		version.Store(v)
		cap, err := c.Capabilities(ctx)
		if err != nil || !cap.SupportsAdaptiveTeam() || cap.SupportsEfficientTeam() || cap.SupportsTeamMemory() {
			t.Fatal("legacy support", cap, err)
		}
		if _, err := c.ChangeTeamMemory(ctx, "clear"); err != ErrProtocol || posts.Load() != 0 {
			t.Fatal(err)
		}
	}
	version.Store(1)
	for _, action := range []string{"disable", "disable", "clear", "enable"} {
		if _, err := c.ChangeTeamMemory(ctx, action); err != ErrProtocol {
			t.Fatal("invalid status accepted", err)
		}
	}
	if posts.Load() != 4 {
		t.Fatal("unexpected retry", posts.Load())
	}
}

func TestTeamLocalValidation(t *testing.T) {
	plan := Event{Type: "step.end", Tool: "team_plan", Output: json.RawMessage(`{"strategy":"coding","category":"sandbox","memory_samples":4,"memory_strategy":"compact","initial_tokens":512,"max_tokens":8192}`)}.TeamEvent().Plan
	if plan == nil || plan.Category != "sandbox" || plan.MemorySamples != 4 || plan.MemoryStrategy != "compact" || plan.InitialTokens != 512 || plan.MaxTokens != 8192 {
		t.Fatal(plan)
	}
	budget := Event{Type: "step.end", Tool: "team_budget", Output: json.RawMessage(`{"status":"incomplete","checks":3,"expansions":1,"peak_concurrency":2,"memory_samples":4,"contributors":2}`)}.TeamEvent().Budget
	if budget == nil || budget.Status != "incomplete" || budget.Checks != 3 || budget.Expansions != 1 || budget.PeakConcurrency != 2 || budget.MemorySamples != 4 || budget.Contributors != 2 {
		t.Fatal(budget)
	}
	for _, kind := range []string{"math", "json", "text", "table", "sandbox"} {
		for _, status := range []string{"passed", "failed", "unknown"} {
			out := json.RawMessage(fmt.Sprintf(`{"kind":"%s","status":"%s","detail":"checked","count":2}`, kind, status))
			evt := Event{Type: "step.end", Tool: "team_validation", Status: "completed", Output: out}.TeamEvent()
			if evt.Validation == nil || *evt.Validation != (TeamValidation{kind, status, "checked", 2}) || evt.Status != "completed" || evt.Result != nil {
				t.Fatal(evt)
			}
			if err := (&Client{}).Decide(t.Context(), "id", evt.Event, true, ""); err != ErrProtocol {
				t.Fatal("approval from check", err)
			}
		}
	}
	for _, payload := range []string{`"future"`, `{"kind":"custom","status":"passed","count":1}`, `{"kind":"math","status":"passed"}`, `{"kind":"math","status":"passed","count":-1,"detail":"checked"}`, `{"kind":"math","status":"unknown-state","detail":"checked","count":2}`} {
		raw := json.RawMessage(payload)
		e := Event{Type: "step.end", Tool: "team_validation", Output: raw}.TeamEvent()
		if e.Validation != nil || !slices.Equal(e.Output, raw) {
			t.Fatal(e)
		}
	}
}
