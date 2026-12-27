package hub

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"unicode/utf8"
)

// CodingLanguage describes a host runtime for this pairing and route.
type CodingLanguage struct {
	Name      string `json:"name"`
	Installed bool   `json:"installed"`
	State     string `json:"state"`
	Reason    string `json:"reason"`
}

// Available includes runtimes that require a fresh Hub review for every run.
func (l CodingLanguage) Available() bool {
	return l.Installed && l.Reason == "" && (l.State == "available" || l.State == "approval_required")
}

// CodingOptions selects one explicit workflow. PlanCoding fills in Version and
// defaults MaxRepairs to two. Pass a pointer to zero to disable repairs.
type CodingOptions struct {
	Version     int    `json:"version"`
	Mode        string `json:"mode"` // sandbox, host or project
	Language    string `json:"language"`
	MaxRepairs  *int   `json:"max_repairs"`
	ProjectRoot string `json:"project_root,omitempty"`
}

// Only inspect an existing directory on a drive-letter path. The Hub checks
// the drive, all path components, protected directories and grants at use.
func localProject(root string) bool {
	if len(root) <= 3 || utf8.RuneCountInString(root) > 480 || !filepath.IsAbs(root) ||
		len(filepath.VolumeName(root)) != 2 || !filepath.IsLocal(root[3:]) {
		return false
	}
	for part := range strings.SplitSeq(filepath.ToSlash(root[3:]), "/") {
		if strings.HasSuffix(part, ".") || strings.HasSuffix(part, " ") {
			return false
		}
	}
	info, err := os.Lstat(root)
	return err == nil && info.IsDir()
}

func (o CodingOptions) tool() string {
	if o.Version != 1 || o.MaxRepairs == nil || *o.MaxRepairs < 0 || *o.MaxRepairs > 2 ||
		(o.Mode != "project" && o.ProjectRoot != "") {
		return ""
	}
	switch o.Mode {
	case "sandbox":
		if o.Language == "python" {
			return "run_python"
		}
	case "host", "project":
		if identifier.MatchString(o.Language) && (o.Mode != "project" || localProject(o.ProjectRoot)) {
			return "run_host_code"
		}
	}
	return ""
}

// PlanCoding binds a single user instruction to a granted runner. No automatic
// fallback to another mode, language or tool is permitted.
func (cap Capabilities) PlanCoding(space, session, prompt string, opts CodingOptions) (Turn, error) {
	if cap.Dispatch.Version != 1 || cap.Dispatch.Coding != 1 {
		return Turn{}, ErrProtocol
	}
	if opts.Version == 0 {
		opts.Version = 1
	}
	if opts.Mode == "sandbox" && opts.Language == "" {
		opts.Language = "python"
	}
	repairs := 2
	if opts.MaxRepairs != nil {
		repairs = *opts.MaxRepairs
	}
	opts.MaxRepairs = &repairs
	if opts.Mode == "project" && (!slices.Contains(cap.Tools, "run_host_code") ||
		!slices.Contains(cap.Tools, "list_folder") || !slices.Contains(cap.Tools, "read_file")) {
		return Turn{}, errors.New("project coding requires run_host_code, list_folder and read_file")
	}
	tool := opts.tool()
	if tool == "" {
		return Turn{}, ErrProtocol
	}
	if tool == "run_host_code" && !slices.ContainsFunc(cap.Dispatch.Languages, func(l CodingLanguage) bool {
		return l.Name == opts.Language && l.Available()
	}) {
		return Turn{}, errors.New("unavailable host language")
	}
	t, err := cap.Plan(space, session, prompt, "explicit", tool)
	if err != nil {
		return Turn{}, err
	}
	t.Coding = &opts
	return t, nil
}

// Recheck the mutable turn at submission, including for callers using Start.
func (t Turn) validCoding() bool {
	tool := t.Coding.tool()
	return tool != "" && len(t.Tools) == 1 && t.Tools[0] == tool && t.singleInstruction()
}

func (t Turn) singleInstruction() bool {
	return t.Dispatch == "explicit" && len(t.Messages) == 1 && t.Messages[0].Role == "user" && strings.TrimSpace(t.Messages[0].Content) != "" &&
		t.Host == nil && len(t.Context) == 0 && t.HistoryBudget == 0 && t.HistoryRounds == 0 &&
		!t.Proposals && !t.BiliProposal && !t.RequestAccess && len(t.MediaTools) == 0 && t.LoginID == ""
}

// RunCoding submits once and delivers every event, including review and final
// message events. Check individual step outcomes even when the stream ends normally.
func (c *Client) RunCoding(ctx context.Context, t Turn, emit func(CodingEvent) error) error {
	if t.Coding == nil || emit == nil {
		return ErrProtocol
	}
	return c.Start(ctx, t, func(e Event) error { return emit(e.CodingEvent()) })
}
