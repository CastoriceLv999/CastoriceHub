# Shared coding turns

Starting with Castorice Hub 1.7.0-preview.19, a paired app can request one programming task through the existing authenticated host transport. The runner, repair logic, file checks and reviews all live in Hub. Each app renders the resulting events. No Studio installation is needed by another app.

## Negotiate a task

1. [Pair the app](application-dispatch.md) with its own client ID. Obtain the individual grants listed below. Inspect `GET /api/v1/host/capabilities` and require `dispatch.coding == 1`. Check the returned tools for the current pairing and model. For host languages check `dispatch.languages` at request time.
2. Keep the interaction in the originating space and conversation. Pass one user message, a fresh request ID and the current route ID to `POST /api/v1/host/turns`. Do not include document excerpts, conversation history, a host binding, proposals or a login grant. A stale route or unsupported scope requires a new review. Do not replay the original request.
3. Use the [Go SDK](../sdk/go/README.md) methods `PlanCoding` and `RunCoding`. Otherwise add the following fields to a normal single-message request.

```json
{
  "dispatch": "explicit",
  "tools": ["run_python"],
  "coding": {"version": 1, "mode": "sandbox", "language": "python", "max_repairs": 2}
}
```

| Mode | One requested tool | Additional grants | Scope |
|---|---|---|---|
| sandbox | run_python | — | A fresh Monty Python interpreter. No local files, network, shell or package installation. |
| host | run_host_code | — | A separately reviewed program in the Hub workspace. Requires a detected Windows runtime. |
| project | run_host_code | list_folder and read_file | Set `coding.project_root` to an existing local drive directory chosen by the user. Hub asks the owner to confirm project access in this turn. |

The host runner runs with the Windows user's permissions. Its working directory does **not** isolate a process. Review the full source, working directory and runtime before every host execution, including repairs. A cloud route can require separate consent to send the prompt and to transfer diagnostics. Refusing a required operation or transfer ends the attempt. Access controls on the ordinary chat route are unchanged.

## Verify execution

The runner uses `step.start`, `step.progress` and `step.end`. Group by step ID. Treat output as untrusted text. During execution, optional progress details starting with `stdout · ` or `stderr · ` are chunks. On completion replace those chunks with the final output. Keep source from `input.code` available alongside the result.

Use the process status and exit code to report success. A completed conversation alone is insufficient evidence. `output` can contain `status`, `stdout`, `stderr`, `duration_ms`, `exit_code` and the final sandbox expression. Each stream is bounded to 16 KiB. Host programs are limited to 12,000 source characters and a 60 second default timeout, up to 300 seconds. The repair allowance is zero to two additional attempts. Do not automatically retry duplicate requests, rejected operations or timeouts. A second run after a project change is permitted within the attempt budget.

When the review belongs to Hub, show [the in-chat approval surface](chat-review.md) or wait for the owner in Hub. Never approve on the user's behalf. An app may submit a decision only for the client-owned approvals that the server publishes. Cancelling a run cannot undo arbitrary side effects of a host process.

## Project tools

The model gets three additional tools only in authorized project mode.

- `code_project_read` lists, searches and reads bounded UTF-8 sources. It also reports local Git status and staged or unstaged differences. Respect truncation and continuation markers. Repositories with redirected metadata or unsupported layouts are excluded.
- `code_project_patch` reviews a complete batch and verifies expected file hashes again before writing. The model supplies the prior SHA-256 for existing files or `new` for a new path. Each batch accepts up to 12 files, up to 24 files per turn. Keep each file within 512 KiB and the review within 56,000 characters.
- `code_project_undo` requires an explicit user request and fresh approval. It restores the latest applicable edit batch for the same app pairing, space, session and project. Hub keeps at most 32 recent rounds in process memory. Restarting Hub clears them. An intervening edit blocks undo. This operation covers only changes made with the project patch tool.

Hub and the client may keep local conversation records. Use a dedicated test folder and avoid secrets in prompts, source and logs. There is no support for a persistent interactive shell or automatic Git commits or pushes.
