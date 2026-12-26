# Castorice Studio external Agent integration

Independently paired applications can also use [hub tool dispatch v1](application-dispatch.md).
Follow its approval and capability rules for desktop, host code and MCP operations.
The legacy manual key retains the behavior below.

For client-executed browser, document and music operations, see the
[host negotiation and Studio adapter guide](host-protocol.md). Omit the
host binding to retain the original behavior described below.

For the implemented automatic planning, on-device and hybrid policies,
approval previews and worker cards, see the [Studio handoff](castorice-studio-team.md).
The same paired request schema applies. The execution policy controls which
tools are available. Hybrid mode requests approval before each media job.

**Studio client task** — Add an optional external Agent mode for ordinary questions.
Leave the built-in mode working. Make the choice before Studio constructs its model
provider, takes an Ollama slot, generates a summary or starts its tool loop.
One click starts **one** Castorice turn. Studio owns the editor, tool permissions
on the document side, and the user interface. Castorice owns model routing,
planning, tool execution, cost caps, approval state and the final response.

## Set up a connection

New native clients can use the [automatic pairing handoff](local-pairing.md#studio-integration-handoff)
for independent, revocable grants. The following steps describe the
legacy shared credential flow, which remains available.

1. Run an updated Castorice Agent instance. In **应用设置 → 模型与功能** choose
   and save the Agent model. In **应用设置 → Studio 接入** choose tools, enable
   pairing and copy the new credential. Pairing starts disabled. Only the
   verifier is retained by the server. A replacement key disconnects the old
   client and prevents it from retrieving earlier requests.
2. Use the root below. Keep the application running. A desktop build exposes a
   stable proxy while its internal backend port varies. Development and desktop
   data directories can have different credentials and models.

| Environment | External Agent root |
| --- | --- |
| Desktop | `http://127.0.0.1:18573/api/v1/md` |
| Development | `http://127.0.0.1:8000/api/v1/md` |

3. In Studio, add a separate credential field and store the credential with
   Windows DPAPI. Keep it out of conversation exports, cloud model settings,
   diagnostics and logs. Use a dedicated HTTP client with proxies and redirects
   disabled. Restrict the destination to loopback. Send
   `Authorization: Bearer <pairing-token>` on every call below, and
   `Content-Type: application/json` on requests with bodies. Never attach the
   bearer credential to links, generated media or model endpoints.
4. Test with `GET /capabilities` relative to the external Agent root. It
   returns version 1, event protocol 1, `provider`, `model`, `loopback`,
   `configured`, `route_id`, `tools`, `tool_info`, `limits`, `events`,
   `request_schema` and `event_schema`. The schemas are generated from the
   live Python types. This call does not run a model. A configured Ollama
   route can still have an unavailable server or missing model.
5. Show the destination and authorized tools before sending. A loopback address
   describes the next connection only. Ollama can relay requests, and web,
   image and video tools can use paid cloud services. Require the user's
   consent for the actual destination and data. Refresh capabilities on
   changes. A changed route requires review instead of an automatic retry.

Anyone with the pairing key on the same computer can start requests and
submit decisions for this pairing. Only pair a trusted client. Studio must show
the user an approval card and wait for an explicit choice. The key is for
this integration only. The application remains a single-user desktop app,
with one backend worker. Keep all ports on loopback.

## Start exactly one external turn

Suggested Studio entry point is `internal/app/qa.go`, in `askWithSource`.
Dispatch external ordinary questions **before** built-in provider validation,
`agent.Agent.Run`, selection-to-tool conversion, retries or native Ollama
scheduling. External mode should work without a separate Studio model key. Use
Studio's existing UI thread dispatch to apply events to the originating tab,
space and turn. Preserve the built-in path for users who select it. Keep
summary, translation, OCR, writing and other specialized workflows on their
own explicit paths until they have separate integration tests. Do not run
them behind an ordinary question. Never silently fall back to another engine.

`POST /turns` returns an SSE stream. Replace the sample route ID with the
value from capabilities. Generate a fresh request ID for a new user action.

```json
{
  "request_id": "b21bee1da573463c8751b57ec74cae7c",
  "route_id": "0000000000000000000000000000000000000000000000000000000000000000",
  "space_id": "s_88b3",
  "session_id": "thread_2a79",
  "messages": [
    {"role": "user", "content": "下次会议是哪天？请注明来源。"}
  ],
  "context": [
    {"id": "ref1", "title": "会议纪要", "text": "下次会议定于 2027-01-15。", "page": 3}
  ],
  "tools": [],
  "thinking": false,
  "lang": "zh-CN"
}
```

| Field | Contract |
| --- | --- |
| `request_id` | Required. 16–96 ASCII letters, digits, underscore or hyphen. Use a random UUID without braces. Persist *before* sending. |
| `route_id` | Required. Opaque value from capabilities, bound to the selected model, endpoint and access revision. |
| `space_id`, `session_id` | Required. Stable opaque identifiers, each 1–96 ASCII letters, digits, dot, underscore or hyphen. Generate a new session ID for a new chat. Hash arbitrary local names before sending. |
| `messages` | 1–100 non-empty text messages with role `user` or `assistant`, ending in `user`. Include prior text needed for this turn. Session identity carries approval state, not a reloaded model transcript. |
| `context` | Optional. Up to 32 excerpts with unique opaque IDs using the space ID syntax. Each needs a title of 1–240 characters and text. Optional page is one-based. |
| `tools` | Optional list of authorized tool names for this turn. Defaults to none. Use the intersection of user selection and capabilities, including dependencies listed in `tool_info`. The server rejects any unauthorized name or dependency. |
| `lang`, `thinking` | Optional. `zh-CN` or `en-US`, default `zh-CN`. Thinking defaults to true and depends on the chosen model. |

Requests are limited to 2 MiB, 64,000 characters per message or excerpt and
128,000 text characters in total. These are transport limits. Fit the actual
model window separately. Send a snapshot of user-approved text, including
unsaved text only when appropriate. Keep a local mapping from excerpt ID to
space, document, revision, block, selection, line or page. Preserve Studio's
existing boundary for linked files. Do not attach a whole space, hidden
prompts, a tool registry, uploaded file IDs, raw file paths, credentials or
the user's entire memory. The API accepts text excerpts. Studio can extract text
from PDFs and other formats locally.

The Agent records the question, answer, reasoning events, source IDs and
titles, steps, results, costs and decisions in its local SQLite history.
The request fingerprint and admission receipt are durable. Raw excerpts
are excluded from the stored user prompt, but the model and tools can
quote them in answers, steps or generated outputs.

## Stream and controls

Use a cancellable Go request context. Allow long gaps for tool calls and
human decisions. Support SSE frames larger than the Go scanner default
of 64 KiB. A frame contains `event: <type>`, one UTF-8 `data:` JSON line
with the same `type`, then a blank line. Decode across arbitrary TCP
boundaries. Use the live event schema for exact field types.

| Event | Client action |
| --- | --- |
| `message.start` | Store the server's `message_id` and `conversation_id` as metadata. Keep using the original request ID for controls. |
| `text.delta`, `reasoning.delta` | Append `text` to separate buffers. Keep reasoning out of history sent to the model. |
| `step.start`, `step.progress`, `step.end` | Update by `step_id`. Show the tool, label, status, progress and summary. Never execute a step from this stream. |
| `approval.required` | Show tool, arguments summary, estimated cost when present and exact choices. Keep reading SSE while a second HTTP request carries the user's decision. |
| `citation` | Associate `[c1]` etc. with this turn's `id`. The document `file_id` of `md:ref1` resolves to Studio's saved anchor for `ref1`. Verify the revision before jumping. Validate web URLs. |
| `artifact` | Read `artifact_id`, `kind`, `uri`, `title`. Charts are base64 JSON data URIs. Resolve `/uploads/...` against the same server origin. Check type and size, never execute HTML or arbitrary URI schemes. |
| `usage`, `error`, `message.end` | Show tokens, requests, cost/currency and errors. Terminal statuses are `completed`, `incomplete`, `cancelled`, `failed`. A closed stream alone does not mean success. |

All paths below are relative to the external root. Use the originating
space and chat for controls even if the user changes tabs.

| Method and path | Behavior |
| --- | --- |
| `POST /turns/{request_id}/approvals/{approval_id}` | Decline with `{"approved":false}`. Plain approval uses `{"approved":true}`. Send `{"approved":true,"scope":"session"}` only when offered. Studio cannot grant permanent folder access. |
| `POST /turns/{request_id}/steer` | Send `{"text":"Compare only 2026."}`. When `queued` is false offer a new turn without sending automatically. |
| `POST /turns/{request_id}/cancel` | No body. Request cancellation and allow the stream to finish. On transport failure cancel the local request too. A submitted cloud video may continue and incur a charge. |
| `GET /turns/{request_id}` | Get `request_id`, `message` and `tasks`. Inspect `message.status`, `content`, `steps`, `citations`, `artifacts`, `approvals`, `error` and cost fields. Video tasks can update later. Poll with backoff while pending. |

Image and video generation in hybrid mode ask each time. File tools can read existing grants in
Castorice settings if Studio has been allowed to use those tools. Other eligible
locations need session consent. The file tools cannot write. Studio should
preview proposed edits, recheck the document revision and ask the user
before writing. Never treat an answer or tool result as write permission.

## Recovery and retries

Persist the submitted request ID, local anchor map and state with each
Studio turn. After a lost response or reload, check GET before taking any other
action. Keep partial text locally until a terminal result arrives. Live
deltas are not a resumable event log.

| HTTP status | Client behavior |
| --- | --- |
| 401 / 403 | Check pairing, enabled state, tool permissions and address. Never substitute a model provider key. |
| 404 / 410 on GET | Request unknown to this pairing or history deleted. Do not regenerate automatically. |
| 409 `detail.code=duplicate` | The same request is already admitted. Use GET with the original ID. The `Location` header is relative to the server origin. |
| 409 `id_conflict` | ID already used for another payload or pairing. Stop. |
| 409 `session_busy` | Wait for the active turn or let the user stop it. |
| 409 `route_changed` | Refresh capabilities and confirm the changed destination or access before sending. |
| 409 on approval or steering | The turn or decision expired or was handled. Refresh the result. |
| 400 / 413 / 415 / 422 | Check model configuration, size, content type and JSON schema. |
| Disconnect or 5xx | Reconcile with GET. Leave uncertain outcomes pending user review. Never run a built-in fallback. |

SQLite stores the admission receipt and initial messages in one transaction
before execution. Only one turn per ID can start in this data directory,
including after restart or history deletion. A fresh ID is a new task.
This does not guarantee exactly-once execution inside a remote provider.

## Optional Chat Completions compatibility

Use the parent `/api/v1` base and the same bearer key for `GET /models`
and `POST /chat/completions`. Both aliases use the configured Agent model.
`castorice-chat` offers no tools. `castorice-agent` may use authorized
web search and page reading. Set `tool_choice: "none"` to disable both.
Send a stable `Idempotency-Key` with the request ID syntax for retry
protection. Without this header each call gets a new ID.

Both aliases accept plain text and `stream: true` or `false`. System and
developer content is treated as reference material. The server ignores
advertised functions and emits no tool calls. Streaming success ends in
`finish_reason: "stop"` and `[DONE]`. This subset excludes Responses,
images, approvals and step progress. Do not run it alongside a native turn.

## Studio acceptance checklist

- A fake server sees one POST for one click. Assert zero Studio model calls,
  local Agent steps, summary requests or fallbacks.
- Test double-clicks, timeouts and reload. Recover by ID. Check that
  repeated frames or late responses never create duplicate work.
- Test approval, denial, expiry, stop while waiting, late video results,
  a blocked tool, and a route change after preparing an excerpt.
- Test an unsaved selection, identical titles, a modified original, an
  out-of-scope linked file, and two spaces reusing a session name.
- Check [HTTP tests](../castorice_backend/test_md_bridge.py) and
  [desktop proxy tests](../castorice_backend/test_md_desktop.py) for
  executable examples. Run `.\scripts\test.ps1 -Build` in this repo.
  For the optional local citation check set `CASTORICE_LIVE_MD=1`
  and run `..\.venv\Scripts\python.exe -m unittest test_md_desktop`
  from `castorice_backend` with local Ollama and `qwen3.5:4b` installed.
