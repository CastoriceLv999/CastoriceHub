# Managed Castorice Hub service v1

The hub is a shared, per-user Windows companion service. Studio manages installation and UX through its official service extension. Neither a WASM runtime nor arbitrary process execution is required. The existing hand-paired Studio client remains supported. New lifecycle endpoints require an independent short-code pairing. The [Go SDK](../sdk/go/README.md) is the reference client.

## Release channel

Run the following on the release workstation. Signing is a deliberate step, separate from regular builds.

```powershell
.\desktop\build.ps1 -Edition Both
.\.venv\Scripts\python.exe scripts\sign_release.py sign
.\.venv\Scripts\python.exe scripts\sign_release.py verify
.\.venv\Scripts\python.exe scripts\check_service.py --go <go.exe> --ollama
```

The local release directory `desktop-build/releases/1.6.1/` holds `index.json`, `index.json.sig` and the Lite and Full archives. Give Studio the trusted local directory for offline development. The eventual server should expose the same layout under one configured HTTPS base. The host downloads both tiny metadata files automatically and only the selected archive. The app should never prompt users to download a second package. The base URL and trust key must come from trusted Studio configuration. No online marketplace or release upload is configured by this repository.

The publisher's Windows user DPAPI envelope lives at `%LOCALAPPDATA%\Castorice\ReleaseSigning\hub-ed25519.dpapi`. It must not be placed under a shared release directory, sent to Studio, logged, uploaded, or committed. The initial enrollment command `scripts/sign_release.py init` refuses to overwrite or silently change a pinned identity. Protect the signing account and arrange trusted recovery separately. A copied DPAPI blob alone is not a portable backup. Loss of signing access requires a trusted out-of-band key update in Studio and the SDK.

The signature authenticates a 90-day index and, transitively, the ZIPs and per-file inventories. It is not Authenticode or a full TUF repository. This compact format borrows verification and rollback concepts from [go-tuf](https://github.com/theupdateframework/go-tuf). It uses one trusted publisher key. A production service with delegated publishers would require additional trust and key rotation work. Keep the last accepted release watermark with the program store. For an expired channel index, issue a newly signed index over the approved artifacts.

## Lifecycle

The new CLI command `managed-start` launches the automatic-idle variant. The existing `start` and `open` commands keep manual ownership when launching a new service. Attaching to an existing process never changes its ownership. The command `stop-if-idle` is reserved for verified SDK installation or explicit shared uninstall. It refuses desktop-owned, manually owned and busy services. The worker rechecks activity before shutdown. Status reports `managed`, `leases`, `in_use`, edition and version. An active app lease protects against explicit CLI shutdown as well. Idle management never terminates a desktop-owned service.

The service uses a local monotonic clock. It tracks concurrent apps, in-flight requests, pending pairings, streaming turns and work such as MCP setup or video processing. A management page sends a presence signal every 20 seconds. A managed service can exit after 300 seconds of uninterrupted inactivity. Registered instances renew every 20 seconds and expire at 75 seconds. A stale handle cannot release a newer lease. Revocation or grant changes remove the application's leases and suggestions, and cancel its own active turns. Existing running clients must reconnect when the service restarts.

The lease timing design is informed by [client-go](https://github.com/kubernetes/client-go/blob/master/tools/leaderelection/leaderelection.go). This is not distributed leader election. The original hub lock and public port still enforce the single local owner.

## Host API

Use the verified loopback root `/api/v1/host`. Inspect `capabilities.service_protocol.version` first. An absent field means that the app must skip managed features. Keep the short-code and proof flow in [local pairing](local-pairing.md).

| Method and path | Contract |
| --- | --- |
| GET `/service` | Returns the authenticated client ID, hub ID, owner mode, active provider, model, configuration readiness, settings fragments and only this app's pending hub reviews. No API keys, private tool arguments or approval IDs. |
| POST `/service/leases/acquire` | Body `{"instance_id":"<fresh 32 hex>"}`. Reusing the current instance ID returns the existing handle. No tool permissions are granted. |
| POST `/service/leases/renew` | Body includes the original instance ID and lease ID. A 409 indicates a stale lease. Reacquire after checking the current pairing. |
| POST `/service/leases/release` | Same two IDs. Release on app exit, disable or preparation for an update. One application must never release another application's handle. |
| POST `/service/setup` | A suggestion such as `{"mode":"hybrid","provider":"modelbest"}`. Other modes are `local`, `offline`, `modelbest` and `cloud`. Supply the provider only for hybrid mode. Address, key, tools, grants and shell arguments are rejected. |

The setup response contains a three-minute settings fragment. The user must choose to load the suggestion, review the actual destination and manually save it. Studio may show a button for the SDK-built link. Keep credential input in the hub. For an approval use the regular `step.progress` event with `review_at: "hub"` and a button opening `#settings/clients`. Use `GET /service` to restore the notification badge. Only the owning stream and application protocol handle client-side approvals. Do not open a duplicate turn or put secrets in a URL.

## Studio implementation checklist

1. Integrate the SDK using the local Go module replacement. Keep the existing Studio settings, manual key support and in-progress pairing integration. Use the SDK's Restore method after decrypting a compatible v1 link or keep the existing authenticated transport. Do not register a second connection for the same application.
2. Present a trusted native service entry in the plugin center. Keep the ordinary WASM archive limits unchanged. Display version, edition, download size, expanded size, signing identity and required disk space before installing. The installer supports separate staging, verification and rollback. Store old and new program directories apart from user data. The SDK supports monitoring, streamed downloads, cancellation and local file installation. Studio owns pause/resume UI and persistent download state.
3. Discover before waking. Use a single application-scoped lease, show connection state, propagate cancellation and release only that lease when closing. Never call global stop when dismissing a document. Do not uninstall other apps' shared service automatically.
4. For an Agent turn choose either Studio's own orchestration or the hub. Use [dispatch v1](application-dispatch.md), the [host handshake](host-protocol.md) and [team observation](team-protocol.md). The SDK follows the same request and control separation as the [MCP Go SDK stream transport](https://github.com/modelcontextprotocol/go-sdk/blob/main/mcp/streamable_server.go). Castorice uses its own protocol and data types.
5. Offer setup, account, approval, team and MCP buttons using the pinned origin. Connect editor selection, preview and media handlers to Studio's UI thread. Enforce document revision checks. Keep UI writes and user decisions in the appropriate host. The SDK contains no automatic model fallback, API-key relay or automatic approval.

The Windows packaged test uses isolated data, two synthetic registrations, real signed archives, a simulated visible navigation handler, history recovery, release switching and rollback. The test-only approval harness must not be copied into a production client. Cross-version database rollback, remote publication, Authenticode, and the Studio plugin center UI are outside this local acceptance run.
