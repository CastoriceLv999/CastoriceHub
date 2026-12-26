# Adaptive cloud and local inference

Choose **应用设置 → 模型与功能 → Agent 智能协作 → 云端＋本地 → 智能调度**. Choose **面壁智能** or **阿里云百炼** and save. The default mode for a fresh install remains local. A previous hybrid profile without a strategy retains **本机主导 · 百炼复核**. Change that setting explicitly to enable adaptive routing.

## Using a PC without Ollama

1. Use the [ModelBest key and verification setup](standalone-hub.md#modelbest-cloud) or the configured Bailian connection. No dedicated GPU or installed local model is required. Keep the local connection entry as a placeholder for future offline use.
2. Click **重新检测已保存的配置**. Missing local inference should show the selected cloud provider as the candidate. The readiness label indicates the presence of credentials. It does not send a billable test. ModelBest requires an explicit function probe for tool access.
3. Ask a question. Review the chosen destination, input, history, excerpt text and attachment names before approving. Image contents will be sent if included. A turn can include several provider calls for planning, workers, tool use and synthesis. Prices and points depend on the selected service. Declining stops the turn before inference.
4. Local actions remain in the hub. They have their own permission checks. Returning local tool results to cloud inference requires another decision. Declining export cannot undo a local action. The hub never selects a different cloud provider on failure.

## Decision rules and limits

The policy borrows explicit rules from [vLLM Semantic Router](https://github.com/vllm-project/semantic-router) and per-provider capacity and cooldown concepts from [LiteLLM](https://github.com/BerriAI/litellm-docs/blob/main/docs/routing.md). It runs inside the hub without a gateway, classifier weights or a cloud routing request. The thresholds below are engineering defaults, not benchmark results.

- The hub checks only a validated loopback Ollama address. It inspects the selected model with `/api/show` and consults `/api/tags` and `/api/ps` for model size and current GPU allocation. It never pulls or loads weights during discovery. Positive probes are cached for 15 seconds and negative probes for 4 seconds. **重新检测** refreshes the sample. Adapter memory is a Windows estimate. Zero can mean unavailable or not yet loaded.
- Simple questions and private material prefer local inference when suitable. Missing capabilities, memory pressure or demanding work on a CPU can select the configured cloud model. The native Agent considers task text and attachments. Client applications pin the default location at capability discovery to prevent a destination change after consent. A changed route requires refreshing capabilities.
- An explicit local-only instruction such as **仅本机处理** blocks cloud dispatch. Natural-language detection is heuristic. Use **完全离线** for the enforced offline policy. With no acceptable provider the request fails before execution. A runtime error never triggers automatic replay.
- Up to six named members may be assigned. The local model admits one request at a time by default. It admits two when at least four CPU threads, 4096 MiB available memory and 2048 MiB measured model GPU allocation are present. Adaptive ModelBest allows two concurrent requests, Bailian one. A provider HTTP 429 starts a 15-second cooldown for that provider. These limits apply to adaptive Agent model calls, independent of other applications or provider quotas.
- Cloud teams work on text. They can plan and assign independent tasks, honor prerequisites and synthesize the result. Workers have no direct tools. For file operations, code and desktop tasks use Auto and review each action. Negotiated host actions and on-device semantic MCP recommendations still require a local inference route. Cloud-led MCP operations use explicit grants and selection. Input to a cloud-led turn is fixed at approval. Send additional instructions in a new turn.

## Application integration

Inspect `execution.strategy` before interpreting `execution.mode == "hybrid"`. Without the adaptive marker, retain the [original review flow](castorice-studio-team.md). With `strategy == "adaptive"`, inspect `inference` (`local`, `cloud`, `unavailable`), `reason`, `concurrency`, `approval_required`, `cloud_provider` and `destination` when present. Use the model and provider from the top-level response. Device counters are native-only. Do not forward the same user intent to an internal Agent.

SSE `hybrid_route` steps carry the actual selection. Independent apps receive `step.progress` with `review_at: "hub"` while `cloud_inference` consent is pending. Legacy manual Studio receives a one-time approval. Chat Completions has no interactive approval path and cannot start an adaptive cloud turn. Original receipt lookup, cancellation and replay protection still apply.

Run `scripts/check_hub.py` with the packaged executable for isolated Windows acceptance. It uses a deliberately unavailable loopback port and synthetic credentials to check that refusing cloud inference works without a provider request. The offline tests in `test_hybrid.py` also exercise simulated hardware, multi-worker planning, approval changes, cooldown and paired clients.
