# Hub tool dispatch for independently paired applications

Hub 1.6 adds [owner-bound native confirmation](native-review.md) for Windows. An omitted automatic scope may trigger a single target-specific launch proposal without granting a general tool. Explicit empty scopes stay empty.

Use [local pairing](local-pairing.md) and keep the old manual connection available for older installations. One user action creates one Agent turn. The hub owns inference, tool selection, installation, actions and the final answer. The caller renders progress and implements only the [host operations](host-protocol.md) it offers.

The implementation uses the existing turn engine. It follows the approach of [Pydantic AI toolset filtering](https://github.com/pydantic/pydantic-ai/blob/main/docs/toolsets.md#filtering-tools) and separates installation from execution as in [Docker MCP Gateway](https://github.com/docker/mcp-gateway/blob/main/docs/feature-specs/dynamic_servers.md). It adds no gateway process.

## Studio integration checklist

For worker identities, optional GIFs, dependencies, live observers and history
recovery, see [team protocol v1](team-protocol.md). Subscribe to the original
request without creating an additional turn.

1. Request the exact tool names through `POST /api/v1/host/pairings/start`. A short code grants conversation access and only the permissions the user selects. The owner can change them later in **应用设置 → 应用接入**. A reconnect never adds permissions.
2. Verify the saved hub and fetch `GET /api/v1/host/capabilities` with the application bearer. Check `dispatch.version == 1` before using these features. If absent, keep the original explicit protocol. Manual keys and Chat Completions retain their previous scope.
3. Generate a unique request ID, pin the returned `route_id`, and send one POST to `/api/v1/host/turns`. Disable Studio's own tool loop for this action. Select the smallest suitable list of tools. An explicit empty list always excludes Hub tools. Omitting the list in auto mode can use the owner-approved common defaults on Hub 1.5 and newer. See [common permissions](common-permissions.md) for the exact conditions.
4. Render SSE until `message.end`. For `step.progress` with `review_at: "hub"`, show the localized `detail` and tell the user to open **Castorice Agent → 应用接入**. When minimized to the tray, open the hub window first. Keep the stream open. Each decision can take up to ten minutes. Do not POST approval on the user's behalf.
5. Handle ordinary `approval.required` and `host.call` through the existing protocol. If a client provides a visible negotiated `browser.open`, it takes precedence over `open_url`. A hidden browser cannot receive visible navigation. Omit `open_url` when the user wants only embedded navigation. A host binding bypasses automatic MCP selection. Send standalone code, app exit and explicit MCP operations without that binding.
6. On disconnect query `GET /api/v1/host/turns/{request_id}`. Do not execute again. To stop, POST to the request's `/cancel` endpoint. Cancellation cannot undo completed effects. A 401 requires checking the pairing, 403 means unavailable permissions or a hub-only decision, 409 requires checking the error code and existing request or refreshing capabilities. Resolve invalid input before starting another turn.

## Choosing tools

For `execution.strategy == "adaptive"`, follow [the hybrid consent contract](adaptive-routing.md#application-integration).
The caller may need to wait for a cloud inference decision before the first model request.

For ModelBest check `provider == "modelbest"`, `execution.destination` and
`execution.tools_verified` on every new turn. See [cloud configuration](standalone-hub.md#modelbest-cloud).
If verification is missing, allow chat with an empty tool list and offer to open the hub settings.

| Capability | Application behavior |
| --- | --- |
| `tools`, `tool_info` | Ready explicit names, titles, dependencies and confirmations. Use `dispatch: "explicit"` (the default). |
| `dispatch.auto_tools` | Upper bound for `dispatch: "auto"`. Selection is confined to the submitted subset. Include required dependencies in both grants and the request. |
| `dispatch.semantic` | Semantic routing is enabled on the hub. Standard selection and direct language or exit detection also work when semantic routing is off. |
| `dispatch.intent_catalog` | Built-in MCP methods eligible for intent recognition, including missing or disabled tools. Catalog membership alone cannot execute a tool. |
| `dispatch.mcp_setup` | The application can propose setup for an eligible missing method. Grant `allow_mcp_setup` separately at pairing. Never put that grant in a turn's tool list. |
| `dispatch.languages` | Host language status when authorized. Check both installation and current availability. |

New desktop, host code and MCP tools support local Ollama or the official [pure cloud route](standalone-hub.md#model-modes). Cloud inference requires separate review of each local result before sending it to the model. MCP methods in cloud mode require explicit selection. Full offline mode excludes browser navigation, host code and MCP. Ordinary file, chart, web and sandbox permissions retain the previous rules. For requests involving the new tools, send the instruction as the final user message. The hub ignores prior messages and rejects attached document excerpts for these turns.

- Desktop tools include `search_apps`, `launch_app`, `close_app`, `open_folder` and `open_url`. App exit requires a direct user request. Each action needs a hub decision, even when the native Agent has a saved launch grant. Multiple matching targets require selecting one.
- Use `run_python` for isolated Python. Use `run_host_code` alone for explicit host execution with Windows account permissions. Auto can select a single named execution language such as Java or C++. Python and PowerShell require explicit selection for host execution. Review the complete code in the hub.
- Explicit MCP tools must belong to one service. Include `mcp_read` with `mcp_click` or `mcp_refresh`. Automatic execution of ready methods requires the hub's MCP routing switch. A missing supported package can trigger separate installation, temporary activation when needed, and action approvals. No permanent activation is granted. Custom MCP methods are explicit only. Use the exact `ext_...` identifier returned to the client. A changed endpoint or method definition requires a new grant.

## Example

After requesting `mcp_displays` and optionally `allow_mcp_setup`, check that the first is in `dispatch.auto_tools`. Substitute the current route and a fresh request ID.

```json
{
  "route_id": "<route_id from capabilities>",
  "request_id": "397074495ac64b1a92a877cc21b92278",
  "space_id": "md-workspace",
  "session_id": "conversation-1",
  "dispatch": "auto",
  "tools": ["mcp_displays"],
  "messages": [{"role":"user","content":"查看我的显示器分辨率"}]
}
```

The [reference client](../scripts/host_client.py) accepts a verified link and a callback returning the current scope and revision. Run it on a worker thread. This example declines any client-side prompts. Hub approvals remain interactive.

```python
client = HostClient(link.root, link.verify(), link.client_id, lambda: ("demo", 1), {})
try:
    ticket = client.plan("demo", "one", ["mcp_displays"])
    status = client.ask(ticket, "查看我的显示器分辨率", lambda event: False,
                        lambda event: print(event.get("detail", event["type"])))
finally:
    client.close()
```

The hub filters decisions from application result history. An application still receives tool events, inputs and results for its own turn. Pair only trusted programs. The loopback settings UI assumes a trusted Windows user session. A local program running as that user is outside this isolation boundary.
