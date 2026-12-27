package hub_test

import (
	"context"
	"fmt"

	hub "github.com/CastoriceLv999/CastoriceHub/sdk/go"
)

// Use client.Capabilities for each turn. This example uses a fixed response.
func ExampleCapabilities_PlanCoding() {
	caps := hub.Capabilities{Configured: true, Tools: []string{"run_python"}}
	caps.Dispatch.Version, caps.Dispatch.Coding = 1, 1
	turn, err := caps.PlanCoding("notebook", "sample", "Print 6*7.", hub.CodingOptions{Mode: "sandbox"})
	if err != nil {
		return
	}
	fmt.Println(turn.Dispatch, turn.Tools, turn.Coding.Language, *turn.Coding.MaxRepairs)
	// Output: explicit [run_python] python 2
}

// ExampleClient_RunCoding uses an independently paired application. Production
// callers maintain a lease and persist turn.ID before submitting the request.
func ExampleClient_RunCoding() {
	ctx := context.Background()
	link, err := hub.Load("C:/example/notebook/hub.dpapi", hub.Desktop, "example-notebook")
	if err != nil {
		return
	}
	client, err := link.Connect(ctx)
	if err != nil {
		return
	}
	defer client.Close()
	caps, err := client.Capabilities(ctx)
	if err != nil {
		return
	}
	noRepairs := 0
	turn, err := caps.PlanCoding("notebook", "sample", "Write and run Go to print 6*7.", hub.CodingOptions{
		Mode: "host", Language: "go", MaxRepairs: &noRepairs,
	})
	if err != nil {
		return
	}
	err = client.RunCoding(ctx, turn, func(e hub.CodingEvent) error {
		switch {
		case e.ReviewAt == "hub":
			// Let the user decide in the Hub. Keep reading this stream.
			fmt.Println("Review in Hub", e.StepID)
		case e.Type == "approval.required":
			// This example declines any client-side decisions.
			return client.Decide(ctx, turn.ID, e.Event, false, "")
		case e.Stream != "":
			fmt.Printf("%s %s %q\n", e.StepID, e.Stream, e.Chunk)
		case e.Result != nil:
			fmt.Printf("%s %s stdout=%q stderr=%q\n", e.StepID, e.Result.Status, e.Result.Stdout, e.Result.Stderr)
		case e.Type == "step.end", e.Type == "message.end":
			fmt.Println(e.Type, e.Status)
		}
		return nil
	})
	if err != nil {
		_, _ = client.Recover(ctx, turn.ID)
	}
}
