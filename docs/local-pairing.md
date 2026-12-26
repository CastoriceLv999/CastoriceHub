# Local discovery and application pairing v1

See [common permissions and client scopes](common-permissions.md) for the optional Hub 1.5 policy.

This is the optional first-connection protocol for native applications
running on the same Windows computer as Castorice Agent. It borrows the
short-code review model from [Jellyfin Quick Connect](https://jellyfin.org/docs/general/server/quick-connect/)
and the separation of human review, polling and expiry in
[RFC 8628](https://www.rfc-editor.org/rfc/rfc8628.html).
It is a Castorice-specific protocol. It does not implement OAuth or LAN discovery.

## Try it

Start the updated hub. From the Agent checkout run the reference client.

```powershell
.\.venv\Scripts\python.exe .\scripts\host_client.py --auto
```

1. Compare the six digits shown by the client with **待配对** in the Agent
   window or **应用设置 → 应用接入**. Bring the window back from the tray if
   needed. Decline requests you did not initiate. The client ID is self-reported.
2. For this demo only, check **读取当前选区** and confirm the matching code.
   The default with no boxes checked is chat only. Extra permissions can
   be granted later in **管理权限**.
3. Authorize the sample request and its one-time read. The reference
   handler uses a fixed test selection. It never accesses a real editor.
4. Run the same command again. It loads the Windows user-protected
   credential from `%LOCALAPPDATA%\Castorice Host Example\link.dpapi` and
   verifies the hub before presenting the bearer. Use `--root` to select
   an endpoint when two hubs are running on the first connection.
5. **撤销配对** invalidates this application's access on the hub.
   `host_client.py --forget` deletes the sample's local credential only.
   Revoke the old pairing before creating a fresh one for the same app ID.

## Client wire contract

Discover and pair under these two fixed roots only.

- Desktop — `http://127.0.0.1:18573/api/v1/host`
- Development — `http://127.0.0.1:8000/api/v1/host`

Use a dedicated HTTP client with no system proxy, redirects, cookies,
bearer credentials or browser headers during discovery and pairing.
These endpoints reject Origin, Sec-Fetch-Site, Cookie and Authorization.
Use JSON request bodies. Keep secrets and tickets out of URLs and logs.

### Discovery

Call `GET /discovery` with a short timeout. Accept only
`service = castorice-agent`, `protocol = 1`, `pairing_version = 1` and
a `hub_id` of 32 lowercase hex digits. The ID belongs to this data
directory and survives restart. No models, grants or client names are
returned. If both hubs respond, ask the user to select one. When a
credential exists, probe only its saved root and verify the saved hub ID.
A missing or changed endpoint is never permission to try the credential
on a different service.

### First connection

Generate 32 random bytes locally. Encode as unpadded base64url, giving
a 43-character ASCII secret. Compute the lowercase hex SHA-256 digest
of the **encoded ASCII secret**. Only that digest is sent at initiation.
The client keeps the secret private until a successful review and hub check.

Castorice Studio keeps the client ID shown below across upgrades. The display name can change without creating a new pairing or altering permissions. Other applications must use their own IDs.

`POST /pairings/start` example

```json
{
  "hub_id": "<hub_id from discovery>",
  "client_id": "castorice-md",
  "verifier": "<64 lowercase hex digits>",
  "tools": ["host_browser_open", "host_browser_read", "host_browser_search"]
}
```

- A client ID matches `[a-z][a-z0-9_.-]{1,63}`. Use a stable application
  ID. One hub accepts one active registration per ID. Never overwrite a
  pairing on an ID collision. A duplicate active or pending ID returns 409.
- Request up to 32 exact permission names. The user can reduce the initial
  selection. The hub rejects unknown names and missing dependencies.
  Include `host_browser_read` when requesting `host_browser_click`.
  Central tools and host grants use separate names.
- The response contains `pairing_id`, a six-digit string `code` (preserve
  leading zeros), private `ticket`, `expires_in` (180 seconds) and
  `interval` (2 seconds). Show only the code, application and requested
  scope. The code cannot be exchanged for a bearer credential.
- There are at most eight live tickets, including recently resolved ones,
  and twelve initiations per minute. Do not auto-open new requests on error.

Poll `POST /pairings/status` with `{"pairing_id":"…","ticket":"…"}`.
Observe the returned interval. HTTP 429 means back off per Retry-After.
Stop on `denied`, 410, expiry or cancellation. For `approved`, verify
the hub as below. A completed decision remains available for 60 seconds.
Pending requests are in memory and expire on restart. If the client lost
its secret or could not save it, revoke the incomplete link in the hub.

### Verification and reconnection

Before sending the bearer on a new connection, verify the saved hub ID
and generate a fresh nonce of 32 random bytes encoded as lowercase hex.
Send `POST /pairings/proof` with `{"pairing_id":"…","nonce":"…"}`.

The expected `proof` is the lowercase hex HMAC-SHA-256 of the UTF-8 string
`castorice-hub-v1:<hub_id>:<pairing_id>:<nonce>` using the **32 raw bytes**
of the SHA-256 verifier as the HMAC key. Use a constant-time comparison.
A missing registration returns 401. Stop on mismatch and do not send any
credential. The proof checks possession of a verifier. It does not attest
the vendor, binary or identity of a local process.

After verification the client constructs its bearer locally.

```text
cst1.<pairing_id>.<43-character ASCII secret>
```

Store the root, hub ID, app ID, pairing ID and secret together under
Windows DPAPI. Never copy it between applications. The server stores a
verifier, unique generation, grants and revision. The client can now use
`Authorization: Bearer …` on the paired endpoints described by the
[host protocol](host-protocol.md). Discover current grants before each
turn. Use the exact paired client ID in every negotiation. There is no
automatic retry of an action when a connection is lost.

## Permissions and trust boundary

Independent registrations have separate tool lists, route IDs,
conversation namespaces, approvals and receipts. Saving a permission change
invalidates that application's active requests and agreements. Revocation
also deletes its verifier. Past messages are retained under the existing
history policy. The local user, model configuration and cost limits remain
shared. Old Studio manual pairing remains available through **Studio 接入**.
Clients that intentionally reuse one old manual key still share its grants.
Application identifiers are routing labels. As with the original local
settings API, the hub assumes a trusted Windows account and local programs.
The controls separate paired client access, not hostile code running as
the same OS user. Authorize only trusted applications.

## Studio integration handoff

The [Go SDK](../sdk/go/README.md) supports the client link layout and Windows
DPAPI. Use [service leases](hub-service.md) to keep the shared instance running.

For hub-executed desktop, code and MCP operations, implement
[tool dispatch v1](application-dispatch.md) after pairing.

1. Add the four endpoints to `internal/mdbridge/client.go` using an
   unauthenticated loopback client separate from the bearer transport.
   Keep the old manual flow when discovery is absent. Use the fixed
   desktop and development roots and preserve the pinned selection.
2. Add a versioned independent link to the DPAPI-backed configuration in
   `internal/app/qa_bridge.go`. Retain existing manual credentials.
   Use Go's `crypto/rand`, `encoding/base64.RawURLEncoding`, `crypto/sha256`,
   `crypto/hmac` and `encoding/hex` for the operations above.
3. In `qa_bridge_view.go`, run discovery in a worker and show the named
   hub, code, countdown, granted tools and a cancel option. Bound retries
   when the hub is starting. The example waits up to 20 seconds. Stop on
   revocation, changed hub identity or user cancellation.
4. Fetch capabilities again after reconnect and before a turn. For
   ordinary paired questions keep the original one-turn dispatch.
   For browser, player and editor operations follow the separate host
   negotiation checklist. Do not start a second Agent when reconnecting.
5. Exercise a restart, two hubs present, mismatched codes, isolated
   clients, grant reduction and revocation during a pending host action.
   The reference implementations are [host_pairing.py](../scripts/host_pairing.py)
   and [host_client.py](../scripts/host_client.py).
