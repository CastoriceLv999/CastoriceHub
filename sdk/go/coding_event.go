package hub

import (
	"encoding/json"
	"strings"
)

// CodingInput is the source or project request attached to a step. The Hub
// may supply the full input only at step.end.
type CodingInput struct {
	Code, Language, CWD  string
	TimeoutSeconds       int `json:"timeout_seconds"`
	Action, Path, Query  string
	Start, Column, Limit int
	Staged               bool
	Changes              []struct{ Path, SHA256, Content string }
}

// CodingOutput is the final receipt for one attempt. ExitCode is nil when
// no process exit was reported. A project operation has its own Action.
type CodingOutput struct {
	Status, Mode, Language, CWD string
	Stdout, Stderr, Result      string
	ExitCode                    *int   `json:"exit_code"`
	DurationMS                  int    `json:"duration_ms"`
	ValidationError             string `json:"validation_error"`

	Action, Path, Content, SHA256, Diff string
	Start, Column                       int
	NextStart                           int `json:"next_start"`
	NextColumn                          int `json:"next_column"`
	TotalLines                          int `json:"total_lines"`
	Truncated, Staged                   bool
	UndoAvailable                       bool `json:"undo_available"`
	Entries                             []struct {
		Path, Kind string
		Size       int64
	}
	Matches []struct {
		Path, Text string
		Line       int
	}
	Changes []struct{ Path, Status string }
	Files   []struct{ Path, SHA256, Operation string }
}

// CodingEvent preserves Event and Raw, including any Hub-owned review.
// Stream and Chunk are live display hints. Replace them with the final
// Stdout and Stderr for that StepID to avoid duplicating output.
type CodingEvent struct {
	Event
	Source        *CodingInput
	Result        *CodingOutput
	Stream, Chunk string
}

func projectTool(name string) bool {
	return name == "code_project_read" || name == "code_project_patch" || name == "code_project_undo"
}

// CodingEvent also works on ordinary Start streams. Unrelated events and
// unrecognized payloads remain available through the embedded Event.
func (e Event) CodingEvent() CodingEvent {
	out := CodingEvent{Event: e}
	runner := e.Tool == "run_python" || e.Tool == "run_host_code"
	if !runner && !projectTool(e.Tool) {
		return out
	}
	if e.Type == "step.progress" && runner && e.ReviewAt == "" {
		name, chunk, ok := strings.Cut(e.Detail, " \u00b7 ")
		if ok && (name == "stdout" || name == "stderr") {
			out.Stream, out.Chunk = name, chunk
		}
	}
	if e.Type == "step.start" || e.Type == "step.end" {
		var in *CodingInput
		if json.Unmarshal(e.Input, &in) == nil {
			out.Source = in
		}
	}
	if e.Type == "step.end" {
		var receipt CodingOutput
		if json.Unmarshal(e.Output, &receipt) == nil &&
			((runner && receipt.Status != "") || (!runner && receipt.Action != "")) {
			out.Result = &receipt
		}
	}
	return out
}
