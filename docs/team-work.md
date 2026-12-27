# Team work for paired applications

Hub 1.7.0-preview.21 adds adaptive coordination to the existing application transport. The team event stream alone does not enable the feature. Check `dispatch.team_work == 1` in authenticated capabilities and pin the route for the turn. All clients, including Studio, use the same interface. No new app-wide grant is required to request a team. Running code and project tools still require their individual permissions.

## Request

[Pair your app](application-dispatch.md) and pass these fields to a normal single-message `POST /api/v1/host/turns` request. Use one new request ID. Do not retry a submitted task if a stream disconnects.

```json
{
  "dispatch": "explicit",
  "tools": [],
  "team": {
    "version": 1,
    "mode": "on",
    "max_members": 4,
    "max_calls": 8,
    "max_tokens": 8192,
    "concurrency": 2
  }
}
```

For analysis, pass a single self-contained question with an empty tool list. For [coding](coding.md), add the coding object and select its one runner instead of the empty list. Never attach host actions, earlier messages, excerpts, login grants or proposals to an enabled team. Use a new confirmation for each cloud task. Users see the model, question and multi-request limits. Cloud export of local results and one-time host approvals remain separate. A model switch, cancellation, denial or revoked grant terminates the affected work.

- `on` requests an explicit division of work for this turn. Treat it as a one-shot user choice.
- `auto` enables lightweight routing with a single response for simple tasks. `off` disables team scheduling without changing the ordinary chat scope. Omitting the entire team field preserves normal client behavior.
- Limits are 2–4 members, 1–2 simultaneous members, 4–12 requests and 2048–32768 output tokens. The defaults are shown above. Hub also applies the existing server-wide request and spending limits. The effective request count is the lower limit. Before each model request, the scheduler reserves output capacity against outstanding requests. Missing usage does not release that reservation. Input tokens incur separate costs.
- Direct ModelBest cloud inference and local or hybrid routes can advertise support. The selected cloud model must support verified tool calls for coding. Only the developer uses runner and project tools. The designer, test author and reviewer have no tools. Independent Python checks use bounded literal test inputs for named sandbox functions. An untrusted test prediction cannot become an assertion. Host source is never augmented by the test role.

## Planning and revision

Check both `dispatch.team_work == 1` and `dispatch.adaptive_team == 1` for the new behavior. Member and concurrency options are ceilings. In forced mode at least two distinct workers must submit completed reports. If the budget cannot support a pair, the turn ends incomplete. Planning failures in forced mode select two independent contributors. The controller can pick separate reasoning methods, schedule work against intact records and dependency edges, and ask for a targeted recheck when results disagree. The independent methods may finish without another synthesis call when their complete answers agree.

For programming the model defines an implementation goal and a challenge for an independent reviewer. It can schedule bounded specialist tasks before development or alongside it. Unusable test input suggestions do not stop the developer. A reviewer may ask for a second opinion, request repair for a counterexample, accept or leave an unresolved concern. Sandbox proposals still require fresh approval and consume the original repair and model budgets. Project and host runners never rerun solely on a review. Execution failures cannot be overridden by opinions.

The reviewer sees model-authored source and the user request. Process output, local check results, private files and credentials stay outside the review request. Process diagnostics follow the existing separate export confirmation. A zero exit status and an accepted review do not prove arbitrary program correctness.

The main stream emits ordered `team_revision` steps with `revision` and `reason` in step output. The final `team_budget` reports `members`, `contributors` and `revisions` alongside the existing accounting. Count unique completed actors, not nodes or retries. The first plan reports the upper bound. Preserve process exit status separately from any `validation_error` and honor incomplete, cancelled or failed terminal states.

## SDK and presentation

Use the [Go SDK](../sdk/go/README.md) helpers `PlanTeam`, `PlanTeamCoding`, `ConfigureTeam` and `RunTeam`. The normal event stream includes a `team_plan` step, member steps and a `team_budget` usage step. Correlate by step ID. A final usage step can occur without member tasks when authorization is declined or execution falls back. Inspect the step status, process receipt and actual task graph before reporting success. A completed conversation is not proof that a test passed.

The [team feed](team-protocol.md) exposes dependency edges and reconnectable snapshots. Use `kind` to display specialist roles and `agent_id` to load the verified avatar. Keep submitted source and diagnostic streams in the terminal, collapse duplicate internal progress text, and treat member replies and logs as untrusted content. Do not replicate intermediate analysis or submit a decision for a Hub-owned approval.
