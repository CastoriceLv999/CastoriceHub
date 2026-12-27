package hub

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"runtime"
	"slices"
	"strings"
	"sync/atomic"
	"testing"
)

func codingCaps() Capabilities {
	c := Capabilities{Configured: true, RouteID: digest(nil), Tools: []string{"run_python", "run_host_code", "list_folder", "read_file", "web_search"}}
	c.Dispatch.Version, c.Dispatch.Coding = 1, 1
	c.Dispatch.Auto = slices.Clone(c.Tools)
	c.Dispatch.Languages = []CodingLanguage{
		{Name: "go", Installed: true, State: "approval_required"},
		{Name: "cpp", Installed: false, State: "missing"},
		{Name: "rust", Installed: true, State: "blocked"},
	}
	return c
}

func TestPlanCoding(t *testing.T) {
	c := codingCaps()
	sandbox := CodingOptions{Mode: "sandbox"}
	turn, err := c.PlanCoding("app", "s", "calculate", sandbox)
	if err != nil || !turn.validCoding() || turn.Route != c.RouteID || turn.Tools[0] != "run_python" {
		t.Fatal(turn, err)
	}
	b, err := json.Marshal(turn)
	if err != nil || !strings.Contains(string(b), `"coding":{"version":1,"mode":"sandbox","language":"python","max_repairs":2}`) {
		t.Fatal(string(b), err)
	}
	zero := 0
	host := CodingOptions{Mode: "host", Language: "go", MaxRepairs: &zero}
	turn, err = c.PlanCoding("app", "s", "run", host)
	zero = 2
	if err != nil || !turn.validCoding() || turn.Tools[0] != "run_host_code" || *turn.Coding.MaxRepairs != 0 {
		t.Fatal(turn, err)
	}
	tooMany, negative := 3, -1
	for _, bad := range []CodingOptions{
		{}, {Mode: "auto"}, {Version: 2, Mode: "sandbox"}, {Mode: "sandbox", Language: "go"},
		{Mode: "sandbox", MaxRepairs: &tooMany}, {Mode: "sandbox", MaxRepairs: &negative},
		{Mode: "sandbox", ProjectRoot: "."}, {Mode: "host", Language: "go", ProjectRoot: "."},
		{Mode: "host"}, {Mode: "host", Language: "cpp"}, {Mode: "host", Language: "rust"},
		{Mode: "host", Language: "unknown"}, {Mode: "project", Language: "go"},
	} {
		if _, err := c.PlanCoding("app", "s", "run", bad); err == nil {
			t.Errorf("accepted %+v", bad)
		}
	}
	for _, v := range []int{0, 2} {
		c.Dispatch.Coding = v
		if _, err := c.PlanCoding("app", "s", "run", sandbox); err == nil {
			t.Error("unsupported coding protocol", v)
		}
	}
	c.Dispatch.Coding = 1
	common, err := c.PlanCommon("app", "s", "run")
	b, _ = json.Marshal(common)
	if err != nil || !slices.Equal(common.Tools, []string{"web_search"}) || strings.Contains(string(b), `"coding"`) {
		t.Fatal(string(b), err)
	}
	c.Tools = nil
	for _, opts := range []CodingOptions{sandbox, host} {
		if _, err := c.PlanCoding("app", "s", "run", opts); err == nil {
			t.Error("accepted revoked runner", opts.Mode)
		}
	}
}

func TestCodingProjectScope(t *testing.T) {
	c := codingCaps()
	opts := CodingOptions{Mode: "project", Language: "go"}
	for _, path := range []string{"", ".", `C:\`, `\\server\share\src`, `\\?\C:\src`, `C:\repo\..\other`} {
		opts.ProjectRoot = path
		if _, err := c.PlanCoding("app", "s", "inspect", opts); err == nil {
			t.Errorf("accepted %q", path)
		}
	}
	if runtime.GOOS != "windows" {
		return
	}
	root := t.TempDir()
	opts.ProjectRoot = root
	turn, err := c.PlanCoding("app", "s", "inspect", opts)
	if err != nil || !turn.validCoding() || !slices.Equal(turn.Tools, []string{"run_host_code"}) || turn.Coding.ProjectRoot != root {
		t.Fatal(turn, err)
	}
	for _, tools := range [][]string{{"run_host_code", "list_folder"}, {"run_host_code", "read_file"}, {"read_file", "list_folder"}} {
		partial := c
		partial.Tools = tools
		if _, err := partial.PlanCoding("app", "s", "inspect", opts); err == nil {
			t.Error("incomplete grants", tools)
		}
	}
	opts.ProjectRoot = filepath.Join(root, "missing")
	if _, err := c.PlanCoding("app", "s", "inspect", opts); err == nil {
		t.Error("accepted missing directory")
	}
}

func TestCodingRejectsMixedScopesBeforePOST(t *testing.T) {
	client := &Client{} // Any attempt to send would fail with ErrIdentity.
	for _, change := range []func(*Turn){
		func(v *Turn) { v.Dispatch = "auto" },
		func(v *Turn) { v.Tools = []string{"run_host_code"} },
		func(v *Turn) { v.Tools = append(v.Tools, "read_file") },
		func(v *Turn) { v.Messages = append(v.Messages, Message{"user", "again"}) },
		func(v *Turn) { v.Messages[0].Role = "assistant" },
		func(v *Turn) { v.Messages[0].Content = " " },
		func(v *Turn) { v.Context = []Excerpt{{Text: "document"}} },
		func(v *Turn) { v.Host = &Binding{} },
		func(v *Turn) { v.HistoryBudget = 4096 },
		func(v *Turn) { v.HistoryRounds = 3 },
		func(v *Turn) { v.Proposals = true },
		func(v *Turn) { v.BiliProposal = true },
		func(v *Turn) { v.RequestAccess = true },
		func(v *Turn) { v.MediaTools = []string{"request_song"} },
		func(v *Turn) { v.LoginID = "login" },
		func(v *Turn) { *v.Coding.MaxRepairs = 3 },
	} {
		turn, err := codingCaps().PlanCoding("app", "s", "run", CodingOptions{Mode: "sandbox"})
		if err != nil {
			t.Fatal(err)
		}
		change(&turn)
		if err := client.Start(t.Context(), turn, func(Event) error { return nil }); err != ErrProtocol {
			t.Fatal("mixed scope", turn, err)
		}
	}
	for _, tool := range []string{"code_project_read", "code_project_patch", "code_project_undo"} {
		ev := Event{Type: "approval.required", ApprovalID: "approval", Tool: tool}
		if client.Decide(t.Context(), NewID(), ev, true, "") != ErrProtocol {
			t.Error("accepted client decision for", tool)
		}
	}
}

func TestRunCodingReviewProgressAndRepair(t *testing.T) {
	var posts atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == "GET" && r.URL.Path == "/api/v1/host/capabilities" {
			w.Header().Set("Content-Type", "application/json")
			fmt.Fprintf(w, `{"protocol":1,"version":1,"route_id":"%s","configured":true,"tools":["run_host_code"],
			"dispatch":{"version":1,"coding":1,"native_review":1,"chat_review":1,
			"languages":[{"name":"go","installed":true,"state":"approval_required","reason":""}]}}`, digest(nil))
			return
		}
		posts.Add(1)
		var body Turn
		if r.Method != "POST" || r.URL.Path != "/api/v1/host/turns" || json.NewDecoder(r.Body).Decode(&body) != nil ||
			body.Coding == nil || !body.validCoding() || body.OwnerWindow != 55 || body.ReviewSurface != "chat" {
			t.Error(r.URL, body)
		}
		w.Header().Set("Content-Type", "text/event-stream")
		fmt.Fprint(w, `data: {"type":"message.start"}

data: {"type":"step.start","step_id":"a","tool":"run_host_code","input":{"language":"go","code":"bad"}}

data: {"type":"step.progress","step_id":"a","detail":"confirm","review_at":"hub","review_surface":"chat","review_ref":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}

data: {"type":"step.progress","step_id":"a","detail":"stderr \u00b7 syntax error\n"}

data: {"type":"step.end","step_id":"a","status":"failed","output":{"status":"error","stderr":"syntax error\n","exit_code":1}}

data: {"type":"step.start","step_id":"b","tool":"run_host_code"}

data: {"type":"step.progress","step_id":"b","detail":"stdout \u00b7  42\n"}

data: {"type":"step.end","step_id":"b","status":"completed","input":{"code":"fixed"},"output":{"status":"ok","stdout":" 42\n","exit_code":0,"duration_ms":9}}

data: {"type":"text.delta","text":"done"}

data: {"type":"message.end","status":"completed"}

`)
	}))
	defer server.Close()
	client := public(server.URL + "/api/v1/host")
	defer client.Close()
	ctx := t.Context()
	c, err := client.Capabilities(ctx)
	if err != nil {
		t.Fatal(err)
	}
	turn, err := c.PlanCoding("app", "s", "run", CodingOptions{Mode: "host", Language: "go"})
	if err != nil || c.EnableChatReview(&turn, 55) != nil {
		t.Fatal(turn, err)
	}
	var got []CodingEvent
	err = client.RunCoding(ctx, turn, func(e CodingEvent) error {
		got = append(got, e)
		return nil
	})
	if err != nil || len(got) != 10 || posts.Load() != 1 {
		t.Fatal(err, len(got), posts.Load())
	}
	if got[1].Source.Code != "bad" || got[2].ReviewAt != "hub" || got[2].ReviewRef == "" || got[2].Stream != "" ||
		got[3].Stream != "stderr" || got[3].Chunk != "syntax error\n" || got[3].Tool != "run_host_code" ||
		strings.Contains(string(got[3].Raw), "run_host_code") || got[4].Result.Status != "error" || *got[4].Result.ExitCode != 1 ||
		got[6].Stream != "stdout" || got[6].Chunk != " 42\n" || got[7].Source.Code != "fixed" ||
		got[7].Result.Stdout != " 42\n" || *got[7].Result.ExitCode != 0 || got[7].Result.DurationMS != 9 ||
		got[8].Text != "done" || got[9].Status != "completed" {
		t.Fatal(got)
	}
	stop := errors.New("stop")
	turn.ID = NewID()
	err = client.RunCoding(ctx, turn, func(CodingEvent) error { return stop })
	if !errors.Is(err, stop) || posts.Load() != 2 {
		t.Fatal(err, posts.Load())
	}
}

func TestCodingReceipts(t *testing.T) {
	for _, ev := range []Event{
		{Type: "step.end", Tool: "run_python", Status: "declined", Output: json.RawMessage(`null`)},
		{Type: "step.end", Tool: "run_python", Output: json.RawMessage(`{"status":"ok","exit_code":"invalid"}`)},
		{Type: "step.end", Tool: "other", Output: json.RawMessage(`{"status":"ok"}`)},
		{Type: "step.progress", Tool: "run_host_code", ReviewAt: "hub", Detail: "stdout \u00b7 review"},
		{Type: "step.progress", Tool: "code_project_read", Detail: "stderr \u00b7 project"},
	} {
		if e := ev.CodingEvent(); e.Result != nil || e.Stream != "" {
			t.Fatal(e)
		}
	}
	patch := Event{Type: "step.end", Tool: "code_project_patch",
		Input:  json.RawMessage(`{"changes":[{"path":"main.go","content":"package main","sha256":"new"}]}`),
		Output: json.RawMessage(`{"action":"patch","files":[{"path":"main.go","operation":"create"}],"undo_available":true}`)}.CodingEvent()
	if patch.Source.Changes[0].SHA256 != "new" || patch.Result.Files[0].Operation != "create" ||
		!patch.Result.UndoAvailable || patch.Result.ExitCode != nil {
		t.Fatal(patch)
	}
}

func TestCodingProjectReadAndUndo(t *testing.T) {
	read := Event{Type: "step.end", Tool: "code_project_read", Output: json.RawMessage(
		`{"action":"read","path":"main.go","content":"package main","start":1,"column":1,"next_start":1,"next_column":13,"total_lines":8,"truncated":true}`)}.CodingEvent()
	if read.Result == nil || !read.Result.Truncated || read.Result.TotalLines != 8 ||
		read.Result.NextStart != 1 || read.Result.NextColumn != 13 || read.Result.Content != "package main" {
		t.Fatal(read)
	}
	undo := Event{Type: "step.end", Tool: "code_project_undo", Output: json.RawMessage(
		`{"action":"undo","files":[{"path":"main.go","operation":"delete","sha256":""}],"undo_available":false}`)}.CodingEvent()
	if undo.Result == nil || undo.Result.Action != "undo" || undo.Result.Files[0].Operation != "delete" || undo.Result.UndoAvailable {
		t.Fatal(undo)
	}
}

func TestCodingNoResubmitOnDisconnect(t *testing.T) {
	var posts atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		posts.Add(1)
		w.Header().Set("Content-Type", "text/event-stream")
		fmt.Fprintln(w, `data: {"type":"message.start"}`)
	}))
	defer server.Close()
	client := public(server.URL + "/api/v1/host")
	defer client.Close()
	turn, err := codingCaps().PlanCoding("app", "s", "calculate", CodingOptions{Mode: "sandbox"})
	if err != nil {
		t.Fatal(err)
	}
	emit := func(CodingEvent) error { return nil }
	if client.RunCoding(t.Context(), Turn{}, emit) != ErrProtocol || client.RunCoding(t.Context(), turn, nil) != ErrProtocol {
		t.Fatal("accepted invalid turn or callback")
	}
	if err := client.RunCoding(t.Context(), turn, emit); err != io.ErrUnexpectedEOF || posts.Load() != 1 {
		t.Fatal(err, posts.Load())
	}
}
