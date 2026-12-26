# Castorice Studio integration with automatic delegation

**Agent backend implemented. Studio client handoff.** Use the paired v1 transport
in [castorice-studio.md](castorice-studio.md). The contract below supersedes earlier
proposals for a client-controlled team mode.

## One external turn

Keep the early external branch in `internal/app/qa.go` in `askWithSource`.
One confirmed question starts one `POST /turns`. Keep the current request
schema, user text including line breaks, stable local anchors and the request
ID persisted before sending. Do not add a mode, a `team` field, a worker
count, a task list or a `/team` shortcut. Extra request fields are rejected.
Studio must never start its own model, schedule Ollama, execute a streamed tool,
assign a name or produce a second summary for the same turn.

Keep built-in mode and specialist actions independent. Use the existing
loopback client with its paired credential and route checks. The desktop
root is `http://127.0.0.1:18573/api/v1/md`. The development root is
`http://127.0.0.1:8000/api/v1/md`. The Chat Completions compatibility endpoint
is text-only and bypasses automatic delegation.

## Discovery and destination review

First check whether `execution.strategy` is `adaptive`. In that case follow
[adaptive routing](adaptive-routing.md#application-integration). The original
hybrid review policy described below applies when that marker is absent.

The Studio bridge receives a filtered view of the Agent capability registry.
Only paired tools allowed on the current route appear in `tools` and
`tool_info`. The optional `state`, `implementation` and `confirmation`
fields in each tool record describe availability and review requirements.
Keep using `compat_tools` for the text-only transport. Host execution,
desktop controls and the machine language inventory are private to the
native client. An effective tool change can invalidate the cached
`route_id`. Refresh discovery after `route_changed` and show the updated
destination before a new request.

`GET /capabilities` keeps protocol 1 and adds the optional `execution`
object. The existing `model` and `provider` fields describe the primary
model. Possible values for `execution` follow.

```json
{"mode":"local","review":null,"offline":false,"external_tools":true,"public_search":true}
```

```json
{"mode":"local","review":null,"offline":true,"external_tools":false,"public_search":false}
```

```json
{"mode":"hybrid","review":{"model":"qwen4-35b-a3b","host":"dashscope.aliyuncs.com","approval":"once","scope":"previewed_text"},"offline":false,"external_tools":true,"public_search":false}
```

In hybrid mode `review` is null if no review key is available. The host is
the configured destination, not a URL for Studio to contact. Display this
information read-only during the existing privacy review. Only the Agent
settings select the policy. On older backends without this metadata keep
the original route disclosure. A changed route requires a fresh review,
including when the policy or cloud review destination changes. No automatic
resubmission on 409.

- **On-device** uses local Ollama inference and local document retrieval.
  Consult `execution.offline` and `tools` to decide what can go online.
  When `public_search` is true, paired and selected search and page reading
  tools require confirmation for each outbound query or URL. The Agent uses
  Bing, Bilibili or the requested web host without a cloud inference call.
  The chat compatibility endpoint cannot present approvals, so it offers no
  such tools on-device. Browser launches remain outside Studio's tool grants.
  Offline mode disables all Agent network tools and cloud review. Refresh
  capabilities after a route change.
- **Hybrid** keeps planning, worker inference and synthesis local. Authorized
  web research may require a separate approval. A successful automatic team
  run can request a single paid DashScope pass to independently check its
  reports. Only the previewed user-data payload goes to the reviewer. Reports
  can contain information from selected documents. A denied or timed-out
  review leaves local synthesis available. A failed cloud review is reported.
- Request only tools the user selected from `capabilities.tools`. The
  isolated Python tool `run_python` is available only when paired and selected.
  Host execution is excluded. `tools: []` means no worker or leader tools.
  Cloud model review is a separate one-time decision, never an implicit tool
  grant. Nothing in an excerpt or prior message authorizes extra access.
- For a named local folder, request both `list_folder` and `read_file` when
  paired and selected. Preserve the user's location in the current question.
  A quoted absolute path to one file can use `read_file` alone. Do not expand
  the directory in Studio. The Agent resolves locations, obtains any needed
  approvals and shares a bounded listing with local workers. A file step and
  a plain approval may precede the plan. Send `{"approved":true}` to approve
  that location once. The grant expires with the parent turn. Studio cannot save
  it permanently. A denial cancels the file task. Keep citation IDs on every
  worker card even when several workers share one citation.
- Multiple assignments can be queued before a slot is available. A worker's
  first progress update indicates it has started. A dependent can start
  while an unrelated task is still running. Derive the active count from
  progress and completion events instead of counting all open cards. No
  change to the request schema is required.

## Studio implementation checklist

All paths below are in the CastoriceStudio Go repository.

| File | Changes |
| --- | --- |
| `internal/mdbridge/protocol.go` | Leave Request unchanged. Add nullable execution metadata to Capabilities. Decode `input` and `output` as `json.RawMessage` in both Event and Step. Preserve embedded Usage fields with token JSON tags. Decode only the relevant tool-specific shape. |
| `internal/app/qa_bridge.go` and `qa_bridge_view.go` | Keep review and submission. Display possible destinations and billing. Show only authorized tools. A single question can produce either ordinary text or several cards. |
| `internal/mdbridge/state.go` | Merge start, progress and end by request ID plus step ID. Retain input on updates without it. Keep separate attempts, even with a reused name. Use the same representation for GET recovery. |
| `internal/app/qa_bridge_stream.go` | Reuse the existing SSE reader, UI dispatch, controls and restoration. Persist worker metadata and reports with the originating turn. Keep arbitrary tool payloads and raw excerpts out of exports. |
| `internal/app/qa_bridge_view.go` and `chat_avatar.go` | Display each subtask as a card. Show avatar, name, task, dependency numbers, attempt, current detail and terminal status. Expand for plain-text output. Append only the leader's text deltas to the final answer. |

## Reading the stream

The ordinary SSE envelope, approval IDs, citation IDs and terminal event
are unchanged. Dispatch using the tool on `step.start`. Progress and end
carry the matching `step_id`. Additional tools seen in the stream are
display concepts. Never include them in `Request.Tools`.

| Step tool | Display |
| --- | --- |
| `plan` | Planning. On end, `input.count` is the number of planned jobs. Zero means direct handling. A simple request can omit the planning step entirely. |
| `subtask` | Input contains `agent`, `parent`, `task`, `index`, `after`, `attempt`, `kind` and `location`. Read `detail` on progress. On end read status, summary and output. A worker's approval can carry this step ID and the name of the actual tool. |
| `dependency` | Work skipped after a prerequisite failed. Display its label and reason. No member was assigned. |
| `replan` | The local planner is refining a failed task. Retain the original attempt. The new attempt keeps its logical index but gets a new step ID. |
| `cloud_review` | Show the destination and the complete approval preview. The result is a supplemental review. Wait for Castorice's final text. |

For `approval.required` keep reading SSE and show all of
`arguments_summary` as inert text. Existing paired clients receive no
choices for a one-time decision. Use `{"approved":true}` or
`{"approved":false}` on
`POST /turns/{request_id}/approvals/{approval_id}`. Send no scope for
review. Never auto-approve. Cancellation uses the parent request ID.

For hubs advertising `team_protocol.version == 1`, use the [team catalog and observer protocol](team-protocol.md).
For older builds use only allowlisted local portraits for Castorice, Hyacine, Cyrene,
Denia, Denia·Dark, Robin and Evernight. Copies are in the Agent workspace
at `castorice_vue/public/avatars/team/<name>.gif`, excluded from Git.
Reuse Studio's bounded animated thumbnail decoder, cache assets, animate visible
cards only and fall back to initials on missing or oversized images.
A name from the wire must never become an arbitrary path or URL.
Keep these portraits separate from Studio's existing user avatar.

## Example request and selected SSE data records

Replace the example route ID with the currently reviewed one. Generate a
new unique request ID for each new user action. The exact plan and names vary.

```json
{
  "request_id": "c1ec386266fd46ccb9e39b92113dbc57",
  "route_id": "0000000000000000000000000000000000000000000000000000000000000000",
  "space_id": "space_1",
  "session_id": "thread_1",
  "messages": [{"role":"user","content":"请全面审查这份预算，核算金额并检查总额是否一致，再分析设备验收风险。注明来源。"}],
  "context": [{"id":"r1","title":"预算","text":"设备 700 元，差旅 250 元，申报总额 1000 元。设备验收环节没有安排检查。"}],
  "tools": [],
  "thinking": false,
  "lang": "zh-CN"
}
```

```jsonl
{"type":"step.start","step_id":"plan_1","tool":"plan","label":"正在分析任务依赖"}
{"type":"step.end","step_id":"plan_1","status":"completed","summary":"已安排 2 项工作","input":{"count":2}}
{"type":"step.start","step_id":"worker_1","tool":"subtask","label":"等待模型","input":{"agent":"Robin","parent":"Castorice","task":"核算预算","index":1,"after":[],"kind":"compute","attempt":1,"location":"local"}}
{"type":"step.progress","step_id":"worker_1","detail":"正在分析"}
{"type":"step.end","step_id":"worker_1","status":"completed","summary":"已完成","output":"分项合计 950 元，差额 50 元 [c1]。"}
```

## Recovery and acceptance

- A short lookup and a complex review use identical request fields. Assert
  one POST, zero Studio model calls and one final answer. Exercise a multiline
  request without interpreting line breaks as assignments.
- Six active names are unique across web and paired Studio turns. A later
  assignment waits for an available member. More than six sequential jobs
  and reuse across retries are valid. A plan has at most 12 jobs and four
  dependency levels. Do not assume the number of visible steps equals the
  number of completed jobs.
- Test interleaved progress, skipped dependencies, approval and denial,
  policy changes, cancellation, partial failure, switching tabs and missing
  avatars. A failed step does not end the turn.
- On disconnection use `GET /turns/{request_id}`. Cards are under
  `message.steps` using `id` as the step key. The separate `tasks` array is
  for background media jobs. Handle missing values and shortened
  `{"truncated":true,"preview":"..."}` objects. Never replay a POST to
  recover. Map citations such as `md:r1` back to the originating revision.
- Use fake paired HTTP fixtures in Go tests. Finish with a local Ollama
  smoke test using synthetic excerpts. No paid request is needed.
