# Castorice host protocol v1

Hub 1.7.0-preview.3 adds [application help, settings and actions](product-tools.md) for independently paired local clients.

Hub 1.4 adds [optional host video sessions](native-video.md). Existing browser-only hosts remain supported.

Hub 1.3 adds optional [visible browser interaction and playback receipts](visible-browser.md) to protocol v1.

For operations executed on the hub, see [application tool dispatch](application-dispatch.md).
The visible host browser takes priority over the hub's default browser when negotiated.

This optional extension lets a paired application offer its browser, editor
or music player for one Agent turn. Castorice runs the model, selects tools
and requests approval. The client owns the UI, verifies its permissions and
executes each approved action. The design borrows [ACP capability negotiation](https://agentclientprotocol.com/protocol/initialization)
and [AG-UI frontend tools](https://docs.ag-ui.com/concepts/tools).
The wire format remains Castorice HTTP and SSE. Generic ACP and AG-UI clients
need adapters.

## Start here

- Desktop clients use `http://127.0.0.1:18573/api/v1/host`.
- Development clients use `http://127.0.0.1:8000/api/v1/host`.
- Existing Studio clients can keep `/api/v1/md` throughout this guide. Keep one
  base per turn. Both roots accept legacy and independently paired credentials.
- New clients should use [local discovery and pairing](local-pairing.md).
  Select operations in **应用设置 → 应用接入**. Use the paired client ID
  in negotiation. Manual-key users manage grants in **Studio 接入**. Programs
  holding the same manual key still share that pairing. Changing permissions
  cancels only active requests using the affected pairing.
- Use a local Ollama Agent for general host operations. Fully offline mode permits only document operations.
  A paired Studio client can negotiate a [single Markdown operation](product-tools.md#studio-markdown)
  when the verified ModelBest route advertises `host_protocol.studio_markdown`.
  A host-enabled request stays with one controller. Team workers and Chat
  Completions cannot invoke host operations.
- Send `Authorization: Bearer <pairing-key>` on every request. Use JSON bodies
  with `Content-Type: application/json`. Disable proxies and redirects, store
  credentials with the OS and keep bearer keys and permits out of logs, model
  prompts, web pages, URL parameters and document history.

The [reference client](../scripts/host_client.py) includes a demonstration
using a fixed sample selection. Enable the selection grant for a test pairing,
then run this from the checkout. Enter the key in the hidden prompt.

```powershell
.\.venv\Scripts\python.exe .\scripts\host_client.py
```

The example does not access a real document. Use `--root http://127.0.0.1:8000/api/v1/host`
to target the development backend. Replace the sample handler with a typed
adapter to your application. Keep the HTTP worker off the UI thread.

## Negotiate the turn

1. Call `GET /capabilities`. Verify protocol 1, intended route and model.
   Check `host_protocol.versions` and `host_protocol.operations`. Each entry
   gives the tool name, grant, policy block, visibility requirement, optional
   replacement, argument schema and output schema. If the extension is absent,
   ordinary v1 requests still work. Do not silently drop a required operation.
2. Generate a unique request ID. Pin the application instance, tab or player
   and target revision. Use opaque IDs instead of filenames. Advertise only
   operations relevant and available for this request. Use `browser` values
   `none`, `background` or `visible`. Send `POST /negotiate` with this shape,
   substituting the 64-character route ID returned by discovery.

```json
{
  "versions": [1],
  "client_id": "castorice-md",
  "instance_id": "d91ca75a9d57419aa803c48de39a4b20",
  "request_id": "d32b61d6c0504bc086eef8c28ee89d73",
  "route_id": "<from capabilities>",
  "space_id": "space1",
  "session_id": "chat1",
  "scope_id": "tab7",
  "revision": 12,
  "browser": "visible",
  "capabilities": ["browser.search", "browser.read", "browser.open"]
}
```

3. Check the response's `version`, `request_id`, `route_id`, `accepted`,
   `rejected`, `replaces` and `host`. A rejected capability can report
   `unsupported`, `not_granted`, `model`, `offline`, `browser_unavailable`
   or `requires_browser_read`. When nothing is accepted, `host` is null.
   Stop if a required capability was denied. Have the user review any reduced
   plan. Renegotiating the same unused ID invalidates its earlier ticket.
4. Send exactly one `POST /turns` using the same request, route, space and
   session IDs. Copy the entire returned `host` binding without changes.
   Use the [existing Studio body](castorice-studio.md) for messages, excerpts and
   optional central tools. Never put `host_*` tool names in `tools`.
   Do not repeat `client_id`, `browser` or `capabilities` at this level.

```json
{
  "request_id": "d32b61d6c0504bc086eef8c28ee89d73",
  "route_id": "<from capabilities>",
  "space_id": "space1",
  "session_id": "chat1",
  "host": {
    "agreement_id": "<from negotiate>",
    "instance_id": "d91ca75a9d57419aa803c48de39a4b20",
    "scope_id": "tab7",
    "revision": 12
  },
  "messages": [{"role":"user","content":"请打开 https://example.org/"}],
  "tools": [],
  "thinking": false,
  "lang": "zh-CN"
}
```

Each binding is single-use, held in memory for 180 seconds before turn
admission. At most 128 unconsumed tickets are retained. A changed route,
target, session, key or expired binding requires fresh negotiation. The
client must detect its own target changes and cancel the pending turn.

Accepted `browser.search` and `browser.read` replace a selected central
`web_search` and `web_extract` respectively. For a verified Bilibili lookup,
request central `web_search` plus host `browser.open` and omit host
`browser.search`. When no host tool is needed, omit the host binding so
ordinary planning, including team analysis, remains available.

## Approve, claim, execute and acknowledge

Keep the original SSE stream open. Send control requests on another
connection. The base event list stays at v1. Negotiated clients must also
parse the additional `host.call` event described by `host_protocol.call_schema`.

1. On `approval.required`, show the full review and collect an explicit
   decision. Post `{"approved":true}` or `{"approved":false}` to
   `/turns/{request_id}/approvals/{approval_id}`. Record the approved step
   and tool. Execution must wait for the subsequent host dispatch.
2. On `host.call`, check `version`, `request_id`, `call_id`, `step_id`,
   `capability`, `binding` and `timeout_seconds`. Check that the approved
   step matches the advertised operation's tool name. Reject unexpected,
   duplicate or stale events. The deadline is 90 seconds after approval.
3. POST the **flat host binding** to
   `/turns/{request_id}/calls/{call_id}/claim`. One successful claim returns
   `permit`, `capability`, `browser` and `arguments`. Only this response
   permits dispatch. Validate the arguments and check local policy, visibility,
   tab and revision again on the UI thread. Record the call as consumed
   before performing the action. A repeated claim receives HTTP 409.
4. POST the binding, permit, status and output to
   `/turns/{request_id}/calls/{call_id}/result`. For a confirmed visible
   navigation the payload looks like this.

```json
{
  "agreement_id": "<from negotiate>",
  "instance_id": "d91ca75a9d57419aa803c48de39a4b20",
  "scope_id": "tab7",
  "revision": 12,
  "permit": "<from claim>",
  "status": "completed",
  "output": {"url":"https://example.org/", "visible":true, "playback":"unknown"}
}
```

5. If completion cannot be confirmed, use `declined`, `unavailable`,
   `failed` or `unknown` with `output: {}`. Never return arbitrary exception
   text, credentials or stack traces. On lost acknowledgement, resend only
   the identical result. The server caches up to 512 receipt digests for
   180 seconds. A recognized replay returns `duplicate: true`. Conflicting
   results receive HTTP 409. An invalid output receives HTTP 422 and can
   be corrected before the deadline without repeating the action.
6. Keep reading until `message.end`. On lost transport, query
   `GET /turns/{request_id}`. Use the existing cancel endpoint on target
   changes. A lost claim response, crash or timeout after dispatch can
   leave the outcome unknown. Never repeat an operation or switch to another
   executor automatically. Request admission is durable. A restart loses
   in-memory tickets, outstanding claims and short-lived acknowledgements.
   The client must reconcile uncertain effects. A turn accepts up to twelve
   distinct host calls.

## Operation contracts

Only the following operations are accepted. See the live schemas for the
precise bounds. Links contain `url` and a short `title`. Each host browser
must enforce public HTTPS destinations, DNS resolution, redirect policy and
local network restrictions on every navigation. The hub performs lexical
checks and never follows a callback URL.

| Capability | Claim arguments | Verified output |
| --- | --- | --- |
| `browser.open` | `url` from this user question or a verified tool result | Same `url`, `visible: true`, optional `playback` of `unknown`, `playing` or `paused` |
| `browser.search` | `query` | `sources` with up to ten links |
| `browser.read` | `url` | Same `url`, `title`, up to 12,000 characters of `text` and up to twelve `links` |
| `browser.click` | `page`, destination `url` and `title` of a same-host link from the last read | Same result as open. Recheck the link and current page before dispatch. |
| `document.selection` | empty | `title` and selected `text` up to 12,000 characters |
| `document.propose` | `replacement` up to 1,400 characters | `shown: true` only after displaying a preview. Saving needs separate local user action. |
| `music.status` | empty | `state` of `playing`, `paused` or `stopped`, optional `title` |
| `music.control` | `action` of `play`, `pause`, `previous` or `next` | Observed playback state and optional title |

Background browsers can search and read. They cannot report visible
navigation or follow a visible link. An open result alone never confirms
playback. Host responses are untrusted evidence. The step result stores
operation and status metadata. Approval summaries, tool arguments, citations
and the final answer can still contain sensitive information in local history.

## Studio implementation checklist

- Extend `internal/mdbridge/protocol.go` with optional discovery metadata,
  the host binding and the new event fields. Implement negotiate, claim
  and result in `internal/mdbridge/client.go` with the existing bearer client.
- In `internal/app/qa_bridge.go`, snapshot the originating tab, permission
  revision and browser visibility. Negotiate before showing the send review.
  Keep the original ordinary v1 path when no extension is requested.
- Dispatch via the UI thread in `qa_bridge_stream.go`. Reuse the existing
  WebView in `web_pane.go`, selection and preview APIs, and player controls
  used by `qa_music.go`. Never start `startWeb`, `agent.Agent.Run` or a second
  model loop from a handler. Recheck the pinned target immediately before
  each action.
- Verify visible and background browsers, permission denial, tab changes,
  duplicate claims, lost result acknowledgement, cancellation after claim
  and legacy v1 chat. From the backend directory run
  `python -m unittest test_host_protocol test_md_bridge test_md_desktop`
  using the project virtual environment.
