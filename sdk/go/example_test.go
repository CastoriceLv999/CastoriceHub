package hub_test

import (
	"context"
	hub "github.com/CastoriceLv999/CastoriceHub/sdk/go"
	"path/filepath"
	"time"
)

// ExampleStore_Install demonstrates local installation. The UI must obtain
// consent before calling this function. Only the selected edition is required.
func ExampleStore_Install() {
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Minute)
	defer cancel()
	releaseDir := "C:/example/release"
	store := hub.Store{Dir: "C:/example/programs/Hub"}
	r, err := hub.OpenRelease(releaseDir)
	if err != nil {
		return
	}
	target, err := r.Target("lite")
	if err != nil {
		return
	}
	_, err = store.Install(ctx, r, target.Edition, filepath.Join(releaseDir, target.Name))
	if err != nil {
		return
	}
}

// ExampleClient_Start shows the dispatch contract. Real applications persist
// turn.ID before sending and render all events on their UI thread.
func ExampleClient_Start() {
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	link, err := hub.Load("C:/example/studio/hub.dpapi", hub.Desktop, "castorice-md")
	if err != nil {
		return
	}
	client, err := link.Connect(ctx)
	if err != nil {
		return
	}
	defer client.Close()
	lease, err := client.Acquire(ctx)
	if err != nil {
		return
	}
	defer client.Release(ctx, lease)
	// For long-lived sessions use Maintain instead of this single short lease.
	caps, err := client.Capabilities(ctx)
	if err != nil {
		return
	}
	turn, err := caps.Plan("documents", "session1", "Summarize the approved selection.", "explicit")
	if err != nil {
		return
	}
	turn.Context = []hub.Excerpt{{ID: "p1", Title: "Selection", Text: "The sample has 37 items."}}
	err = client.Start(ctx, turn, func(e hub.Event) error {
		if e.ReviewAt == "hub" {
			// Display a button for this pinned local URL. Continue the stream.
			_, err := client.SettingsURL("clients")
			return err
		}
		if e.Type == "approval.required" {
			// A headless example declines all approvals.
			return client.Decide(ctx, turn.ID, e, false, "")
		}
		return nil
	})
	if err != nil {
		_, _ = client.Recover(ctx, turn.ID)
	}
}
