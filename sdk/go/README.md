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
- For Studio-provided operations, build `Host` with a scope/revision reader and explicit reviewed handlers. Use `Negotiate` and `RunHost` instead of Start. Each handler validates the claimed argument schema and checks the target on the UI thread before executing it. A handler failure is reported as an uncertain outcome and is never automatically replayed.
- Read `Team` and cache `Avatar` by ID and digest. `Snapshot` restores existing task nodes. `Watch` follows the original request on a separate connection. Apply snapshots by replacement and task updates by node ID. Pass the last applied cursor on reconnect. A terminal snapshot also ends observation.

See the repository's `docs/hub-service.md`, `docs/host-protocol.md`, `docs/team-protocol.md` and `docs/application-dispatch.md` for the full wire contract. Run `go test ./...` and `go vet ./...` offline. The repository script `scripts/check_service.py` additionally exercises signed package installation in an isolated environment.
