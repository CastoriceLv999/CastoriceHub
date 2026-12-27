package hub

import (
	"bufio"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"mime"
	"regexp"
	"slices"
	"strings"
	"time"
)

type Capabilities struct {
	Protocol, Version    int
	RouteID              string `json:"route_id"`
	Tools                []string
	Provider, Model      string
	Configured, Loopback bool
	Execution            struct {
		Mode, Strategy, Inference, Destination, Reason string
		Offline                                        bool
		ApprovalRequired                               bool `json:"approval_required"`
	}
	Dispatch struct {
		Version        int
		Auto           []string         `json:"auto_tools"`
		Common         []string         `json:"common_tools"`
		CommonDefaults bool             `json:"common_defaults"`
		NativeReview   int              `json:"native_review"`
		InlineReview   int              `json:"inline_review"`
		Proposals      int              `json:"proposals"`
		BiliProposal   int              `json:"bili_proposal"`
		MediaTools     []string         `json:"media_tools"`
		RequestAccess  int              `json:"request_access"`
		SessionReview  int              `json:"session_review"`
		ChatReview     int              `json:"chat_review"`
		Coding         int              `json:"coding"`
		TeamWork       int              `json:"team_work"`
		AdaptiveTeam   int              `json:"adaptive_team"`
		EfficientTeam  int              `json:"efficient_team"`
		Languages      []CodingLanguage `json:"languages"`
		IntentCatalog  json.RawMessage  `json:"intent_catalog"`
	}
	ToolInfo map[string]json.RawMessage `json:"tool_info"`
	Service  struct{ Version int }      `json:"service_protocol"`
	Host     json.RawMessage            `json:"host_protocol"`
	Team     struct{ Version int }      `json:"team_protocol"`
}

func (c *Client) Capabilities(ctx context.Context) (Capabilities, error) {
	var v Capabilities
	e := c.json(ctx, "/capabilities", nil, &v)
	if e == nil && (v.Protocol != 1 || v.Version != 1 || !digestID.MatchString(v.RouteID)) {
		e = ErrProtocol
	}
	return v, e
}

type Review struct {
	RequestID string `json:"request_id"`
	StepID    string `json:"step_id"`
	Tool      string
}
type Service struct {
	ConfigGlass                  bool `json:"config_glass"`
	ConfigurationVersion         int  `json:"configuration_version"`
	Version                      int
	HubID                        string `json:"hub_id"`
	ClientID                     string `json:"client_id"`
	Provider, Model, Mode        string
	Configured, Offline, Managed bool
	Reviews                      []Review
	Pages                        map[string]string
}

func (c *Client) Service(ctx context.Context) (Service, error) {
	var s Service
	err := c.json(ctx, "/service", nil, &s)
	if err == nil && (s.Version != 1 || s.ClientID != c.client) {
		err = ErrProtocol
	}
	return s, err
}

// Only construct settings links on the pinned local origin.
func (c *Client) SettingsURL(page string) (string, error) {
	if !regexp.MustCompile("^(clients|models|connections|mcp|team)$").MatchString(page) {
		return "", ErrProtocol
	}
	return strings.TrimSuffix(c.root, "api/v1/host") + "#settings/" + page, nil
}
func (c *Client) Suggest(ctx context.Context, mode, provider string) (string, error) {
	v := map[string]string{"mode": mode}
	if provider != "" {
		v["provider"] = provider
	}
	var result struct{ Page string }
	if err := c.json(ctx, "/service/setup", v, &result); err != nil {
		return "", err
	}
	if !regexp.MustCompile("^#settings/models/[0-9a-f]{32}$").MatchString(result.Page) {
		return "", ErrProtocol
	}
	return strings.TrimSuffix(c.root, "api/v1/host") + result.Page, nil
}

type Lease struct {
	ID       string `json:"lease_id"`
	Instance string `json:"instance_id"`
	RenewIn  int    `json:"renew_in"`
	Expires  int    `json:"expires_in"`
}

func (c *Client) lease(ctx context.Context, action string, l Lease) (Lease, error) {
	payload := map[string]string{"instance_id": c.instance}
	if action != "acquire" {
		if l.Instance != c.instance || !id32.MatchString(l.ID) {
			return Lease{}, ErrIdentity
		}
		payload["lease_id"] = l.ID
	}
	var next Lease
	e := c.json(ctx, "/service/leases/"+action, payload, &next)
	if e == nil && action != "release" && (next.Instance != c.instance || !id32.MatchString(next.ID) || next.RenewIn < 1 || next.RenewIn >= next.Expires) {
		e = ErrProtocol
	}
	return next, e
}
func (c *Client) Acquire(ctx context.Context) (Lease, error)        { return c.lease(ctx, "acquire", Lease{}) }
func (c *Client) Renew(ctx context.Context, l Lease) (Lease, error) { return c.lease(ctx, "renew", l) }
func (c *Client) Release(ctx context.Context, l Lease) error {
	_, e := c.lease(ctx, "release", l)
	return e
}

// Maintain blocks until cancellation or failed renewal. It releases only this client instance.
func (c *Client) Maintain(ctx context.Context, ready func()) error {
	l, e := c.Acquire(ctx)
	if e != nil {
		return e
	}
	defer func() {
		closing, cancel := context.WithTimeout(context.Background(), 3*time.Second)
		defer cancel()
		_ = c.Release(closing, l)
	}()
	if ready != nil {
		ready()
	}
	for {
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-time.After(time.Duration(l.RenewIn) * time.Second):
		}
		next, e := c.Renew(ctx, l)
		if IsStatus(e, 409) {
			next, e = c.Acquire(ctx)
		}
		if e != nil {
			return e
		}
		l = next
	}
}

type Message struct {
	Role    string `json:"role"`
	Content string `json:"content"`
}
type Excerpt struct {
	ID    string `json:"id"`
	Title string `json:"title"`
	Text  string `json:"text"`
	Page  int    `json:"page,omitempty"`
}
type Turn struct {
	RequestAccess  bool     `json:"request_access,omitempty"`
	Proposals      bool     `json:"proposals,omitempty"`
	BiliProposal   bool     `json:"bili_proposal,omitempty"`
	MediaTools     []string `json:"media_tools,omitempty"`
	HistoryBudget  int      `json:"history_budget,omitempty"`
	HistoryRounds  int      `json:"history_rounds,omitempty"`
	LoginID        string   `json:"login_id,omitempty"`
	InlineReview   bool     `json:"inline_review,omitempty"`
	OwnerWindow    uint64   `json:"owner_window,omitempty"`
	ReviewSurface  string   `json:"review_surface,omitempty"`
	explainMissing bool
	ID             string         `json:"request_id"`
	Route          string         `json:"route_id"`
	Space          string         `json:"space_id"`
	Session        string         `json:"session_id"`
	Dispatch       string         `json:"dispatch,omitempty"`
	Tools          []string       `json:"tools,omitempty"`
	Messages       []Message      `json:"messages"`
	Context        []Excerpt      `json:"context,omitempty"`
	Thinking       bool           `json:"thinking"`
	Language       string         `json:"lang"`
	Host           *Binding       `json:"host,omitempty"`
	Coding         *CodingOptions `json:"coding,omitempty"`
	Team           *TeamOptions   `json:"team,omitempty"`
}

func (cap Capabilities) Plan(space, session, prompt, dispatch string, tools ...string) (Turn, error) {
	allowed := cap.Tools
	switch dispatch {
	case "auto":
		if cap.Dispatch.Version != 1 {
			return Turn{}, ErrProtocol
		}
		allowed = cap.Dispatch.Auto
	case "explicit":
	default:
		return Turn{}, ErrProtocol
	}
	for i, name := range tools {
		if !slices.Contains(allowed, name) || slices.Contains(tools[:i], name) {
			return Turn{}, errors.New("unavailable or repeated tool")
		}
	}
	if !cap.Configured || !identifier.MatchString(space) || !identifier.MatchString(session) || strings.TrimSpace(prompt) == "" {
		return Turn{}, ErrProtocol
	}
	return Turn{ID: NewID(), Route: cap.RouteID, Space: space, Session: session, Dispatch: dispatch, Tools: tools, Messages: []Message{{"user", prompt}}, Language: "zh-CN"}, nil
}

type Event struct {
	Type, Tool, Status, Text, Label, Detail, Summary, Code, Message, Capability string
	Version                                                                     int
	StepID                                                                      string `json:"step_id"`
	RequestID                                                                   string `json:"request_id"`
	ApprovalID                                                                  string `json:"approval_id"`
	CallID                                                                      string `json:"call_id"`
	ReviewAt                                                                    string `json:"review_at"`
	ReviewSurface                                                               string `json:"review_surface"`
	ReviewKind                                                                  string `json:"review_kind"`
	ReviewRef                                                                   string `json:"review_ref"`
	ReviewHeightDIP                                                             int    `json:"review_height_dip"`
	Arguments                                                                   string `json:"arguments_summary"`
	Input, Output                                                               json.RawMessage
	Choices                                                                     []string
	Binding                                                                     Binding
	Raw                                                                         json.RawMessage `json:"-"`
}

func (c *Client) stream(ctx context.Context, path string, body any, cursor string, emit func(Event) error) error {
	if emit == nil {
		return ErrProtocol
	}
	res, e := c.call(ctx, path, body, "text/event-stream", cursor)
	if e != nil {
		return e
	}
	defer res.Body.Close()
	kind, _, _ := mime.ParseMediaType(res.Header.Get("Content-Type"))
	if kind != "text/event-stream" {
		return ErrProtocol
	}
	steps := make(map[string]string)
	scanner := bufio.NewScanner(res.Body)
	scanner.Buffer(make([]byte, 16384), 4<<20)
	for scanner.Scan() {
		val, ok := strings.CutPrefix(scanner.Text(), "data:")
		if !ok {
			continue
		}
		var event Event
		if json.Unmarshal([]byte(val), &event) != nil || event.Type == "" {
			return ErrProtocol
		}
		// Progress and end carry only step_id. Attach the tool name from
		// the matching start for SDK consumers, keeping Raw unchanged.
		if event.StepID != "" {
			switch event.Type {
			case "step.start":
				steps[event.StepID] = event.Tool
			case "step.progress", "step.end":
				event.Tool = steps[event.StepID]
				if event.Type == "step.end" {
					delete(steps, event.StepID)
				}
			}
		}
		event.Raw = json.RawMessage(val)
		if e = emit(event); e != nil {
			return e
		}
		if body != nil && event.Type == "message.end" {
			return nil
		}
		if body == nil && (event.Type == "team.end" || (event.Type == "team.snapshot" && event.Status != "running")) {
			return nil
		}
	}
	if e = scanner.Err(); e != nil {
		return e
	}
	return io.ErrUnexpectedEOF
}

// Start submits exactly once. Persist t.ID before this call. Recover on interruption.
func (c *Client) Start(ctx context.Context, t Turn, emit func(Event) error) error {
	if !requestID.MatchString(t.ID) || !digestID.MatchString(t.Route) {
		return ErrProtocol
	}
	if !t.validWorkflows() {
		return ErrProtocol
	}
	return c.stream(ctx, "/turns", t, "", emit)
}
func (c *Client) control(ctx context.Context, id, path string, body, out any) error {
	if !requestID.MatchString(id) {
		return ErrProtocol
	}
	return c.json(ctx, "/turns/"+id+path, body, out)
}
func (c *Client) Recover(ctx context.Context, id string) (json.RawMessage, error) {
	var result json.RawMessage
	e := c.control(ctx, id, "", nil, &result)
	return result, e
}
func (c *Client) Cancel(ctx context.Context, id string) error {
	return c.control(ctx, id, "/cancel", struct{}{}, nil)
}
func (c *Client) Steer(ctx context.Context, id, text string) (bool, error) {
	var result struct{ Queued bool }
	e := c.control(ctx, id, "/steer", map[string]string{"text": text}, &result)
	return result.Queued, e
}
func (c *Client) Decide(ctx context.Context, id string, event Event, approve bool, scope string) error {
	if event.Type != "approval.required" || event.ReviewAt == "hub" || projectTool(event.Tool) || !identifier.MatchString(event.ApprovalID) {
		return ErrProtocol
	}
	v := map[string]any{"approved": approve}
	if scope != "" {
		if scope != "session" || !slices.Contains(event.Choices, scope) {
			return ErrProtocol
		}
		v["scope"] = scope
	}
	return c.control(ctx, id, "/approvals/"+event.ApprovalID, v, nil)
}

type Card struct {
	ID, Name, Role string
	DisplayName    string `json:"display_name"`
	Avatar         *struct {
		Bytes  int
		SHA256 string
	}
}
type Team struct {
	Version  int
	Revision string
	LeaderID string `json:"leader_id"`
	Cards    []Card
}

func (c *Client) Team(ctx context.Context) (Team, error) {
	var t Team
	e := c.json(ctx, "/team", nil, &t)
	if e == nil && t.Version != 1 {
		e = ErrProtocol
	}
	return t, e
}
func (c *Client) Avatar(ctx context.Context, card Card) ([]byte, error) {
	if card.Avatar == nil {
		return nil, nil
	}
	a := card.Avatar
	if !regexp.MustCompile("^[a-z0-9-]{1,64}$").MatchString(card.ID) || !digestID.MatchString(a.SHA256) || a.Bytes <= 0 || a.Bytes > 24<<20 {
		return nil, ErrProtocol
	}
	res, e := c.call(ctx, "/team/avatars/"+card.ID+".gif?v="+a.SHA256, nil, "image/gif", "")
	if e != nil {
		return nil, e
	}
	defer res.Body.Close()
	b, e := io.ReadAll(io.LimitReader(res.Body, int64(a.Bytes)+1))
	if e != nil {
		return nil, e
	}
	hash := sha256.Sum256(b)
	if res.Header.Get("Content-Type") != "image/gif" || len(b) != a.Bytes || hex.EncodeToString(hash[:]) != a.SHA256 {
		return nil, ErrProtocol
	}
	return b, nil
}

type Task struct {
	ID, Task, Location, Kind, Status, Label, Detail, Summary string
	ParentID                                                 string   `json:"parent_id"`
	AgentID                                                  string   `json:"agent_id"`
	RetryOf                                                  string   `json:"retry_of"`
	Dependencies                                             []string `json:"depends_on"`
	After                                                    []int
	Index, Attempt                                           int
	Progress                                                 *float64
	Output                                                   json.RawMessage
	Citations                                                []string
}
type TeamUpdate struct {
	Version              int
	Type, Cursor, Status string
	RequestID            string `json:"request_id"`
	MessageID            string `json:"message_id"`
	LeaderID             string `json:"leader_id"`
	Nodes                []Task
	Node                 *Task
}

func (c *Client) Snapshot(ctx context.Context, id string) (TeamUpdate, error) {
	var v TeamUpdate
	e := c.control(ctx, id, "/team", nil, &v)
	if e == nil && (v.RequestID != id || v.Version != 1) {
		e = ErrProtocol
	}
	return v, e
}
func (c *Client) Watch(ctx context.Context, id, cursor string, emit func(TeamUpdate) error) error {
	if !requestID.MatchString(id) || emit == nil {
		return ErrProtocol
	}
	return c.stream(ctx, "/turns/"+id+"/team/events", nil, cursor, func(ev Event) error {
		var v TeamUpdate
		if json.Unmarshal(ev.Raw, &v) != nil || v.Version != 1 || v.RequestID != id {
			return ErrProtocol
		}
		return emit(v)
	})
}
