// Shared Agent preferences. The server never returns stored keys.
package hub

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"time"
)

type SharedPlatform struct {
	ID, Name, Protocol, Icon, Model string
	Enabled                         bool
	Models                          []string
	BaseURL                         string `json:"base_url,omitempty"`
	HasKey                          bool   `json:"has_key,omitempty"`
}

type ModelConfig struct {
	PlatformEdit     bool             `json:"platform_edit,omitempty"`
	ActivePlatform   string           `json:"active_platform,omitempty"`
	Platforms        []SharedPlatform `json:"platforms,omitempty"`
	DiscoveredModels []string         `json:"discovered_models,omitempty"`

	CatalogEdit              bool     `json:"catalog_edit"`
	DashScopeModels          []string `json:"dashscope_models"`
	Version                  int
	Revision                 int64
	Mode, Provider, Strategy string
	LocalModel               string `json:"local_model"`
	ModelBestModel           string `json:"modelbest_model"`
	CloudModel               string `json:"cloud_model"`
	Vision, Text             []string
	ModelBestReady           bool `json:"modelbest_ready"`
	DashScopeReady           bool `json:"dashscope_ready"`
	ToolsVerified            bool `json:"tools_verified"`
	AllowPoints              bool `json:"allow_points"`
}

// ModelChange is a compare-and-set command. Empty APIKey preserves the stored key.
// Never serialize it to application storage or include it in an agent prompt.
type ModelChange struct {
	PlatformAction string `json:"platform_action,omitempty"`
	PlatformID     string `json:"platform_id,omitempty"`
	PlatformName   string `json:"platform_name,omitempty"`
	PlatformURL    string `json:"platform_url,omitempty"`
	PlatformIcon   string `json:"platform_icon,omitempty"`
	PlatformModel  string `json:"platform_model,omitempty"`
	Protocol       string `json:"protocol,omitempty"`

	AddModel       bool   `json:"add_model,omitempty"`
	RemoveProvider string `json:"remove_provider,omitempty"`
	RemoveModel    string `json:"remove_model,omitempty"`

	CloudModel     string `json:"cloud_model,omitempty"`
	Theme          string `json:"theme,omitempty"`
	Revision       int64  `json:"revision"`
	Mode           string `json:"mode"`
	Provider       string `json:"provider,omitempty"`
	LocalModel     string `json:"local_model,omitempty"`
	ModelBestModel string `json:"modelbest_model,omitempty"`
	APIKey         string `json:"api_key,omitempty"`
	AllowPoints    bool   `json:"allow_points,omitempty"`
	VerifyTools    bool   `json:"verify_tools,omitempty"`
	OwnerWindow    uint64 `json:"owner_window"`
}

func (ModelChange) String() string     { return "[Hub model change]" }
func (v ModelChange) GoString() string { return v.String() }

func (c *Client) ModelConfig(ctx context.Context) (ModelConfig, error) {
	var out ModelConfig
	err := c.json(ctx, "/configuration", nil, &out)
	if err == nil && out.Version != 1 {
		err = ErrProtocol
	}
	return out, err
}

// SetModelConfig requests one native user confirmation. Never automatically retry writes.
func (c *Client) SetModelConfig(ctx context.Context, v ModelChange) (ModelConfig, error) {
	var out ModelConfig
	ctx, cancel := context.WithTimeout(ctx, 105*time.Second)
	defer cancel()
	client := *c
	if tr, ok := c.http.Transport.(*http.Transport); ok {
		t := tr.Clone()
		t.ResponseHeaderTimeout = 100 * time.Second
		defer t.CloseIdleConnections()
		hc := *c.http
		hc.Transport = t
		client.http = &hc
	}
	r, e := client.call(ctx, "/configuration", v, "application/json", "")
	if e != nil {
		return out, e
	}
	defer r.Body.Close()
	expected := v.Revision + 1
	if v.PlatformAction == "discover" {
		expected = v.Revision
	}
	data, e := io.ReadAll(io.LimitReader(r.Body, 262145))
	if e != nil || len(data) > 262144 || json.Unmarshal(data, &out) != nil || out.Version != 1 || out.Revision != expected {
		return ModelConfig{}, ErrProtocol
	}
	return out, nil
}

// WatchModelConfig delivers an initial snapshot and changes while the settings UI is visible.
func (c *Client) WatchModelConfig(ctx context.Context, interval time.Duration, changed func(ModelConfig)) error {
	if interval < time.Second || changed == nil {
		return ErrProtocol
	}
	var old ModelConfig
	for {
		v, e := c.ModelConfig(ctx)
		if e != nil {
			return e
		}
		if old.Version == 0 || old.Revision != v.Revision || old.ToolsVerified != v.ToolsVerified || old.ModelBestReady != v.ModelBestReady || old.DashScopeReady != v.DashScopeReady {
			old = v
			changed(v)
		}
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-time.After(interval):
		}
	}
}
