package hub

// SupportsAdaptiveTeam reports whether this route supports adaptive planning.
// A team_work-only Hub can still accept TeamOptions. No grant is implied.
func (cap Capabilities) SupportsAdaptiveTeam() bool {
	return cap.Dispatch.Version == 1 && cap.Dispatch.TeamWork == 1 && cap.Dispatch.AdaptiveTeam == 1
}

// TeamOptions configures a single turn. Select Mode explicitly. Zero numeric
// fields in the planners and ConfigureTeam request the version 1 defaults.
type TeamOptions struct {
	Version     int    `json:"version"`
	Mode        string `json:"mode"` // on, auto or off
	MaxMembers  int    `json:"max_members"`
	MaxCalls    int    `json:"max_calls"`
	MaxTokens   int    `json:"max_tokens"` // total output tokens across the turn
	Concurrency int    `json:"concurrency"`
}

func (o *TeamOptions) defaults() {
	if o.Version == 0 {
		o.Version = 1
	}
	if o.MaxMembers == 0 {
		o.MaxMembers = 4
	}
	if o.MaxCalls == 0 {
		o.MaxCalls = 8
	}
	if o.MaxTokens == 0 {
		o.MaxTokens = 8192
	}
	if o.Concurrency == 0 {
		o.Concurrency = 2
	}
}

func (t Turn) teamEnabled() bool {
	return t.Team != nil && t.Team.Mode != "off"
}

// Check again at Start in case the caller changed a planned Turn.
func (t Turn) validWorkflows() bool {
	if t.Coding != nil && !t.validCoding() {
		return false
	}
	o := t.Team
	if o == nil {
		return true
	}
	if o.Version != 1 || (o.Mode != "on" && o.Mode != "auto" && o.Mode != "off") ||
		o.MaxMembers < 2 || o.MaxMembers > 4 || o.MaxCalls < 4 || o.MaxCalls > 12 ||
		o.MaxTokens < 2048 || o.MaxTokens > 32768 || o.Concurrency < 1 || o.Concurrency > 2 {
		return false
	}
	return o.Mode == "off" || t.Coding != nil || (t.singleInstruction() && len(t.Tools) == 0)
}

// ConfigureTeam applies the current route's policy to a planned turn. Use
// Mode "off" on an ordinary turn to disable implicit delegation while keeping
// its original tools and context. The turn stays unchanged on error.
func (cap Capabilities) ConfigureTeam(t *Turn, opts TeamOptions) error {
	if t == nil || cap.Dispatch.Version != 1 || cap.Dispatch.TeamWork != 1 || t.Route != cap.RouteID {
		return ErrProtocol
	}
	opts.defaults()
	next := *t
	next.Team = &opts
	if !next.validWorkflows() {
		return ErrProtocol
	}
	t.Team = &opts
	return nil
}

// PlanTeam builds a tool-free analysis turn. Mode "auto" lets the Hub choose
// between single and team analysis, keeping tool dispatch explicit.
func (cap Capabilities) PlanTeam(space, session, prompt string, team TeamOptions) (Turn, error) {
	t, err := cap.PlanChat(space, session, prompt)
	if err != nil {
		return Turn{}, err
	}
	if err := cap.ConfigureTeam(&t, team); err != nil {
		return Turn{}, err
	}
	return t, nil
}

// PlanTeamCoding uses PlanCoding's runner, language and project checks.
func (cap Capabilities) PlanTeamCoding(space, session, prompt string, coding CodingOptions, team TeamOptions) (Turn, error) {
	t, err := cap.PlanCoding(space, session, prompt, coding)
	if err != nil {
		return Turn{}, err
	}
	if err := cap.ConfigureTeam(&t, team); err != nil {
		return Turn{}, err
	}
	return t, nil
}
