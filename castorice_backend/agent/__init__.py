"""Castorice agent engine.

- `events`: event protocol v1, streamed to the UI as Server-Sent Events.
- `tools`: the tool registry: names, labels, risk, approval policy, handlers and renderers.
- `engine`: one agent turn on Pydantic AI (decision D6), with the loop controls of section 6.1.
- `api`: the `/api/v1/agent` endpoints.
- `text`: user-facing strings in zh-CN and en-US.

Only `engine` imports Pydantic AI. `api` imports `engine` on the first agent request,
because loading Pydantic AI adds about 1.8 s to backend startup.
"""
