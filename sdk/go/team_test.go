package hub

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"runtime"
	"slices"
	"strings"
	"sync/atomic"
	"testing"
)

func teamCaps() Capabilities {
	c := codingCaps()
	c.Dispatch.TeamWork = 1
	return c
}

func TestTeamOptionsAndScopes(t *testing.T) {
	c := teamCaps()
	for _, mode := range []string{"on", "auto"} {
		v, err := c.PlanTeam("app", "session", "analyze", TeamOptions{Mode: mode})
		if err != nil || v.Team == nil || *v.Team != (TeamOptions{1, mode, 4, 8, 8192, 2}) {
			t.Fatal(v, err)
		}
		b, err := json.Marshal(v)
		if err != nil || v.Dispatch != "explicit" || !strings.Contains(string(b), `"tools":[]`) ||
			!strings.Contains(string(b), `"team":{"version":1,"mode":"`+mode+`","max_members":4,"max_calls":8,"max_tokens":8192,"concurrency":2}`) {
			t.Fatal(string(b), err)
		}
		if err := (&Client{}).Negotiate(t.Context(), &v, Host{
			Current:  func() Scope { t.Fatal("using host"); return Scope{} },
			Handlers: map[string]func(context.Context, Scope, json.RawMessage) (any, error){"x": nil},
		}); err != ErrProtocol {
			t.Fatal(err)
		}
	}
	for _, opt := range []TeamOptions{{1, "auto", 2, 4, 2048, 1}, {1, "on", 4, 12, 32768, 2}} {
		turn, err := c.PlanTeamCoding("app", "s", "run", CodingOptions{Mode: "sandbox"}, opt)
		if err != nil || !turn.validCoding() || turn.Team == nil || *turn.Team != opt || !slices.Equal(turn.Tools, []string{"run_python"}) {
			t.Fatal(turn, err)
		}
	}
	for _, bad := range []TeamOptions{
		{}, {Mode: "unknown"}, {Mode: "on", Version: 2}, {Mode: "on", MaxMembers: 1}, {Mode: "on", MaxMembers: 5},
		{Mode: "on", MaxCalls: 3}, {Mode: "auto", MaxCalls: 13}, {Mode: "on", MaxTokens: 2047}, {Mode: "auto", MaxTokens: 32769},
		{Mode: "on", Concurrency: -1}, {Mode: "off", Concurrency: 3},
	} {
		if _, err := c.PlanTeam("app", "s", "analyze", bad); err != ErrProtocol {
			t.Error("accepted", bad)
		}
	}
	c.Tools = nil
	if _, err := c.PlanTeamCoding("app", "s", "run", CodingOptions{Mode: "sandbox"}, TeamOptions{Mode: "on"}); err == nil {
		t.Fatal("no runner grant")
	}
	if _, err := c.PlanTeam("app", "s", "analyze", TeamOptions{Mode: "on"}); err != nil {
		t.Fatal("analysis requires no tool grants", err)
	}
}

func TestTeamProjectGrants(t *testing.T) {
	if runtime.GOOS != "windows" {
		t.Skip("Windows project paths")
	}
	c := teamCaps()
	coding := CodingOptions{Mode: "project", Language: "go", ProjectRoot: t.TempDir()}
	team := TeamOptions{Mode: "on"}
	v, err := c.PlanTeamCoding("app", "s", "inspect", coding, team)
	if err != nil || v.Team == nil || !v.validCoding() || !slices.Equal(v.Tools, []string{"run_host_code"}) || v.Coding.ProjectRoot != coding.ProjectRoot {
		t.Fatal(v, err)
	}
	c.Tools = []string{"run_host_code", "read_file"}
	if _, err := c.PlanTeamCoding("app", "s", "inspect", coding, team); err == nil {
		t.Fatal("missing list_folder")
	}
}

func TestTeamRejectsMutationBeforePost(t *testing.T) {
	client := &Client{}
	for _, change := range []func(*Turn){
		func(v *Turn) { v.Team.Version = 0 },
		func(v *Turn) { v.Team.Mode = "unexpected" },
		func(v *Turn) { v.Team.MaxTokens = 0 },
		func(v *Turn) { v.Dispatch = "auto" },
		func(v *Turn) { v.Tools = []string{"run_python"} },
		func(v *Turn) { v.Messages = append(v.Messages, Message{"user", "again"}) },
		func(v *Turn) { v.Messages[0].Role = "assistant" },
		func(v *Turn) { v.Messages[0].Content = " " },
		func(v *Turn) { v.Host = &Binding{} },
		func(v *Turn) { v.Context = []Excerpt{{Text: "document"}} },
		func(v *Turn) { v.HistoryBudget = 1024 },
		func(v *Turn) { v.HistoryRounds = 1 },
		func(v *Turn) { v.LoginID = "login" },
		func(v *Turn) { v.RequestAccess = true },
		func(v *Turn) { v.Proposals = true },
		func(v *Turn) { v.BiliProposal = true },
		func(v *Turn) { v.MediaTools = []string{"request_song"} },
	} {
		v, err := teamCaps().PlanTeam("app", "s", "analyze", TeamOptions{Mode: "auto"})
		if err != nil {
			t.Fatal(err)
		}
		change(&v)
		if err := client.Start(t.Context(), v, func(Event) error { return nil }); err != ErrProtocol {
			t.Fatal("invalid team reached transport", v, err)
		}
	}
}

func TestTeamOffAndOldHub(t *testing.T) {
	c := teamCaps()
	v, err := c.PlanCommon("app", "s", "search")
	if err != nil {
		t.Fatal(err)
	}
	v.HistoryRounds = 3
	if c.ConfigureTeam(&v, TeamOptions{Mode: "on"}) != ErrProtocol || v.Team != nil {
		t.Fatal("mixed scopes", v)
	}
	if err := c.ConfigureTeam(&v, TeamOptions{Mode: "off"}); err != nil || !v.validWorkflows() ||
		v.HistoryRounds != 3 || v.Dispatch != "auto" || !slices.Equal(v.Tools, []string{"web_search"}) || v.Team.Mode != "off" {
		t.Fatal("disabled team lost scope", v, err)
	}
	c.RouteID = digest([]byte("another"))
	if c.ConfigureTeam(&v, TeamOptions{Mode: "off"}) != ErrProtocol {
		t.Fatal("route mismatch")
	}

	// Older Hubs can advertise the read-only team feed without team_work.
	c.Team.Version = 1
	for _, version := range []int{0, 2} {
		c.Dispatch.TeamWork = version
		for _, mode := range []string{"on", "auto", "off"} {
			if _, err := c.PlanTeam("app", "s", "analyze", TeamOptions{Mode: mode}); err != ErrProtocol {
				t.Error("unexpected support", version, mode)
			}
		}
		coding := CodingOptions{Mode: "sandbox"}
		if _, err := c.PlanTeamCoding("app", "s", "run", coding, TeamOptions{Mode: "on"}); err != ErrProtocol {
			t.Error("unexpected coding support", version)
		}
		v, err = c.PlanCoding("app", "s", "run", coding)
		if err != nil {
			t.Fatal(err)
		}
		b, err := json.Marshal(v)
		if err != nil || strings.Contains(string(b), `"team"`) || !v.validWorkflows() {
			t.Fatal("legacy coding", string(b), err)
		}
		v, err = c.PlanChat("app", "s", "hello")
		if err != nil {
			t.Fatal(err)
		}
		b, err = json.Marshal(v)
		if err != nil || strings.Contains(string(b), `"team"`) || strings.Contains(string(b), `"tools"`) {
			t.Fatal("legacy chat", string(b), err)
		}
	}
}

func TestRunTeamEventsAndReview(t *testing.T) {
	var posts atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == "GET" && r.URL.Path == "/api/v1/host/capabilities" {
			fmt.Fprintf(w, `{"protocol":1,"version":1,"configured":true,"route_id":"%s","tools":["run_python"],
			"dispatch":{"version":1,"coding":1,"team_work":1,"native_review":1,"inline_review":1,"chat_review":1}}`, digest(nil))
			return
		}
		posts.Add(1)
		var turn Turn
		if r.Method != "POST" || r.URL.Path != "/api/v1/host/turns" || json.NewDecoder(r.Body).Decode(&turn) != nil ||
			turn.Team == nil || turn.Team.Mode != "auto" || turn.Coding == nil || !turn.validWorkflows() ||
			turn.OwnerWindow != 77 || turn.ReviewSurface != "chat" || !turn.InlineReview {
			t.Error("unexpected request", r.URL, turn)
		}
		w.Header().Set("Content-Type", "text/event-stream")
		fmt.Fprint(w, `data: {"type":"message.start"}

data: {"type":"step.start","step_id":"p","tool":"team_plan"}

data: {"type":"step.end","step_id":"p","status":"completed","output":{"mode":"auto","strategy":"coding","members":2,"concurrency":2,"max_calls":8,"max_tokens":8192,"reason":"review","location":"cloud"}}

data: {"type":"step.start","step_id":"a","tool":"subtask","input":{"agent_id":"robin","parent_id":"castorice","task":"inspect","kind":"architect","index":1}}

data: {"type":"step.start","step_id":"b","tool":"subtask","input":{"agent_id":"cyrene","task":"code","kind":"developer","index":2,"after":[1]}}

data: {"type":"step.progress","step_id":"a","progress":0.25}

data: {"type":"step.progress","step_id":"b","review_at":"hub","review_kind":"cloud_inference","review_surface":"chat","review_ref":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}

data: {"type":"step.end","step_id":"a","status":"completed","output":"one","citations":["c1"]}

data: {"type":"step.end","step_id":"b","status":"completed","output":"two"}

data: {"type":"step.start","step_id":"r","tool":"run_python","input":{"code":"print(42)"}}

data: {"type":"step.end","step_id":"r","status":"completed","output":{"status":"ok","stdout":"42"}}

data: {"type":"step.start","step_id":"u","tool":"team_budget"}

data: {"type":"step.end","step_id":"u","status":"completed","output":{"calls":4,"max_calls":8,"output_tokens":807,"max_tokens":8192,"members":2,"concurrency":2,"status":"completed"}}

data: {"type":"usage","requests":4}

data: {"type":"message.end","status":"completed"}

`)
	}))
	defer server.Close()
	client := public(server.URL + "/api/v1/host")
	defer client.Close()
	ctx := t.Context()
	c, err := client.Capabilities(ctx)
	if err != nil || c.Dispatch.TeamWork != 1 {
		t.Fatal(c, err)
	}
	v, err := c.PlanTeamCoding("app", "s", "run", CodingOptions{Mode: "sandbox"}, TeamOptions{Mode: "auto"})
	if err != nil || c.EnableInlineReview(&v, 77) != nil {
		t.Fatal(v, err)
	}
	var got []TeamEvent
	err = client.RunTeam(ctx, v, func(e TeamEvent) error {
		got = append(got, e)
		if e.Type == "step.start" && e.StepID == "b" {
			e.Member.After[0] = 99
		}
		return nil
	})
	if err != nil || len(got) != 15 || posts.Load() != 1 {
		t.Fatal(err, len(got), posts.Load())
	}
	plan, budget := got[2].Plan, got[12].Budget
	if plan == nil || plan.Members != 2 || plan.Location != "cloud" || plan.Strategy != "coding" || plan.MaxCalls != 8 ||
		budget == nil || budget.Calls != 4 || budget.OutputTokens != 807 || budget.MaxTokens != 8192 || budget.Status != "completed" {
		t.Fatal(plan, budget)
	}
	if got[5].Member.Kind != "architect" || got[5].Member.ParentID != "castorice" || *got[5].Progress != 0.25 ||
		got[6].Member.Kind != "developer" || got[6].Member.After[0] != 1 || got[6].ReviewAt != "hub" || got[6].ReviewKind != "cloud_inference" ||
		got[7].Member.AgentID != "robin" || !slices.Equal(got[7].Citations, []string{"c1"}) || got[8].Member.AgentID != "cyrene" ||
		got[9].Source.Code != "print(42)" || got[10].Result.Stdout != "42" || got[13].Type != "usage" || got[14].Status != "completed" {
		t.Fatal(got)
	}
	if client.Decide(ctx, v.ID, got[6].Event, true, "") != ErrProtocol || posts.Load() != 1 {
		t.Fatal("application made a Hub decision")
	}
	stop := errors.New("stop")
	v.ID = NewID()
	err = client.RunTeam(ctx, v, func(TeamEvent) error { return stop })
	if !errors.Is(err, stop) || posts.Load() != 2 {
		t.Fatal(err, posts.Load())
	}
}

func TestTeamFeedResumeAndFailure(t *testing.T) {
	id := NewID()
	path := "/api/v1/host/turns/" + id + "/team"
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != "GET" {
			t.Error("observer sent a mutation", r.Method)
		}
		switch r.URL.Path {
		case path:
			fmt.Fprintf(w, `{"version":1,"request_id":"%s","message_id":"m","leader_id":"castorice","cursor":"cursor.1","status":"running","nodes":[{"id":"a","agent_id":"robin","kind":"tester","parent_id":"m","status":"completed"}]}`, id)
		case path + "/events":
			if r.Header.Get("Last-Event-ID") != "cursor.1" {
				t.Error("lost cursor")
			}
			w.Header().Set("Content-Type", "text/event-stream")
			fmt.Fprintf(w, `data: {"type":"team.task","version":1,"request_id":"%s","cursor":"cursor.2","node":{"id":"b","parent_id":"m","kind":"reviewer","after":[1],"depends_on":["a"],"status":"failed"}}

data: {"type":"team.end","version":1,"request_id":"%s","cursor":"cursor.3","status":"failed"}

`, id, id)
		default:
			t.Error("unexpected endpoint", r.URL)
		}
	}))
	defer server.Close()
	client := public(server.URL + "/api/v1/host")
	defer client.Close()
	snap, err := client.Snapshot(t.Context(), id)
	if err != nil || len(snap.Nodes) != 1 || snap.Nodes[0].Kind != "tester" {
		t.Fatal(snap, err)
	}
	var changes []TeamUpdate
	err = client.Watch(t.Context(), id, snap.Cursor, func(u TeamUpdate) error {
		changes = append(changes, u)
		return nil
	})
	if err != nil || len(changes) != 2 || changes[0].Node == nil || changes[0].Node.Kind != "reviewer" ||
		!slices.Equal(changes[0].Node.Dependencies, []string{snap.Nodes[0].ID}) || changes[1].Status != "failed" {
		t.Fatal(changes, err)
	}
}

func TestTeamOtherReceipts(t *testing.T) {
	failed := Event{Type: "step.end", Tool: "team_budget", Output: json.RawMessage(`{"calls":4,"output_tokens":550,"status":"failed"}`)}.TeamEvent()
	single := Event{Type: "step.end", Tool: "team_plan", Output: json.RawMessage(`{"strategy":"single","mode":"auto","members":0}`)}.TeamEvent()
	skipped := Event{Type: "step.start", Tool: "dependency", Input: json.RawMessage(`{"kind":"read","after":[2]}`)}.TeamEvent()
	if failed.Budget == nil || failed.Budget.Status != "failed" || single.Plan == nil || single.Plan.Strategy != "single" ||
		skipped.Member == nil || skipped.Member.Kind != "read" || !slices.Equal(skipped.Member.After, []int{2}) {
		t.Fatal(failed, single, skipped)
	}
	for _, tool := range []string{"team_plan", "team_budget", "subtask", "unknown"} {
		e := Event{Type: "step.end", Tool: tool, Input: json.RawMessage(`null`), Output: json.RawMessage(`"opaque"`)}.TeamEvent()
		if e.Plan != nil || e.Budget != nil || e.Member != nil || string(e.Output) != `"opaque"` {
			t.Error(e)
		}
	}
}

func TestTeamAnalysisDisconnect(t *testing.T) {
	var posts atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		posts.Add(1)
		var body map[string]json.RawMessage
		if json.NewDecoder(r.Body).Decode(&body) != nil || string(body["tools"]) != "[]" || body["coding"] != nil {
			t.Error(body)
		}
		w.Header().Set("Content-Type", "text/event-stream")
		fmt.Fprintln(w, `data: {"type":"message.start"}`)
	}))
	defer server.Close()
	client := public(server.URL + "/api/v1/host")
	defer client.Close()
	v, err := teamCaps().PlanTeam("app", "s", "analyze", TeamOptions{Mode: "on"})
	if err != nil {
		t.Fatal(err)
	}
	emit := func(TeamEvent) error { return nil }
	if client.RunTeam(t.Context(), Turn{}, emit) != ErrProtocol || client.RunTeam(t.Context(), v, nil) != ErrProtocol {
		t.Fatal("invalid turn or callback")
	}
	if err := client.RunTeam(t.Context(), v, emit); err != io.ErrUnexpectedEOF || posts.Load() != 1 {
		t.Fatal(err, posts.Load())
	}
}
