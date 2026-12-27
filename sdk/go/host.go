package hub

import (
	"context"
	"encoding/json"
	"slices"
	"strings"
)

type Binding struct {
	Agreement string `json:"agreement_id"`
	Instance  string `json:"instance_id"`
	Scope     string `json:"scope_id"`
	Revision  int64  `json:"revision"`
}
type Scope struct {
	ID       string
	Revision int64
}
type Host struct {
	Player   *VideoPlayer
	Browser  string
	Current  func() Scope
	Handlers map[string]func(context.Context, Scope, json.RawMessage) (any, error)
	// Review must wait for the user's decision. No callback means decline.
	Review func(context.Context, Event) bool
}

func (c *Client) Negotiate(ctx context.Context, t *Turn, h Host) error {
	if t == nil || t.Coding != nil || t.teamEnabled() || h.Current == nil || len(h.Handlers) == 0 {
		return ErrProtocol
	}
	scope := h.Current()
	var names []string
	for name, f := range h.Handlers {
		if f == nil {
			return ErrProtocol
		}
		names = append(names, name)
	}
	slices.Sort(names)
	browser := h.Browser
	if browser == "" {
		browser = "none"
	}
	body := map[string]any{"versions": []int{1}, "client_id": c.client, "instance_id": c.instance, "request_id": t.ID, "route_id": t.Route, "space_id": t.Space, "session_id": t.Session, "scope_id": scope.ID, "revision": scope.Revision, "browser": browser, "capabilities": names}
	if h.Player != nil {
		body["player"] = h.Player
	}
	var data struct {
		Version  int
		Request  string `json:"request_id"`
		Route    string `json:"route_id"`
		Host     *Binding
		Accepted []string
		Rejected map[string]string
	}
	if e := c.json(ctx, "/negotiate", body, &data); e != nil {
		return e
	}
	slices.Sort(data.Accepted)
	b := data.Host
	if data.Version != 1 || data.Request != t.ID || data.Route != t.Route || len(data.Rejected) != 0 || !slices.Equal(names, data.Accepted) || b == nil || b.Scope != scope.ID || b.Revision != scope.Revision || b.Instance != c.instance || h.Current() != scope {
		return ErrIdentity
	}
	t.Host = b
	return nil
}

// RunHost handles negotiated calls on the original stream. Handlers are responsible
// for UI-thread dispatch, schema validation and rechecking the live target at use.
func (c *Client) RunHost(ctx context.Context, t Turn, h Host, observe func(Event)) error {
	if t.Host == nil || t.Host.Instance != c.instance || h.Current == nil {
		return ErrIdentity
	}
	binding := *t.Host
	scope := Scope{binding.Scope, binding.Revision}
	if h.Current() != scope {
		return ErrIdentity
	}
	approvals := map[string]string{}
	seen := map[string]bool{}
	return c.Start(ctx, t, func(ev Event) error {
		if observe != nil {
			observe(ev)
		}
		switch ev.Type {
		case "approval.required":
			yes := h.Review != nil && h.Current() == scope && h.Review(ctx, ev) && h.Current() == scope
			if err := c.Decide(ctx, t.ID, ev, yes, ""); err != nil {
				return err
			}
			if yes {
				approvals[ev.StepID] = ev.Tool
			}
		case "host.call":
			handler := h.Handlers[ev.Capability]
			if ev.Version != 1 || ev.RequestID != t.ID || ev.Binding != binding || handler == nil || h.Current() != scope || seen[ev.CallID] || !id32.MatchString(ev.CallID) || approvals[ev.StepID] != "host_"+strings.ReplaceAll(ev.Capability, ".", "_") {
				return ErrIdentity
			}
			delete(approvals, ev.StepID)
			seen[ev.CallID] = true
			path := "/calls/" + ev.CallID
			var claim struct {
				Permit, Capability string
				Arguments          json.RawMessage
			}
			if e := c.control(ctx, t.ID, path+"/claim", binding, &claim); e != nil {
				return e
			}
			status := "unavailable"
			var output any = struct{}{}
			if claim.Capability == ev.Capability && h.Current() == scope {
				value, e := handler(ctx, scope, claim.Arguments)
				if e == nil && value != nil {
					output = value
					status = "completed"
				} else {
					status = "unknown"
				}
			}
			receipt := struct {
				Binding
				Permit string `json:"permit"`
				Status string `json:"status"`
				Output any    `json:"output"`
			}{binding, claim.Permit, status, output}
			return c.control(ctx, t.ID, path+"/result", receipt, nil)
		}
		return nil
	})
}
