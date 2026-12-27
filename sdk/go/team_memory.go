package hub

import "context"

// SupportsEfficientTeam checks the scheduler version on a usable team route.
// TeamOptions stays at version 1. No new permissions are implied.
func (cap Capabilities) SupportsEfficientTeam() bool {
	return cap.SupportsAdaptiveTeam() && cap.Dispatch.EfficientTeam == 1
}

// SupportsTeamMemory reports whether the Hub has per-pairing memory controls.
// Users can still clear data when the current model cannot run a team.
func (cap Capabilities) SupportsTeamMemory() bool {
	return cap.Dispatch.Version == 1 && cap.Dispatch.EfficientTeam == 1
}

// TeamMemoryStatus includes all models paired to this client. Persistent is
// false when controls and statistics are only available in this Hub process.
type TeamMemoryStatus struct {
	Enabled    bool
	Samples    int
	Persistent bool
}

// TeamMemory explicitly requests the status for this authenticated pairing.
func (c *Client) TeamMemory(ctx context.Context) (TeamMemoryStatus, error) {
	return c.teamMemory(ctx, "")
}

// ChangeTeamMemory sends the user's explicit choice once. Disabling suspends
// recording and suggestions. Clearing removes samples and preserves the switch.
func (c *Client) ChangeTeamMemory(ctx context.Context, action string) (TeamMemoryStatus, error) {
	switch action {
	case "enable", "disable", "clear":
		return c.teamMemory(ctx, action)
	default:
		return TeamMemoryStatus{}, ErrProtocol
	}
}

func (c *Client) teamMemory(ctx context.Context, action string) (TeamMemoryStatus, error) {
	if c.token == "" || c.client == "" {
		return TeamMemoryStatus{}, ErrIdentity
	}
	cap, err := c.Capabilities(ctx)
	if err != nil {
		return TeamMemoryStatus{}, err
	}
	if !cap.SupportsTeamMemory() {
		return TeamMemoryStatus{}, ErrProtocol
	}
	var body any
	if action != "" {
		body = map[string]string{"action": action}
	}
	var response struct {
		Enabled, Persistent *bool
		Samples             *int
	}
	if err := c.json(ctx, "/team/memory", body, &response); err != nil {
		return TeamMemoryStatus{}, err
	}
	if response.Enabled == nil || response.Persistent == nil || response.Samples == nil || *response.Samples < 0 ||
		action == "enable" && !*response.Enabled || action == "disable" && *response.Enabled || action == "clear" && *response.Samples != 0 {
		return TeamMemoryStatus{}, ErrProtocol
	}
	return TeamMemoryStatus{Enabled: *response.Enabled, Persistent: *response.Persistent, Samples: *response.Samples}, nil
}
