# Castorice Hub Go SDK · 1.6.0

[In-chat launch review and layout reporting](../../docs/chat-review.md)

[Native review and optional window binding](../../docs/native-review.md)

[CommonGrants, PlanCommon, PlanChat and access notices](../../docs/common-permissions.md)

[Native video sessions and Studio migration](../../docs/native-video.md)

[Visible browser actions and receipt examples](../../docs/visible-browser.md)

This Go 1.25+ module uses the standard library. The service and its deployment target Windows x64. Add it to the Studio module with a local replacement during development. Keep the module directory intact, including `release.pub`. No tag or public Go module is required.

```go
require github.com/CastoriceLv999/CastoriceHub/sdk/go v0.0.0
replace github.com/CastoriceLv999/CastoriceHub/sdk/go => "../CastoriceHub/sdk/go"
```

Import it as `hub "github.com/CastoriceLv999/CastoriceHub/sdk/go"`. Use application-owned worker contexts. Do not run network, archive or DPAPI work on the UI thread.

## Installation and updates

- A trusted SDK build pins the publisher key. Never override the key from a release server. Use a dedicated per-user program directory, e.g. `%LOCALAPPDATA%\Castorice\Hub`. User data remains in `%APPDATA%\Castorice AI`.
- For local installation provide the release directory containing `index.json`, `index.json.sig` and the chosen ZIP. Only one edition is needed. Studio can obtain signed metadata automatically. A standalone ZIP alone does not authenticate its publisher.
- The SDK verifies Ed25519 over the exact index bytes with the domain prefix `CastoriceHub.release.v1` and one NUL byte. Verify the ZIP length, digest, extracted byte total, safe paths and the signed digest of `hub.json`. The manifest lists SHA-256 for every remaining member. The verified entry point is always `CastoriceHub.exe`.
- Use `OpenRelease`, `Target`, then `Store.Install`. Online, use `FetchRelease` and `Store.Update` with the selected channel's trusted HTTPS directory. `Store.Monitor` checks signed metadata at an interval, e.g. every six hours. The host schedules any installation. The SDK never switches editions on a timer. Cancel via the context. Studio can manage its own resumable download and pass a complete file to Install.
- The default `VerifyRelease`, `OpenRelease`, `FetchRelease` and `Store` accept the stable channel only. To opt in to signed previews use `VerifyPreviewRelease`, `OpenPreviewRelease` or `FetchPreviewRelease` with `Store{Dir: previewDir, Preview: true}`. Use separate directories for the two channels. The index channel and version suffix must agree. A preview number is compared numerically.
- `Store.Current` verifies the installed files again. `Store.Wake` starts an installed hub using managed ownership. Discover an existing independent service first. Never run a path supplied by model output, discovery or a third-party manifest. Stop maintaining the caller's lease before upgrading. Close any hub management tabs and allow their presence to expire. Busy or manually owned hubs return `ErrBusy`.
- Installations stage side by side. Activation checks the running version and edition before switching the pointer. A failed startup attempts to restart the old installation. `Store.Rollback` selects the previous verified directory only on explicit request. The download freshness watermark stays in place. Existing installs are allowed to run if their historical index expires. Automatic downloads require a current index. Version rollback applies to binaries, never to user data or database migrations.
- Disabling the Studio extension should release its lease. `Store.Uninstall` is a separate explicit shared uninstall. It verifies managed installation directories and requires an idle managed hub. Preserve unrelated files, other applications' credentials and the hub data directory. Incomplete or modified install directories may require owner review. If a launcher is forcibly killed while changing versions, inspect the store before clearing a stale `.changing` directory.

## Discovery and pairing

1. Probe `Desktop` or `Development` or use `Discover` on first connection. Never send credentials during discovery or silently select another root. When multiple hubs respond, ask the user which one to trust. After pairing use only the saved root.
2. Call `Pair(ctx, discovered, "castorice-md", grants, displayCode)` for a new link. Display the six digits and TTL. The user confirms the matching code and permissions in **应用接入**. The SDK never makes that decision. Keep the saved link under the Studio profile with `link.Save(path)` and recover with `Load(path, root, "castorice-md")`.
3. A pre-existing Studio v1 record can be passed as the locally decrypted JSON bytes to `Restore(root, "castorice-md", raw)`. Preserve the existing Studio envelope. Do not pass the old manual bearer or a provider key. Do not log the bytes. The SDK's independent Save format uses user DPAPI, without a text-encoding wrapper.
4. Call `link.Connect(ctx)` to create one client per application instance. A fresh TCP connection proves hub identity on that same socket before receiving the bearer. Unexpected identities and revoked grants must not trigger silent re-pairing.
5. Start `client.Maintain(applicationContext, readyCallback)` in a goroutine. Wait for readiness before use. Surface renewal failures and reconnect only to the verified endpoint. Cancel this context, wait for the goroutine and call `client.Close()` on exit. Closing Studio never sends a global stop.
6. Call `client.Service(ctx)` for credential-free readiness and this pairing's pending hub reviews. For user-initiated navigation use `client.SettingsURL("clients")` or another fixed page. `client.Suggest(ctx, "hybrid", "modelbest")` returns a local URL to review an optional draft. It cannot write keys, change grants, apply settings, or approve an action.

## Request execution

- Refresh `Capabilities` before each turn. `cap.Plan(space, session, prompt, "auto", tools...)` validates the caller's explicit subset against the current grant. An empty list is chat only. Set `turn.Context` for approved excerpts only. Do not attach document context to desktop or standalone code/MCP requests. Persist `turn.ID` before the POST.
- `client.Start` consumes the original SSE response exactly once. Process text, progress and usage events. Typed fields cover common events. `event.Raw` preserves the full payload. A callback error closes the original stream and can cancel execution. Do not retry a failed POST. Call `Recover` with the original ID. Use `Steer` and `Cancel` for live controls.
- Use `Decide` only on a valid `approval.required` after explicit user review. For `review_at=hub` keep reading, notify the user and offer to open the clients page. Never call the owner settings endpoints as the plugin.
- The general Go host API targets local execution. Studio uses its own adapter for
  [one-turn Markdown proposals](../../docs/product-tools.md#studio-markdown) on a verified ModelBest route.
  The extension is scoped to Studio's pairing. Keep other clients on their own pairing IDs.
- For Studio-provided operations, build `Host` with a scope/revision reader and explicit reviewed handlers. Use `Negotiate` and `RunHost` instead of Start. Each handler validates the claimed argument schema and checks the target on the UI thread before executing it. A handler failure is reported as an uncertain outcome and is never automatically replayed.
- Read `Team` and cache `Avatar` by ID and digest. `Snapshot` restores existing task nodes. `Watch` follows the original request on a separate connection. Apply snapshots by replacement and task updates by node ID. Pass the last applied cursor on reconnect. A terminal snapshot also ends observation.

## Coding in a paired application

Refresh `client.Capabilities(ctx)` and check `caps.Dispatch.Coding == 1`. Older Hubs can keep using their existing chat and explicit tool flows. Keep automatic selection on `PlanCommon` or `Plan(..., "auto", tools...)`. The common grants stay unchanged.

| Mode | Required pairing grants | Options |
| --- | --- | --- |
| `sandbox` | `run_python` | Isolated Python only. Omit `Language` or set it to `"python"`. |
| `host` | `run_host_code` | Choose a runtime from `caps.Dispatch.Languages` where `Available()` is true. Each run uses the user's Windows permissions after Hub review. |
| `project` | `run_host_code`, `list_folder` and `read_file` | Choose an available host language and pass the existing absolute local folder the user selected as `ProjectRoot`. The folder sets the working directory. Host code retains Windows account permissions. |

With a connected client and a maintained lease, plan and submit one instruction on a worker thread. The application supplies `saveID` for durable recovery and `render` for events.

```go
turn, err := caps.PlanCoding(space, session, prompt, hub.CodingOptions{
    Mode: "project", Language: "go", ProjectRoot: selectedFolder,
})
if err != nil {
    return err
}
if err := saveID(turn.ID); err != nil {
    return err
}
return client.RunCoding(ctx, turn, func(e hub.CodingEvent) error {
    return render(e)
})
```

[Working Go examples](coding_example_test.go) cover sandbox and host execution. `MaxRepairs` defaults to two. To disable repairs, pass `&n` with `n := 0`. The Hub issues a new step for each attempt within the same turn. Never repeat the POST after a transport error. Recover using the saved ID.

- `PlanCoding` sends one user message and one explicit runner. Keep history, document context, negotiated host actions, proposals and login state out of this turn. Project operations are managed by the Hub.
- `RunCoding` preserves the original event stream. Existing `Start` callbacks can call `event.CodingEvent()`. Use `StepID` to group `Source.Code`, live `Stream` and `Chunk` hints and the final `Result`. Render output as untrusted text. Replace the live preview with `Result.Stdout` and `Result.Stderr`. `Result.ExitCode` is optional. Check `Result.Status` and the step status separately from the overall `message.end`. A declined or interrupted operation may have no result.
- For project steps, `Result.Action` identifies reads, searches, Git status or diffs, patches and undo. Check `Truncated` before treating a listing or file as complete. For a partial read, `NextStart` and `NextColumn` locate the remaining text. Show `Files` and `UndoAvailable` after edits. Only request undo on the user's explicit instruction in the same project and session.
- For `ReviewAt == "hub"`, keep reading while the user reviews in the Hub. An application implementing [in-chat review](../../docs/chat-review.md) can opt in before sending and pass `e.Event` to `PlaceReview`. Use `Decide` only for an actual client-owned `approval.required` after user review. Never execute code or apply patches from the event payload.

## Team analysis and coding

Any independently paired application can request a team on its current Hub route. Refresh `client.Capabilities(ctx)` and check `caps.Dispatch.TeamWork == 1`. The older `caps.Team.Version` only describes the read-only catalog and task feed. Older Hubs keep their existing chat and coding paths when `Turn.Team` is nil. The new planners return `ErrProtocol` on unsupported Hubs. Avoid silently changing the user's choice or retrying the POST.

| User choice | SDK call |
| --- | --- |
| Analyze one prompt without tools | `caps.PlanTeam(space, session, prompt, hub.TeamOptions{Mode: "on"})` |
| Let the Hub choose single or team coding | `caps.PlanTeamCoding(space, session, prompt, coding, hub.TeamOptions{Mode: "auto"})` |
| Suppress implicit delegation on an ordinary planned turn | `caps.ConfigureTeam(&turn, hub.TeamOptions{Mode: "off"})` |

Check `caps.SupportsAdaptiveTeam()` when adaptive planning is required. This checks `dispatch.version`, `dispatch.team_work` and `dispatch.adaptive_team` for version 1. Existing team clients use the same request schema. A Hub without the adaptive flag can still offer the original team workflow. The flag grants no new permissions.

On adaptive routes, `Mode: "on"` requires completed work from at least two distinct members, including on simple questions. Preserve an incomplete or failed outcome if the team cannot finish. Only `"auto"` lets the coordinator select a single assistant for the task.

Both active modes send one user message with explicit tool dispatch. Analysis sends `tools: []`. Coding requires `caps.Dispatch.Coding == 1` and reuses the sandbox, host or project checks above. Omit chat history, excerpts, login state, proposals and host bindings. The `off` setting leaves the original tool selection and scope untouched.

| TeamOptions field | Default for zero | Allowed range |
| --- | --- | --- |
| `MaxMembers` | 4 | 2–4 |
| `MaxCalls` | 8 | 4–12 |
| `MaxTokens` | 8192 | 2048–32768 total output tokens |
| `Concurrency` | 2 | 1–2 |

Choose `Mode` explicitly. The SDK fills in version 1. The token limit covers output across the turn. A cloud provider may also bill for input. Show the user the selected route, limits and any Hub review prompts.

```go
turn, err := caps.PlanTeamCoding(space, session, prompt,
    hub.CodingOptions{Mode: "project", Language: "go", ProjectRoot: selectedFolder},
    hub.TeamOptions{Mode: "on", MaxMembers: 3, MaxCalls: 6})
if err != nil {
    return err
}
if err := saveID(turn.ID); err != nil {
    return err
}
return client.RunTeam(ctx, turn, func(e hub.TeamEvent) error {
    return renderTeamEvent(e)
})
```

[Go examples](team_example_test.go) show analysis, coding, opt-out and event handling. `RunTeam` reads the initiating stream once. Existing `Start` callbacks can decode individual events with `event.TeamEvent()`.

- `Plan` reports the initial strategy, reason and limits. An automatic turn may use `single`.
- `Revision` reports the plan change number and its reason on each `team_revision` result. Treat this as untrusted display text. Keep watching the same turn without approving an action or retrying the request.
- `RunTeam` carries `Member` across interleaved progress and result events by `StepID`. Use `Member.Kind` for roles such as `architect`, `developer`, `tester` and `reviewer` or other work such as `read`. Render `Output` as untrusted data. Merge `Snapshot` and `Watch` tasks by the same step ID.
- The embedded `CodingEvent` keeps source, live output, execution receipts and review notifications. For `ReviewAt == "hub"` keep reading and let the user decide in the Hub. Only use `Decide` for a client-owned request with explicit user input, or to decline. The SDK grants no approvals automatically.
- `Budget` reports calls and total output tokens. On adaptive routes it also reports `Contributors` (distinct members with completed reports) and `Revisions`. Older Hubs omit those counts. A budget step completing means the summary arrived. Use `Budget.Status` for the team outcome.
- Check the latest execution receipt, step status and `message.end` separately. A zero process exit code can accompany a failed step with `Result.ValidationError`. A nil `RunTeam` error means the stream ended normally. Keep failures visible even if a review or summary finished. After interruption use `Recover` with the saved ID.

### Local validation and scheduling experience

The original v1 request still works. Check `caps.SupportsEfficientTeam()` for `dispatch.efficient_team == 1` on a usable adaptive route. Older Hubs omit the optional output fields. Decode raw events defensively and render member text as data.

- `Plan.Category`, `Plan.InitialTokens`, `Plan.MemorySamples` and `Plan.MemoryStrategy` describe the initial allocation. The user limits still apply. A compact allocation must not silently switch an explicit team request to single mode.
- `Validation` decodes a `team_validation` step result. It reports the check kind (`math`, `json`, `text`, `table`, or `sandbox`), a short detail, the number of items and the verdict (`passed`, `failed`, or `unknown`). A completed step only indicates receipt. An unknown result, missing event or unrecognized payload is not verification.
- `Budget.PeakConcurrency`, `Budget.Expansions`, `Budget.Checks` and `Budget.MemorySamples` report peak concurrent requests, allocation increases, the number of validation steps and matching samples at admission. Check the final status separately.

Use `caps.SupportsTeamMemory()` for account-independent local controls, even when no inference route is available. Each call requires a connected, independently paired client. The SDK never changes this setting automatically. Only send a change after an explicit user choice.

| Operation | SDK call | Wire request |
| --- | --- | --- |
| Read status | `client.TeamMemory(ctx)` | `GET /api/v1/host/team/memory` |
| Suspend use and collection | `client.ChangeTeamMemory(ctx, "disable")` | `POST` with `{"action":"disable"}` |
| Resume | `client.ChangeTeamMemory(ctx, "enable")` | `POST` with `{"action":"enable"}` |
| Forget statistics without changing the preference | `client.ChangeTeamMemory(ctx, "clear")` | `POST` with `{"action":"clear"}` |

Memory starts enabled. The response contains `Enabled`, `Samples` across all models for the current pairing and `Persistent`. When persistence is unavailable, changes apply only to this process. The shared HTTP path derives the owner from the pairing and never accepts a caller-supplied identity. The scheduler retains only bounded, anonymous counters and timings. It separates recommendations by pairing, model, version, policy and task category and needs at least three matching samples. No chat text, code, local paths, endpoints or credentials are stored in the scheduling file. A disabled or cleared pairing ignores any late results from older turns.

See the repository's `docs/hub-service.md`, `docs/host-protocol.md`, `docs/team-protocol.md` and `docs/application-dispatch.md` for the full wire contract. Run `go test ./...` and `go vet ./...` offline. The repository script `scripts/check_service.py` additionally exercises signed package installation in an isolated environment.
