package hub_test

import (
	"context"
	"fmt"

	hub "github.com/CastoriceLv999/CastoriceHub/sdk/go"
)

// This example uses a fixed discovery response. Refresh capabilities per turn.
func ExampleCapabilities_PlanTeam() {
	caps := hub.Capabilities{Configured: true}
	caps.Dispatch.Version, caps.Dispatch.TeamWork = 1, 1
	turn, err := caps.PlanTeam("notes", "sample", "Compare the two cache designs.", hub.TeamOptions{
		Mode: "auto", MaxMembers: 3, MaxTokens: 4096,
	})
	if err != nil {
		return
	}
	fmt.Println(turn.Dispatch, turn.Tools, turn.Team.Mode, turn.Team.MaxMembers, turn.Team.MaxTokens)
	// Output: explicit [] auto 3 4096
}

func ExampleCapabilities_PlanTeamCoding() {
	caps := hub.Capabilities{Configured: true, Tools: []string{"run_python"}}
	caps.Dispatch.Version, caps.Dispatch.TeamWork, caps.Dispatch.Coding = 1, 1, 1
	turn, err := caps.PlanTeamCoding("notes", "sample", "Write and test a prime sieve.",
		hub.CodingOptions{Mode: "sandbox"}, hub.TeamOptions{Mode: "on"})
	if err != nil {
		return
	}
	fmt.Println(turn.Tools, turn.Coding.Language, turn.Team.Mode, turn.Team.MaxCalls)
	// Output: [run_python] python on 8
}

func ExampleCapabilities_ConfigureTeam() {
	caps := hub.Capabilities{Configured: true, Tools: []string{"web_search"}}
	caps.Dispatch.Version, caps.Dispatch.TeamWork = 1, 1
	turn, err := caps.Plan("notes", "sample", "Search for the latest release.", "explicit", "web_search")
	if err != nil {
		return
	}
	if err := caps.ConfigureTeam(&turn, hub.TeamOptions{Mode: "off"}); err != nil {
		return
	}
	fmt.Println(turn.Tools, turn.Team.Mode)
	// Output: [web_search] off
}

// Supply a connected client with an active lease and a durable ID store.
func ExampleClient_RunTeam() {
	run := func(ctx context.Context, client *hub.Client, saveID func(string) error) error {
		caps, err := client.Capabilities(ctx)
		if err != nil {
			return err
		}
		turn, err := caps.PlanTeamCoding("notes", "sample", "Implement and test a queue in Go.",
			hub.CodingOptions{Mode: "host", Language: "go"}, hub.TeamOptions{Mode: "on"})
		if err != nil {
			return err
		}
		if err := saveID(turn.ID); err != nil {
			return err
		}
		return client.RunTeam(ctx, turn, func(e hub.TeamEvent) error {
			switch {
			case e.ReviewAt == "hub":
				// Keep reading while the user reviews the operation in the Hub.
				fmt.Println("Review in Hub", e.StepID)
			case e.Type == "approval.required":
				// This example has no application review UI, so it declines.
				return client.Decide(ctx, turn.ID, e.Event, false, "")
			case e.Plan != nil:
				fmt.Println(e.Plan.Strategy, e.Plan.Members, e.Plan.Reason)
			case e.Validation != nil:
				fmt.Println(e.Validation.Kind, e.Validation.Status, e.Validation.Count, e.Validation.Detail)
			case e.Revision != nil:
				fmt.Println("Plan update", e.Revision.Revision, e.Revision.Reason)
			case e.Member != nil:
				fmt.Println(e.StepID, e.Member.AgentID, e.Member.Kind, e.Detail, e.Status)
			case e.Result != nil:
				fmt.Println(e.StepID, e.Status, e.Result.Status, e.Result.ValidationError)
				if e.Result.ExitCode != nil {
					fmt.Println("Exit code", *e.Result.ExitCode)
				}
			case e.Budget != nil:
				fmt.Println(e.Budget.Status, e.Budget.Calls, e.Budget.OutputTokens)
				if caps.SupportsAdaptiveTeam() {
					fmt.Println("Contributors", e.Budget.Contributors, "Revisions", e.Budget.Revisions)
				}
			case e.Type == "text.delta":
				fmt.Print(e.Text)
			case e.Type == "message.end":
				fmt.Println(e.Status)
			}
			return nil
		})
	}
	_ = run
}
