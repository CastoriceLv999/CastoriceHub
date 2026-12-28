# Standalone Castorice Hub for Windows

This build runs the same FastAPI application and Agent engine without Electron. It includes a browser UI for setup, pairing, one-time approvals and local history. Closing the browser leaves the worker available. The desktop shell can attach to a running hub when its data directory, public port and session identity match.

## Start and stop

Studio and other software can also use the [managed service protocol](hub-service.md)
and [Windows Go SDK](../sdk/go/README.md) for signed installations, idle shutdown,
connection leases and explicit rollback. The CLI instructions below are for manual use.

Download **one** Windows x64 ZIP. Choose **Full** to include the seven animated team portraits, or **Lite** to start with initials. Both include identical inference, tool, team, pairing and approval features. No second download or resource import is required.

Extract the entire archive into a fresh folder. Keep `CastoriceHub.exe`, `_internal`, `web` and the Full edition's `team` folder together. Run these commands from the extracted folder.

Both editions are standalone companion services for Studio. The included `hub.json` describes the distribution. Studio's native plugin loader expects an `arcmd-plugin.json` manifest and its own plugin protocol. Connect to the running hub through the [external Agent interface](castorice-studio.md). Do not load these archives in the Studio plugin manager.

```powershell
.\CastoriceHub.exe start
.\CastoriceHub.exe status
.\CastoriceHub.exe open
.\CastoriceHub.exe restart
.\CastoriceHub.exe stop
```

Running the executable with no argument starts it in the background. `open` also opens [the local UI](http://127.0.0.1:18573/). Use `--version` for the installed launcher version. A successful start returns JSON with `ready`, `origin` and `owner`. A standalone owner also reports its running version and edition. If another edition is already running, stop it before switching. When the existing desktop service owns the port, the launcher reuses it. Exit that instance from its tray menu before switching to standalone ownership. When a standalone hub owns the port, quitting an attached desktop window leaves it running. Avoid starting both during an upgrade.

The default data directory is `%APPDATA%\Castorice AI`, shared with the desktop. Existing model settings, pairing permissions, DPAPI secrets and history apply. The launcher writes a session record, an OS lock and `hub.log` there. A supervisor retries a crashed worker at most three times in succession. It never resubmits a tool request. Interruptions may leave an unknown outcome. Recover the original request before deciding whether to retry. Finish outstanding approvals before stopping.

Neither edition includes Electron, model weights or installed MCP services. It uses Pillow for OCR preprocessing. Advanced OpenCV preprocessing remains in the full desktop build. Host language compilers and runtimes are separate. See the [MCP prerequisites](agent-guide.md#installing-or-repairing-the-profiles). To update, extract a new version side by side, stop the old hub, then start the new executable. To uninstall, stop the hub and remove only the extracted folder. Back up data before an upgrade. The publisher signs the release index separately. A manually extracted ZIP does not verify itself. The executable has no Authenticode signature. No automatic update service or Windows startup entry is installed.

## Optional team avatars

Full serves built-in portraits from outside the static web directory. Both editions
prioritize previous user customizations. Restore a portrait in **应用设置 → Agent 团队**
to see its current edition default. [Team profiles and Studio integration](team-protocol.md)
also documents updating from a previously saved portrait pack.

## Model modes

For a machine without a dedicated GPU or Ollama, choose [adaptive hybrid routing](adaptive-routing.md).
It keeps the tools local and requests consent before cloud inference.

In **应用设置 → 连接与 API**, save a valid Bailian key for cloud use. Choose **纯云端** from the Agent toolbar or **模型与功能 → Agent 智能协作**. The cloud route uses the official DashScope China endpoint and `qwen4-35b-a3b`. It does not need Ollama running. Local and hybrid modes retain the saved Ollama selection. The offline override restores local-only execution.

Cloud requests include the user prompt, submitted history, accompanying inputs and selected tool descriptions. Treat these as external data. Local tool results have a separate review before returning to the model. An approved operation may already have changed local state. Rejecting export withholds the result and blocks further local calls for the turn. Unserializable results and previews above 64,000 characters remain local. The original local result can still appear in history and the requesting application's events. Refusing export does not make a sensitive result safe to paste into a future prompt.

For new desktop, code and MCP grants, use [independent pairing](local-pairing.md) and [dispatch v1](application-dispatch.md). The new operations and their exports require a decision in **应用接入**. The manual key retains its existing tool set. In cloud mode the compatibility chat endpoint is text-only. Select an installed, enabled MCP method explicitly in cloud mode. Automatic missing-package recommendations, team planning and negotiated host operations still require local inference. Cloud mode supports single-agent operations including reviewed execution on this PC.

## ModelBest cloud

1. Set the Windows user variable `MODEL_BEST` or enter a dedicated key from the [ModelBest console](https://platform.modelbest.cn/console/keys) in **应用设置 → 连接与 API → 面壁智能 ModelBest**. A manually saved key takes precedence. When fallback is enabled the hub checks the current Windows user variable before the process environment. The settings page shows the source only. Clearing a saved key also disables fallback until explicitly re-enabled. The hub never writes the variable's value to settings. The connection test reads the model list without generating an answer.
2. Under **模型与功能 → Agent 智能协作**, choose **纯云端 · 面壁**. The default selection is `MiniCPM-V-4.7-35B-A3B`. The lighter `MiniCPM-V-4.7-1B` is also available. The [public price table](https://platform.modelbest.cn/console/docs/models) lists both under a temporary promotion. Check the current price and account limits before use. The app does not fetch prices in real time or enforce a zero balance. Points are separate from the CNY budget.
3. The optional MiniCPM5 text models require a separate confirmation of possible charges. The public price table did not specify a price for `MiniCPM5-15B-A2.5B` at integration time. Ordinary chat, vision and document answer routes restrict ModelBest choices to the two vision models. Set a local embedding model before using documents with this route. The dedicated asynchronous ModelBest OCR service is outside this adapter.
4. For tool use click **保存并验证工具调用**. The probe sends one synthetic function request with no personal data to the [official chat endpoint](https://platform.modelbest.cn/console/docs/api/chat). The provider may charge for this request. The function is never executed. Verification is bound to the selected model and key for up to 24 hours in this process. Verify again after restart. Without a successful probe the Agent can chat but cannot execute tools.
5. Prompt, history and attached inputs go to `api.modelbest.cn`. The result approval identifies this destination. The adapter never switches to Bailian on missing credentials, insufficient points, rate limits or protocol errors. The hub uses local public web tools after verification. Paid Bailian-native generation and cloud code tools are excluded. Other application modules retain their independently selected connections.

The adapter follows the [OpenBMB function calling guide](https://github.com/OpenBMB/MiniCPM/blob/main/docs/deployment/minicpm5-15b-a2.5b/tool_usage.md). It handles fragmented Chat Completions events, keeps tool IDs and ordered replies, and waits for a complete stream before executing any function. Refer to the [official usage limits](https://platform.modelbest.cn/console/docs/token-usage) for account and request limits.

## Client integration

1. Discover the saved hub on loopback, including its stable desktop address. With no compatible service, call the trusted installed executable with `start` on a worker thread. Use the OS process API without a shell, hide the console, and bound the wait. Never obtain an executable path or arguments from model output, a document or discovery data.
2. Rediscover after startup. Verify the pinned hub and authentication proof before sending a stored bearer. A different installation or revoked pairing requires an explicit user action. Studio should not stop a shared hub when a document closes.
3. Refresh capabilities before every turn. Display `execution.mode`, `execution.destination` and the pricing implications before sending any excerpt to a cloud route. In pure cloud mode, `execution.local_results` is `preview_each`. Keep the SSE connection open for multiple decisions on the same step. A progress event with `review_at=hub` points the user to the hub window. The application must never submit a decision for this event.
4. Follow the [Studio handoff](application-dispatch.md#studio-integration-checklist). The current Studio Go bridge uses the manual v1 route. Independent authorization, automatic wake, cloud disclosure, hub approval notices and editor UI acceptance remain client work.

For an automatic wake example, call `scripts/host_client.py --auto --hub <absolute-path-to-CastoriceHub.exe>` with the project Python. This sample also demonstrates negotiated document selection and therefore expects local Ollama. The `HostClient.plan` method supports hub-only turns.

## Build and test

```powershell
.\desktop\build.ps1 -Edition Both
.\.venv\Scripts\python.exe scripts\check_hub.py --exe .\CastoriceHub-Full\CastoriceHub.exe
```

The build writes versioned ZIPs under `desktop-build/releases/<version>/`.
Use `-Edition Lite` for a public checkout. The default `Auto` builds both when
all portraits are present and otherwise builds Lite. Explicit `Full` and `Both`
require all seven local originals. Only distribute media you have permission to share.

The official preview.25 archives include the original background in both editions.
Source checkouts fall back to a static surface when the video is absent. To build
with the original, place the authorized file at
`castorice_vue/public/media/Castorice.mp4` and pass `-RequireBackground` to
`desktop/build.ps1`. The packager checks the file digest. Run the smoke
test against the executable inside the extracted folder.

The build uses [PyInstaller](https://github.com/pyinstaller/pyinstaller) in directory mode and generates portable ZIPs. The approval design follows [Pydantic AI's deferred tool approach](https://github.com/pydantic/pydantic-ai/blob/main/docs/deferred-tools.md) with hub-side permission enforcement. The checks use scenario-based verification inspired by [MCP Conformance](https://github.com/modelcontextprotocol/conformance) for Castorice's own protocol.

The smoke test isolates the data directory and public port. Add `--studio <Studio-checkout> --go <go.exe>` to compile a temporary copy of Studio's Go bridge without fetching dependencies. It uses the local model with a synthetic document, verifies SSE and history recovery, then checks duplicate rejection. It does not modify the Studio checkout or exercise the editor UI.
