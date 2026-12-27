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

func TestAdaptiveTeamIsNotAGrant(t *testing.T) {
	caps := teamCaps()
	if caps.SupportsAdaptiveTeam() {
		t.Fatal("legacy route advertised adaptive planning")
	}
	caps.Dispatch.AdaptiveTeam = 1
	if !caps.SupportsAdaptiveTeam() {
		t.Fatal("missing adaptive planning")
	}
	opt := TeamOptions{Mode: "on"}
	if _, err := caps.PlanTeam("notes", "s", "analyze", opt); err != nil {
		t.Fatal(err)
	}
	caps.Tools = nil
	if _, err := caps.PlanTeamCoding("notes", "s", "run", CodingOptions{Mode: "sandbox"}, opt); err == nil {
		t.Fatal("adaptive flag granted runner")
	}
	caps.Tools = []string{"run_python"}
	turn, err := caps.PlanTeamCoding("notes", "s", "run", CodingOptions{Mode: "sandbox"}, opt)
	if err != nil || !slices.Equal(turn.Tools, []string{"run_python"}) {
		t.Fatal(turn, err)
	}
	for _, alter := range []func(*Turn){
		func(turn *Turn) { turn.Host = &Binding{} },
		func(turn *Turn) { turn.RequestAccess = true },
		func(turn *Turn) { turn.HistoryRounds = 1 },
		func(turn *Turn) { turn.Context = []Excerpt{{Text: "other work"}} },
		func(turn *Turn) { turn.Tools = append(turn.Tools, "read_file") },
	} {
		changed := turn
		alter(&changed)
		err := (&Client{}).RunTeam(t.Context(), changed, func(TeamEvent) error { t.Fatal("mixed request reached stream"); return nil })
		if err != ErrProtocol {
			t.Fatal(err)
		}
	}
	for _, change := range []func(*Capabilities){
		func(c *Capabilities) { c.Dispatch.Version = 2 },
		func(c *Capabilities) { c.Dispatch.AdaptiveTeam = 2 },
		func(c *Capabilities) { c.Dispatch.TeamWork = 0 },
	} {
		other := caps
		change(&other)
		if other.SupportsAdaptiveTeam() {
			t.Fatal("invalid route advertised adaptive planning")
		}
	}
}

func TestAdaptiveTeamRevisionAndFailedOutcome(t *testing.T) {
	var posts atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodGet && r.URL.Path == "/api/v1/host/capabilities" {
			fmt.Fprintf(w, `{"protocol":1,"version":1,"configured":true,"route_id":"%s","tools":["run_python"],"dispatch":{"version":1,"team_work":1,"adaptive_team":1,"coding":1}}`, digest(nil))
			return
		}
		posts.Add(1)
		var turn Turn
		if r.Method != http.MethodPost || r.URL.Path != "/api/v1/host/turns" || json.NewDecoder(r.Body).Decode(&turn) != nil ||
			turn.Team == nil || turn.Team.Version != 1 || turn.Team.Mode != "on" || !turn.validWorkflows() {
			t.Error("unexpected activity", r.Method, r.URL, turn)
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		fmt.Fprint(w, `data: {"type":"message.start"}

data: {"type":"step.start","step_id":"worker","tool":"subtask","input":{"task":"validate","agent_id":"w","kind":"tester","attempt":2}}

data: {"type":"step.start","step_id":"revision","tool":"team_revision"}

data: {"type":"step.end","step_id":"revision","status":"completed","output":{"revision":1,"reason":"Inspect discrepancies."}}

data: {"type":"step.end","step_id":"worker","status":"completed","output":"new report"}

data: {"type":"step.start","step_id":"program","tool":"run_python"}

data: {"type":"step.end","step_id":"program","status":"failed","output":{"status":"ok","exit_code":0,"validation_error":"No function."}}

data: {"type":"step.start","step_id":"cost","tool":"team_budget"}

data: {"type":"step.end","step_id":"cost","status":"completed","output":{"calls":5,"contributors":2,"members":3,"revisions":1,"status":"failed"}}

data: {"type":"message.end","status":"incomplete"}

`)
	}))
	defer server.Close()
	client := public(server.URL + "/api/v1/host")
	defer client.Close()
	ctx := t.Context()
	c, err := client.Capabilities(ctx)
	if err != nil || !c.SupportsAdaptiveTeam() {
		t.Fatal(c, err)
	}
	turn, err := c.PlanTeamCoding("notes", "s", "verify", CodingOptions{Mode: "sandbox"}, TeamOptions{Mode: "on"})
	if err != nil {
		t.Fatal(err)
	}
	var got []TeamEvent
	err = client.RunTeam(ctx, turn, func(e TeamEvent) error { got = append(got, e); return nil })
	if err != nil || len(got) != 10 || posts.Load() != 1 {
		t.Fatal(err, len(got), posts.Load())
	}
	if got[2].Revision != nil || got[3].Revision == nil || *got[3].Revision != (TeamRevision{1, "Inspect discrepancies."}) ||
		got[4].Member == nil || got[4].Member.Attempt != 2 {
		t.Fatal("lost identity or revision", got)
	}
	result, budget := got[6].Result, got[8].Budget
	if result == nil || result.ValidationError != "No function." || result.ExitCode == nil || *result.ExitCode != 0 ||
		got[6].Status != "failed" || budget == nil || budget.Members != 3 || budget.Contributors != 2 || budget.Revisions != 1 ||
		budget.Status != "failed" || got[9].Status != "incomplete" {
		t.Fatal(result, budget, got[9])
	}
	if client.Decide(ctx, turn.ID, got[3].Event, true, "") != ErrProtocol || posts.Load() != 1 {
		t.Fatal("revision caused an approval request")
	}
}

func TestAdaptiveRevisionOpaqueData(t *testing.T) {
	for _, raw := range []string{`{}`, `{"revision":"1","reason":"detail"}`, `{"reason":"opaque"}`, `{"revision":-1}`, `"new"`} {
		evt := Event{Type: "step.end", Tool: "team_revision", Output: json.RawMessage(raw)}.TeamEvent()
		if evt.Revision != nil || string(evt.Output) != raw {
			t.Fatal(evt)
		}
	}
}
