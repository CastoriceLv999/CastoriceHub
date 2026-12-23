package hub

import "context"

// EnableInlineReview enables all Hub-owned cards, including cloud disclosures.
// Hosts must process subsequent cards even when the step ID is unchanged.
func (cap Capabilities) EnableInlineReview(t *Turn, hwnd uintptr) error {
	if cap.Dispatch.InlineReview != 1 {
		return ErrProtocol
	}
	if err := cap.EnableChatReview(t, hwnd); err != nil {
		return err
	}
	t.InlineReview = true
	return nil
}

// EnableChatReview opts this turn into Hub-owned launch cards. Do this only
// when the host can provide fresh layout and visibility for the entire step.
func (cap Capabilities) EnableChatReview(t *Turn, hwnd uintptr) error {
	if cap.Dispatch.ChatReview != 1 {
		return ErrProtocol
	}
	if err := cap.AttachWindow(t, hwnd); err != nil {
		return err
	}
	t.ReviewSurface = "chat"
	return nil
}

// ReviewRect is in physical pixels relative to the verified HWND client origin.
type ReviewRect struct {
	X      int `json:"x"`
	Y      int `json:"y"`
	Width  int `json:"width"`
	Height int `json:"height"`
}

// ReviewLayout carries no action or permission. Increase Seq even when hiding.
type ReviewLayout struct {
	Seq      uint64      `json:"seq"`
	Visible  bool        `json:"visible"`
	Slot     *ReviewRect `json:"slot,omitempty"`
	Viewport *ReviewRect `json:"viewport,omitempty"`
	Scale    float64     `json:"scale,omitempty"`
	Theme    string      `json:"theme,omitempty"`
}

type ReviewPlacement struct {
	Seq         uint64 `json:"seq"`
	State       string `json:"state"`
	HeightDIP   int    `json:"height_dip"`
	MinWidthDIP int    `json:"min_width_dip"`
	HeartbeatMS int    `json:"heartbeat_ms"`
	ExpiresMS   int    `json:"expires_ms"`
}

// PlaceReview updates an existing card. Post on geometry changes and every
// 250 ms while visible, outside the UI and SSE loops. Hide on conversation change.
func (c *Client) PlaceReview(ctx context.Context, t Turn, e Event, l ReviewLayout) (ReviewPlacement, error) {
	var result ReviewPlacement
	if t.ReviewSurface != "chat" || t.OwnerWindow == 0 || e.Type != "step.progress" ||
		e.ReviewAt != "hub" || e.ReviewSurface != "chat" || !id32.MatchString(e.ReviewRef) ||
		e.StepID == "" || l.Seq == 0 || l.Seq > 1<<53-1 || (l.Visible && (l.Slot == nil || l.Viewport == nil)) {
		return result, ErrProtocol
	}
	body := struct {
		StepID string `json:"step_id"`
		ReviewLayout
	}{e.StepID, l}
	err := c.control(ctx, t.ID, "/reviews/"+e.ReviewRef+"/layout", body, &result)
	if err == nil && (result.Seq != l.Seq || result.HeightDIP <= 0 || result.State == "") {
		return ReviewPlacement{}, ErrProtocol
	}
	return result, err
}
