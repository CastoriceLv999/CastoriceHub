package hub

import (
	"context"
	"encoding/json"
	"slices"
)

// TeamPlan is the Hub's decision for this turn. A single strategy is a valid
// outcome of automatic selection. Members is a plan, not a count of completed contributors.
type TeamPlan struct {
	Mode, Strategy, Reason, Location string
	Members, Concurrency             int
	MaxCalls                         int `json:"max_calls"`
	MaxTokens                        int `json:"max_tokens"`
}

// TeamRevision is an informational update to an existing turn. The initiating
// application should display the reason without resubmitting or approving a task.
type TeamRevision struct {
	Revision int
	Reason   string
}

// TeamBudget reports aggregate spend, limits and the final outcome. On
// adaptive routes, Members counts distinct workers started, Contributors
// counts distinct workers with completed reports, and Revisions counts
// changes of plan. Older Hubs leave the latter two fields at zero.
type TeamBudget struct {
	Status                      string
	Calls, Members, Concurrency int
	Contributors, Revisions     int
	MaxCalls                    int `json:"max_calls"`
	OutputTokens                int `json:"output_tokens"`
	MaxTokens                   int `json:"max_tokens"`
}

// TeamMember describes a subtask or skipped dependency on the original
// stream. ParentID is the leader's actor ID here. In Snapshot and Watch,
// Task.ParentID is the parent message ID. Join both views by step ID.
type TeamMember struct {
	AgentID                             string `json:"agent_id"`
	ParentID                            string `json:"parent_id"`
	Agent, Parent, Kind, Task, Location string
	Index, Attempt                      int
	After                               []int
}

// TeamEvent includes ordinary messages, review notifications and coding
// receipts. For member results use the embedded Event.Output and Summary.
type TeamEvent struct {
	CodingEvent
	Plan      *TeamPlan
	Revision  *TeamRevision
	Budget    *TeamBudget
	Member    *TeamMember
	Progress  *float64
	Citations []string
}

// TeamEvent decodes a single Start event while preserving unknown payloads.
// RunTeam additionally carries member identity across interleaved steps.
func (e Event) TeamEvent() TeamEvent {
	out := TeamEvent{CodingEvent: e.CodingEvent()}
	switch e.Tool {
	case "team_plan":
		var plan TeamPlan
		if e.Type == "step.end" && json.Unmarshal(e.Output, &plan) == nil && plan.Strategy != "" {
			out.Plan = &plan
		}
	case "team_revision":
		var change TeamRevision
		if e.Type == "step.end" && json.Unmarshal(e.Output, &change) == nil && change.Revision > 0 && change.Reason != "" {
			out.Revision = &change
		}
	case "team_budget":
		var budget TeamBudget
		if e.Type == "step.end" && json.Unmarshal(e.Output, &budget) == nil && budget.Status != "" {
			out.Budget = &budget
		}
	case "subtask", "dependency":
		var m TeamMember
		if json.Unmarshal(e.Input, &m) == nil && (m.Task != "" || m.Kind != "" || m.AgentID != "") {
			out.Member = &m
		}
		var step struct {
			Progress  *float64
			Citations []string
		}
		if json.Unmarshal(e.Raw, &step) == nil {
			out.Progress, out.Citations = step.Progress, step.Citations
		}
	}
	return out
}

// RunTeam submits once. The callback receives every event on the initiating
// stream, including Hub-owned review prompts. It never approves an operation.
func (c *Client) RunTeam(ctx context.Context, t Turn, emit func(TeamEvent) error) error {
	if t.Team == nil || emit == nil {
		return ErrProtocol
	}
	members := make(map[string]TeamMember)
	return c.Start(ctx, t, func(e Event) error {
		out := e.TeamEvent()
		if e.StepID != "" {
			if e.Type == "step.start" && out.Member != nil {
				members[e.StepID] = *out.Member
			}
			if m, ok := members[e.StepID]; ok && out.Member == nil {
				out.Member = &m
			}
			if e.Type == "step.end" {
				delete(members, e.StepID)
			}
			if out.Member != nil {
				out.Member.After = slices.Clone(out.Member.After)
			}
		}
		return emit(out)
	})
}
