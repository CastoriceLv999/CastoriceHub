package hub

import (
	"encoding/json"
	"slices"
)

// CommonGrants returns a new slice. These are requests for the owner's approval.
func CommonGrants() []string {
	return []string{"search_apps", "launch_app", "web_search", "web_extract", "open_url"}
}

// CommonTools never adds code execution, file access, MCP or tools outside the
// current server's per-turn allow list. Older servers may omit common_tools.
func (cap Capabilities) CommonTools() []string {
	names := make([]string, 0, 5)
	for _, name := range CommonGrants() {
		if slices.Contains(cap.Tools, name) && slices.Contains(cap.Dispatch.Auto, name) &&
			(cap.Dispatch.Common == nil || slices.Contains(cap.Dispatch.Common, name)) {
			names = append(names, name)
		}
	}
	return names
}

// AttachWindow identifies the visible top-level window which submitted this
// request. The Hub verifies ownership against its local socket peer. Call this
// before Start or RunHost. No permission or decision travels in the handle.
func (cap Capabilities) AttachWindow(t *Turn, hwnd uintptr) error {
	if t == nil || cap.Dispatch.NativeReview != 1 || cap.Dispatch.Version != 1 || t.Route != cap.RouteID ||
		hwnd == 0 || uint64(hwnd) > 1<<53-1 {
		return ErrProtocol
	}
	t.OwnerWindow = uint64(hwnd)
	return nil
}

// PlanCommon is for a plain-text tool-enabled turn. For document questions
// use Plan with an explicit, document-safe subset. PlanChat always omits tools.
func (cap Capabilities) PlanCommon(space, session, prompt string) (Turn, error) {
	t, err := cap.Plan(space, session, prompt, "auto", cap.CommonTools()...)
	if err == nil && len(t.Tools) == 0 {
		// An omitted scope permits a Hub-owned confirmation for a specific
		// missing app launch on supported Windows versions. Use PlanChat
		// for a strictly conversational turn.
		t.explainMissing = cap.Dispatch.Common != nil && len(cap.Dispatch.Common) == 0
	}
	return t, err
}

func (cap Capabilities) PlanChat(space, session, prompt string) (Turn, error) {
	return cap.Plan(space, session, prompt, "explicit")
}

// MarshalJSON preserves the difference between no tools and an unspecified
// automatic scope for existing callers of Plan("auto") with no tools.
// Active team analysis also requires an explicit empty array.
func (t Turn) MarshalJSON() ([]byte, error) {
	type wire Turn
	if len(t.Tools) == 0 && (t.teamEnabled() || (t.Dispatch == "auto" && !t.explainMissing)) {
		return json.Marshal(struct {
			wire
			Tools []string `json:"tools"`
		}{wire(t), []string{}})
	}
	return json.Marshal(wire(t))
}

type AccessNotice struct {
	Reason string   `json:"reason"`
	Tools  []string `json:"tools"`
	Page   string   `json:"page"`
}

// AccessNotice contains no authority. Only the owner settings UI can save grants.
func (e Event) AccessNotice() (AccessNotice, bool) {
	var n AccessNotice
	if e.Type != "step.end" || e.Tool != "tool_access" || json.Unmarshal(e.Output, &n) != nil ||
		n.Page != "#settings/clients" || len(n.Tools) == 0 || len(n.Tools) > 32 {
		return AccessNotice{}, false
	}
	switch n.Reason {
	case "permission_required", "unavailable", "not_selected":
	default:
		return AccessNotice{}, false
	}
	for _, name := range n.Tools {
		if !identifier.MatchString(name) {
			return AccessNotice{}, false
		}
	}
	return n, true
}
