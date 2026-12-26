# Castorice team protocol v1

The hub owns worker assignment, the six active leases, names and GIF assets. A Studio plugin can render the same team as the native Agent without launching another model or requiring its own image pack. This is a Castorice extension to [application dispatch](application-dispatch.md). It borrows agent identity and subscription ideas from [A2A](https://github.com/a2aproject/A2A/blob/main/specification/a2a.proto) and event-based UI synchronization from [AG-UI](https://github.com/ag-ui-protocol/ag-ui/blob/main/docs/concepts/events.mdx). It does not require either runtime.

## Install and maintain portraits

1. Choose one complete package. Full includes all seven GIFs and Lite uses initials. In **应用设置 → Agent 团队**, use **批量更换头像** only to install an optional custom or older portrait archive. Do not import the hub release ZIP here.
2. Each card can receive an individual GIF (up to 24 MiB), or revert to its bundled portrait. Resetting in Full restores the bundled image. Resetting in Lite restores initials. An import replaces all seven overrides. Each original GIF is kept byte-for-byte. The reader checks the seven fixed filenames, sizes, format and SHA-256 manifest before activating the pack. A digest checks integrity only. Install trusted local packs.
3. **保存显示名** changes the UI label, not the internal model identity, role count or scheduling. The hub rejects duplicate names. All paired applications can read the current labels and portraits. No app token can use the management endpoints. Preferences and content-addressed GIFs live in the hub data directory under `team-profiles`. Previous image blobs can remain there after replacements. Existing history uses the current profile for each stable ID.
4. The default release flow produces the two standalone editions. Run `scripts/build_team_pack.py` manually only for an optional bulk update. The originals and Full archive stay outside source control.

## Discovery and resources

Paths below are relative to the verified bearer root `/api/v1/host/` or the existing `/api/v1/md/` root. Use [local pairing](local-pairing.md) and the existing authentication on every request, including images. No new execution permission is needed.

| Request | Result |
| --- | --- |
| `GET capabilities` | Look for `team_protocol.version == 1`. If absent, use the original [step events](castorice-studio-team.md). |
| `GET team` | `version`, `revision`, `leader_id` and `cards[]`. Each card has `id`, canonical `name`, `display_name`, `role` and nullable `avatar`. |
| `GET team/avatars/{id}.gif?v={sha256}` | Raw `image/gif` for one exact version. Metadata includes `bytes`, `media_type`, `sha256` and a relative `path`. |
| `GET turns/{request_id}/team` | One snapshot of active or historical work. |
| `GET turns/{request_id}/team/events` | Read-only SSE for that request, independent of the initiating POST. |

Cache the catalog by hub identity and revision. Resend the quoted ETag in `If-None-Match` to get HTTP 304 when unchanged. Cache GIF bytes by hub, actor ID and digest. On 404 or 409 fall back to initials and refresh the catalog. Treat the catalog as data. Never forward a bearer to a remote URL or follow a redirect. Construct asset paths from validated IDs and hashes. Apply byte, frame and pixel limits in the client and animate visible cards only. Release animations when leaving the conversation.

Canonical mappings are `castorice`, `hyacine`, `cyrene`, `denia`, `denia-dark`, `robin`, `evernight`. Denia and Denia·Dark are distinct. Resolve historical records without an ID by exact canonical name. Always key task cards by step ID. A worker can be reassigned after it finishes.

## State synchronization

Send exactly one normal Agent turn. Start observers after `message.start`. An initiating stream already carries `step.start` with `tool=subtask` and `input.agent_id`, `input.parent_id` (leader actor ID), `agent`, `parent`, `task` and job metadata. It continues to own text, approvals, citations, cancellations and the final answer. Additional observers may disconnect without stopping that turn. Closing the initiating stream can cancel execution. Reconnecting a viewer never resumes model execution or repeats a tool.

- `team.snapshot` replaces local state. The root is `message_id`, with `leader_id`, `request_id`, `status`, `cursor` and an ordered `nodes` list. An empty list before planning or for an ordinary answer is valid.
- `team.task` carries a complete `node` to insert or replace by `node.id`. Its `parent_id` points to the root message. `after` contains logical task numbers. `depends_on` contains the actual prior step IDs. A retry has a fresh ID, the same logical index and a `retry_of` edge. Render dependencies as a graph. Never count a retry as another requested task.
- A node also has `index`, `attempt`, `agent_id`, `task`, `kind`, `location`, `label`, `detail`, `progress`, `status`, `summary`, `output` and `citations`. States include `queued`, `running`, `waiting_approval`, `completed`, `failed`, `cancelled`, `declined` and `skipped`. Skipped work can lack an assigned actor. Missing progress means indeterminate. Display output as inert text. The feed excludes model reasoning, approval tokens and approval payloads.
- `team.end` gives the terminal parent status. An already finished request can produce a single terminal snapshot followed by EOF. Persist the latest opaque SSE ID only after applying its update. On reconnect send it as `Last-Event-ID`. The live projection retains 128 changes. Missing, stale or invalid cursors receive a full snapshot. After completion or restart the hub rebuilds from SQLite. Historical outputs obey the normal storage size limits.
- A request is scoped by its pairing generation. Revocation or permission changes stop active delivery. The observer has no approval or execution endpoint. Use the original request controls only. HTTP 404 can mean a request belongs to another pairing. HTTP 410 means history was removed.

## Studio handoff

1. In `internal/mdbridge/protocol.go` add optional discovery fields and preserve the step input, output and actor IDs. Keep original step parsing for older hubs. Use JSON raw values for variable-shaped outputs.
2. Add authenticated catalog, GIF, snapshot and optional observer GETs to `internal/mdbridge/client.go`. The [Python reference](../scripts/host_client.py) implements `team`, `avatar`, `team_snapshot` and `watch_team`. Do not block the primary SSE reader while fetching GIFs.
3. In `internal/mdbridge/state.go` merge by request and step ID. Apply snapshots when reopening a conversation. Avoid appending both the observer events and original steps as duplicate work.
4. In `internal/app/qa_bridge_view.go` and the avatar renderer, bind cards to catalog entries, show local/cloud labels, current work and dependencies, and expand results on demand. Keep editor writes, one-time confirmations and final answer rendering in their existing panels.
5. Test no pack, changed aliases, repeated names across different steps, interleaved progress, revocation, restart and a dropped observer. The hub-side fixtures live in `castorice_backend/test_team_protocol.py`. The Studio UI and plugin lifecycle still need implementation in the Studio project.
