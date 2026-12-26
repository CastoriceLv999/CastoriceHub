# Agent and tool guide

The Agent page uses `/api/v1/agent`: each turn streams typed events (event
protocol v1) over Server-Sent Events, and the engine runs on Pydantic AI. Its
tools are web search and page reading, code execution, image search and
similar-image search, document search, OCR, image and video generation, charts,
read-only access to local folders and Windows desktop actions. An approval card asks the user before the
generation of each image or video, before paid cloud review, and before reading
a folder that is not listed under Settings → 数据与隐私. The settings also set a
cost cap per turn (default 10 CNY) and per day (default 50 CNY). Turns, steps,
approvals, citations and costs are stored in `castorice.db`.

### Capability registry

Open **应用设置 → 功能参数 → Agent 工具 → 当前能力** in the hub UI
or local web UI. In Auto, ask “你现在有哪些工具？” or “你支持运行哪些编程语言？”
to inspect the current inventory without a model request. The settings
panel can recheck configuration and the runtime files discovered at startup.
Restart the Agent after installing a new toolchain or changing PATH. Checks
do not launch programs, inspect private documents or test remote connectivity.

The native UI reads `GET /api/v1/agent/capabilities?lang=zh-CN` or
`lang=en-US`. The full `/api/v1/agent/protocol` response uses the same
tool rows. The service computes a fresh snapshot on every request. The
tool menu is informational and a cached answer cannot grant permission.

| Field | Meaning |
| --- | --- |
| `state` | `available`, `approval_required`, `blocked` by policy/model, or `missing` runtime/configuration |
| `available` | Eligible for this client and route, including tools that require approval |
| `confirmation` | `none`, `each`, `session` or `target` including checks inside handlers. The original `approval` field describes the engine's own gate. |
| `reason` | Machine-readable explanation for an unavailable capability |
| `implementation` | Local, public HTTP or cloud implementation for the route |
| `requires`, `needs_document`, `needs_image`, `requires_window` | Tool dependencies and inputs checked when the operation runs |
| `languages` | Host runtime inventory with installation and mode status kept separate |
| `team_tools` | Subset eligible for explicit team turns |

The registry in `castorice_backend/agent/capabilities.py` resolves the
registered implementations, client grants, mode and dependencies. A
specialized Bilibili query can use public access even when the general
hybrid cloud search service lacks credentials. External clients must use
their own filtered Studio discovery endpoint. The native inventory is never
a grant for an external client.

## Automatic delegation and model routing

For local inference or the original local-led review strategy choose a tool-capable Ollama model on
this computer (`http://127.0.0.1:11434`). The initial model is
`minicpm5:15b-a2.5b`. Existing Ollama selections are retained. An older
cloud-only Agent selection becomes the cloud connection for review and
the local lead defaults to MiniCPM. Check the model before sending. Other
modules such as Chat keep their own routes.

Use the Agent toolbar or **应用设置 → 模型与功能 → Agent 智能协作**.

The [ModelBest connection](standalone-hub.md#modelbest-cloud) is independent
of Bailian and Ollama. It starts in chat-only mode. Verify the selected
model's function calls before using local actions.

- **纯端** is the default. The Agent checks for a loopback Ollama endpoint
  and a locally described model. The model, document extraction, lexical
  retrieval and OCR stay local. Public web tools ask before each request.
  Search terms go to Bing RSS or Bilibili. Reading public HTML or text
  contacts the approved URL directly, with no login, redirects or JavaScript.
  Some sites block automated access. The reader rejects private addresses.
  For synthetic DNS on Windows it can use an existing loopback HTTPS proxy
  for public domain names with TLS verification. Cloud generation and paid
  fallback remain disabled. The native Agent can request reviewed host code.
- **纯云端** uses the official Bailian connection with `qwen4-35b-a3b`.
  See [cloud disclosure and result review](standalone-hub.md#model-modes).
  It can run without a local model. Local tools and result sharing have separate decisions.
- **完全离线** overrides the selected model policy for the Agent. It disables web
  search, page reads, URL navigation, host code, cloud tools and review.
  Change it in the toolbar or under **Agent 智能协作**. This policy covers
  new Agent requests. Finish or cancel outstanding requests first. Only use a
  trusted Ollama installation. Applications launched by the user, other
  modules and operating system network activity have independent policies.
- **云端＋本地 → 智能调度** can run without Ollama. Select ModelBest or Bailian.
  See [adaptive routing, consent and concurrency](adaptive-routing.md).
- **云端＋本地 → 本机主导** retains local planning, worker inference and synthesis.
  With a configured DashScope key it can request a paid independent review
  by `qwen4-35b-a3b` of successful reports, up to 900 characters each and
  5,400 report characters in total. The approval shows the exact report payload. Declining or a timeout
  leaves local synthesis available. Web and media tools use their separately
  configured services. Explicit native cloud tools require approval and
  receive the current question and requested reference images without history.

### Semantic routing in Auto

In **应用设置 → 模型与功能 → Agent 智能协作**, **本机语义路由** is on by
default. For eligible native Auto requests the selected loopback Ollama
model classifies the current task before the main request. This adds one
local inference step. The classifier sees the current message, attachment
kinds and compact candidate metadata. It receives no attachment contents,
chat history, execution arguments or tools to call. Its output selects up
to six tool names and three skills. The backend checks dependencies and
permissions against the current capability snapshot. General writing
and conversation can use a tool-free request. The **智能选择** step shows
the selected names and workflow matches. It does not report execution.

The classifier uses [Ollama structured outputs](https://docs.ollama.com/capabilities/structured-outputs).
Reported tokens and the selection request count toward turn usage. A
timeout (15 seconds), invalid output or unclear task keeps the original
Auto tools without enabling additional MCP tools. New steering during
selection also keeps the original scope. No cloud classifier is used.
Manual tool or skill selection, direct code and video actions, team
planning, Studio requests, and long tasks over 2,400 characters retain
their existing paths. Turning routing off restores the previous Auto behavior.

**允许智能选择已启用的 MCP 工具** is a separate opt-in, off by default.
It allows one enabled built-in MCP profile to be selected on a native turn with
no attachments. Playwright requires a user-supplied HTTPS address. The
selected MCP tools cannot be combined with native tools or another
profile. Each operation still requires approval. Offline mode disables
this option and the MCP tools, while local classification can still run.

### Identifying missing tools

In eligible native Auto turns without attachments, Castorice can recognize
the intended operation even if an official MCP service is missing or
disabled. Recognition follows the semantic routing switch. The separate
MCP execution switch still controls automatic use of ready built-in tools.
The distinction between a catalog and an active set is inspired by
[Docker MCP Gateway](https://github.com/docker/mcp-gateway/blob/main/docs/feature-specs/dynamic_servers.md).
Docker is not required. User-added HTTP services, their descriptions and
their schemas never enter this catalog. The Time add-on remains explicit.

The router combines [BM25](https://github.com/dorianbrown/rank_bm25)
with jieba segmentation and optional [Qwen3 embeddings](https://github.com/QwenLM/Qwen3-Embedding)
using reciprocal rank fusion. The same local Ollama instance must already
have `qwen3-embedding:0.6b`. It receives only the current task and reviewed
descriptions, using a 1,024-token embedding context. The application caches
catalog vectors only. It does not download a model. Embedding discovery
and ranking share a five-second sub-budget. A missing or cloud-backed model,
invalid vectors or a timeout leave lexical or catalog ordering available.
The classifier sees all entries through 24 items, then up to 12 ranked
extension entries for larger catalogs. The ordinary tool set stays separate.

Try **看看我现在外接了几块屏幕** or **帮我看看本地 Git 仓库最近的提交**.
When a required tool cannot run, chat displays its service and the next
action. Eligible missing packages can be installed in the same turn.
For advice-only responses, **查看 MCP 设置** opens settings without
installing anything. Follow the indicated command or send a new request
after manual setup. Search, opening regular links and ordinary document
reading can still use built-in tools.

The native capability and protocol responses add `intent_catalog`. Treat
it as descriptive only. Only authorized entries under `tools` can be called.
A `route_tools` step can return `mode: needs_tool`, an empty `tools` list
and structured `requirements` with service, version, state, command,
input type and operation names. States include `missing`, `missing_disabled`,
`disabled`, `installing`, `configure`, `manual` and `available` (a target
may still be needed). An optional `setup` key indicates an inline setup
attempt. Fully offline turns do not offer extension suggestions.
Legacy Studio and compatibility endpoints keep their existing authorization
and request behavior. Independently paired clients can opt into [hub dispatch](application-dispatch.md).

### Install and continue in chat

Native Auto can request installation of one missing catalog service
for a complete, unambiguous target. The setup step runs before the first
task model request. It follows the same-run approval pattern described in
[Pydantic AI deferred tools](https://github.com/pydantic/pydantic-ai/blob/main/docs/deferred-tools.md)
and reuses the existing Castorice approvals, event stream and installer.
Only the backend can construct a setup step. Models cannot launch an
installer, choose a package source or change persistent settings.

1. Review the service, exact version, package source and requested operations.
   **安装并继续** starts the approved installation and validation. It
   retains the installed files. A refusal or timeout does not start a job.
2. Previously disabled services and managed add-ons also need
   **仅本轮加载** before Castorice loads the selected operations. Refusing
   activation leaves the installation on disk without granting access.
3. Castorice resumes the original request with the same message ID and
   the narrow tool set. Browser interactions include the prerequisite
   page read. Each operation still needs its own approval. Closing the
   turn expires its temporary grant. The saved switches and add-on
   allowlists remain unchanged.

Protocol v1 uses the existing `step.start`, `approval.required`,
`step.progress` and `step.end` events. Only `once` is offered on
`mcp_install` and `mcp_activate`. A successful installation receipt is
separate from the requested action's receipt. Clients must keep the
stream open instead of submitting a second turn. Stopping the turn
cancels only its own unfinished installation. Changes in policy, a failed
probe or an invalid tool contract stop resumption. No automatic retry
or restart recovery is performed. Missing prerequisites, incomplete
targets, mixed services and manually configured HTTP endpoints do not
authorize automatic setup.

### Team planning

Auto uses a fast intent check and only asks the local planner about candidate
compound tasks. Invalid plans usually fall back to direct handling. A validated plan
has 2–12 tasks and at most four dependency levels. At most six assigned
members share two local worker slots. Workers usually have a three-request limit.
The scheduler releases each dependent as soon as its own prerequisites
complete, even if another branch is still running. The live header separates
active and queued members. These counts describe application tasks. Ollama
can still queue inference on a shared GPU.
They receive relevant Studio evidence windows or local document tools, plus
prerequisite reports. The scheduler allows one retry per failed local task
within two spare attempts and a combined twelve-attempt limit. Failed
prerequisites skip dependent work. Research tasks are never retried by the
scheduler. Castorice synthesizes reports locally without repeating tools.
Use explicit tool selection for desktop actions or host execution.
See the [paired protocol handoff](castorice-studio-team.md).

### Shared read-only files

For an automatic review, try **请全面审查我桌面「发票」文件夹，整理每张发票的号码和金额，核算总额并检查重复。全程只读。**
The same mechanism works with other folders and with manual teams. Name the
location once in the current question. Quote absolute paths containing spaces.
Castorice resolves named locations before planning and uses existing folder or
conversation permissions when applicable. Each new location gets a separate
approval. **仅本次 / Allow once** expires at the end of this turn, even on
cancellation. **始终允许 / Always allow**, when offered for a folder, saves
it under Settings → Data and privacy. A single file never grants its siblings.
Rejecting a location stops the team request.

Local members get only the approved paths, a shared listing and the selected
read-only tools. They cannot request additional paths. The initial listing
is limited to 60 entries per folder and four levels. Workers can make further
scoped reads within their model request limit (eight by default). A small
local file review with an overly long plan, or a file review without a valid
plan, can use extraction followed by verification. The answer flags unread
items, partial reads or incomplete listings. File coverage measures text
returned by tools, not the accuracy of extraction or interpretation.

For collection reviews with at least four listed files, a complete listing
and no extra context or web request, Castorice can partition the approved
paths into up to six non-overlapping groups. The first workers start on
different directories where possible. Each extractor can read only its own
files. After extraction, cross-checks and requested calculations can run
concurrently. The calculator receives the records and only the selected
isolated Python tool. The verifier gets a file-to-citation index and scoped
read access. The final answer uses the actual file tool coverage. A file
missing from the records must still be checked before relying on a total.

The file reader supports local Tesseract OCR for common images up to 24
megapixels and PDF pages without text. A PDF with more than five such pages
or a page that still has no text is reported as unreadable. Check OCR results
against the originals. Python remains isolated. Cloud review still requires
approval of the outbound report preview, which can include file information.

## Manual team tasks

Choose **团队协作 / Team** on the Agent page or start one message with
`/team`. One compound goal can use automatic planning on the local model.
For explicit assignments enter one independent task per line (Shift+Enter), up to six.
Auto mode also recognizes a leading `团队协作：` directive. For example,

```text
/team Calculate 123 to the fifth power with Python.
Calculate 456 cubed with Python.
```

Castorice coordinates and summarizes. Hyacine, Cyrene, Denia, Denia·Dark,
Robin and Evernight share one shuffled pool across conversations in a backend
process. Busy names are unavailable. A completed, failed or cancelled task
releases its name immediately. Free names that have yet to appear in the
current round take priority. The pool resets on backend restart. When all six
names are busy, subsequent requests wait for a slot.

Each card shows the assigned member, task, current activity and final status.
Expand it to read the report. Stop cancels outstanding work.
Manage names and GIFs in **应用设置 → Agent 团队**. No extra download is needed
for either edition. The [team protocol](team-protocol.md)
exposes the roster, authenticated portraits and a read-only stream of task updates.
The local GIFs
live in `castorice_vue/public/avatars/team/<name>.gif`, including
`Castorice.gif`. Like other personal avatars, they are excluded from Git.
Vite copies them into the web build. Missing member images fall back to initials.

Each member runs the selected model with its own line of text, the shared
file listing when available locally, and access to selected tools.
Manual members receive no prior conversation or attachments.
Up to two workers at a time can use Ollama. Cloud workers run one at a time.
Without shared files each worker may use up to three model requests. Castorice receives the first
5,000 characters of each report and summarizes without tools. All calls
contribute to the turn's usage and cost limits, including cloud charges.

Native clients can send `"team": true` to `POST /api/v1/agent` with tools
omitted or a subset of `run_python`, `list_folder` and `read_file`. The protocol endpoint exposes the roster.
Each `subtask` step carries `agent`, `parent` and `task` in its input.
Correlate progress and completion by step ID, since names can be reused.
The Studio bridge continues to use its own tool permissions.

## Running code on Windows

Use the tool menu or a slash command at the start of one Agent message.
Reviewed host execution is available in native on-device, cloud and hybrid
sessions. Fully offline mode disables host execution because a host
program can access the network. The cloud interpreter requires cloud or hybrid mode. The legacy Studio
bridge can use isolated Python only with a separate grant and explicit tool
selection. Independently paired clients can request host execution with
a separate grant and full code review in the hub. The compatibility chat endpoint
does not expose these Python tools.

| Choice | Example | Execution and permissions |
| --- | --- | --- |
| 隔离 Python（本地） | `/python 用 Python 计算 123 的 21 次方，输出完整整数` | A fresh [Monty](https://github.com/pydantic/monty) Python subset on this PC. Also the default code tool in Auto. |
| 本机执行（需确认） | `/host 在本机 Python 运行 print(6*7)` | Host Python with Windows account permissions. Review every run. |
| 本机执行（需确认） | `/host 用 PowerShell 输出当前工作目录` | Windows PowerShell with the same review requirement. |
| 智能选择 | `用 Java 编写并运行一个打印 6 * 7 的程序` | Review the source once, compile with the installed JDK and run only on success. |
| 本机执行（需确认） | `/host 用 C++ 编写并运行快速排序示例` | Run a self-contained source file using a local compiler. |
| 云端代码解释器 | `/code 计算 123 的 21 次方` | DashScope's hosted interpreter, selected explicitly. |

The sandbox gets source text only. It has no host filesystem mounts,
network functions or host callbacks. It supports basic Python, math,
statistics and JSON. It cannot import packages such as NumPy and pandas.
Each snippet gets 64 MB of interpreter memory, five seconds of execution
and an eight-second wall limit. A missing runtime or unsupported import
stops the attempt. Run `scripts\setup.ps1` to install the pinned
`pydantic-monty-runtime` in a fresh checkout. The desktop build bundles
the standalone executable.

**Host execution** is a separate, reviewed action. Auto can offer it for
an explicit request to run one of the languages below. Auto locks the
language and uses the default working directory. Python stays isolated
in Auto. Use `/host` for host Python, PowerShell, a custom working directory
or when Auto cannot identify the language. A host program can read and modify
files outside the Agent's read-only folder grants, use the network and
launch programs. Review the interpreter path, directory and complete
source before allowing it once. Declining blocks further host requests
in that turn. A correction needs a new approval. Stopping a run does
not roll back changes. Both source and output are stored in conversation
history and seen by the selected model, including a cloud model when
selected. Keep credentials and sensitive output out of scripts.

| Language | Required local tools |
| --- | --- |
| Java | JDK with both `javac.exe` and `java.exe` in JAVA_HOME/bin or on PATH. Use a main class in one file. |
| JavaScript, TypeScript | Node.js on PATH. TypeScript uses native type stripping for erasable syntax. Use Node 22.18+ or a newer supported release. |
| C, C++ | GCC or G++ on PATH, or Visual Studio x64 MSVC and Windows SDK. Uses C17 or C++17. |
| C# | Roslyn from Visual Studio or .NET Framework csc. The compiler determines language support. |
| Go, Rust, Ruby, PHP | Put the corresponding `go`, `rustc`, `ruby` or `php` executable and its prerequisites on PATH. |

Ask “你支持运行哪些编程语言？” in Auto to see the tools detected at startup.
The native protocol also lists them under the host tool's languages field.
For standalone requests such as “帮我写一段JAVA代码并运行” or
“帮我写一段接雨水的C++代码并运行”, Auto omits earlier documents and
conversation history from the generation request. The native web and
desktop clients send `current_files` as the subset attached to this message.
New attachments and explicit references to earlier documents keep the
document context. C++ runs use the local C++17 compiler. If the
model returns a single source block without calling the tool, the Agent
can submit it for the same one-time review. If no usable block is available,
a fresh example can use one additional generation request within the turn
budget. The final execution report uses the approval decision and actual
tool output. A denial never triggers another submission.
Restart the Agent after installing tools. It does not install dependencies
or switch languages automatically. These runners use one non-interactive
source file per call. Source and build outputs use a temporary directory
and are removed after the call. Files written by your program in the
working directory remain. Compilation and execution share the same
Windows job, time limit and output limits. Windows PowerShell starts each
stage with a fixed argument list after approval.

The default host workspace is `%USERPROFILE%\Castorice\Workspace`, created
on the first approved run there. You can request another existing absolute
local folder. Development uses the base Python behind the project virtual
environment. Packaged builds look for Python on PATH. To select a project
interpreter, set `CASTORICE_HOST_PYTHON` to its absolute `python.exe` path
before starting the app. Python runs with `-I` and PowerShell with no profile
or interactive prompts. Use installed packages in the chosen interpreter.
Host runs default to 60 seconds and accept up to 300. A Windows job limits
the process tree to 24 processes and 2 GiB of committed memory and closes
remaining job members at the end of the run.

Each tool accepts up to 12,000 source characters and stops after 16 KiB
on either output stream. Expand the step to inspect source, output or
errors. The Agent can use diagnostics to correct a snippet and try again
within the turn's failure and step limits.

## Agent skills

Use **应用设置 → 技能库** to search built-in workflows and enable or disable
them. Save settings to apply changes to subsequent turns. In the native
Agent, enter `/skills` to list workflows or type `$` to see suggestions.
Selecting a suggestion fills the composer. A slash command, when shown,
requests a specific tool group. Review the draft before sending.

| Example | Matching behavior |
| --- | --- |
| `帮我写一段接雨水的 C++ 代码并运行` | Programming guidance and the C++ reference. Host approval is still required. |
| `$invoice-review 核对桌面发票文件夹里的发票和行程单` | Explicit invoice review with available document tools. Folder access still requires grants. |
| `/playwright $browser-interaction 读取 https://playwright.dev/ 的标题` | Explicit Playwright selection and browser guidance. |
| `/windows $windows-inspection 查看显示器分辨率` | Windows-MCP display instructions with a separate approval. |

The current selector ranks an explicit name, team role, semantic suggestions,
scoped tool group, task phrases and eligible parent skills. It uses only the current task and
authorized tool names. Each model context receives at most three matching
workflows and 3,600 characters of skill guidance. Workers match against
their own tools. The tool-free final report omits tool-bound instructions.
Private planning and cloud review prompts do not inherit the library.
The main and worker labels show matches. Only tool receipts prove that
actions ran. Deterministic actions may complete without a model request.

### Maintaining a workflow

The loader reads trusted project directories in `castorice_backend/skills`
at startup. Each folder contains an [Agent Skills](https://agentskills.io/specification)
`SKILL.md` with a matching lowercase name, description and Markdown body.
Castorice uses a restricted YAML subset with optional string metadata.
Use `tools` for space-separated alternatives and `terms` or `exclude` for
pipe-separated phrases. Use `require-terms` for a domain-specific skill
that needs textual evidence even if suggested by the classifier.
Set `scoped` to `"true"` to match when the offered
tools are a subset of those alternatives, `team` for a synthesis workflow,
or `inherit` for guidance passed to workers with compatible tools.
Use `title`, `title-zh`, `description-zh` and `localized` for the UI and
`references/zh-CN.md` for a Chinese body. The programming package demonstrates
language-specific references. Restart after changing a package.

Review new packages like source code. The loader accepts no paths or
scripts from requests. It rejects symlinks, duplicate YAML keys, tags and
anchors. A skill cannot register tools, grant access through `allowed-tools`,
change the execution mode or bypass a confirmation. The native capabilities
response includes skill metadata. Protocol v1 adds optional `message.start.skills`
and subtask `step.end.input.skills` entries with names, titles and match
reasons. SQLite migration 5 adds a nullable column for these match records.
Existing conversations remain readable.

## Local MCP tools

Use **应用设置 → MCP 工具** to see installed profiles, test a connection,
or change a profile switch and save settings. Playwright and Windows
default to enabled. Filesystem, Office and Git default to off, including
when upgrading. Expand each card to see the allowed server methods. The
connection test checks the handshake and tool schemas without running
an operation. Nothing is started by listing capabilities. Choose a
profile from the Agent tool selector or start a single message with one of
these commands.

| Example | What happens after approval |
| --- | --- |
| `/playwright 读取 https://playwright.dev/ 的首页标题` | Opens a temporary headless browser and returns a page snapshot. |
| `/playwright 访问 https://playwright.dev/ 并点击 Get started，告诉我新页面的标题` | Reads the page, then asks separately before clicking a link from the snapshot. |
| `/windows 查看显示器的分辨率和缩放比例` | Queries the display inventory. |
| `/windows 列出当前可见窗口` | Reads window information without a screenshot or UI control tree. |
| `/windows 切换到标题为 Castorice Studio 的窗口` | Checks for one exact visible title, requests a switch and checks the foreground handle. |
| `/filesystem 查看 "D:\项目\运行.log" 最后 20 行` | Reads the last lines of a UTF-8 text file, up to 200 lines and 32 MiB input. |
| `/filesystem 查看 "D:\项目\记录.txt" 的大小和修改时间` | Returns file metadata. |
| `/office 提取 "D:\项目\汇报.pptx" 并总结` | Extracts Markdown from a temporary copy of a DOCX, XLSX or PPTX, up to 20 MiB input. |
| `/git 查看 "D:\项目\示例仓库" 最近 5 次提交` | Reads up to 20 commits in a trusted local Git repository. |
| `/git 列出 "D:\项目\示例仓库" 的本地分支` | Lists local branches without fetching or changing a branch. |

Give one absolute Windows path in the current message and quote paths
containing spaces. Castorice binds the operation to that path. The model
can request a count, never a replacement path or URI. Each approval is
for one operation, including in previously granted folders. Protected
names, network paths, links and drive roots are refused. Git requires
a normal checkout with a local `.git` directory. Use trusted documents
and repositories only. These processes run with the current Windows
account. Only the reviewed read methods are available to the Agent.
MCP results are limited to 10,000 characters. A warning appears on a
step at the limit. Do not assume a long file was read in full.

When Office is the only selected tool and the request contains a
supported path, Castorice asks for approval before summarization. A
refusal or extraction failure ends that request. The model receives
the extracted text as untrusted evidence with no further tool access.
Auto selection is probabilistic. Use the slash commands to choose
a specific profile.

Each action requires a fresh decision. A rejection blocks further MCP
actions that turn. Select these profiles explicitly with a loopback Ollama
Agent or pure cloud inference. Local inference can also opt into semantic routing. They are
excluded from fully offline mode, team workers, the legacy manual Studio bridge and
the Chat Completions endpoint. Launch and quit continue to use native
desktop tools. The browser runs page scripts and can change remote state
when clicking. It uses an isolated profile, a user-supplied public HTTPS
URL and a same-origin request filter. This filter is not a security
sandbox. Some pages need additional origins, sign-in or browser features.
Use the regular browser tools when a visible browser or personal sign-in
is needed. Returned text, including possibly sensitive window titles,
enters local model context and conversation history.

### Installing or repairing the profiles

Open **应用设置 → MCP 工具**. Select **一键安装** or **修复安装** on a
catalog card. Review the source and version and confirm. This immediately
starts a background installation, even for a disabled service. Installation
does not change permissions. Enable the desired services and save settings
separately. Fully offline mode blocks installation and cancels active jobs.

| Catalog item | Required on Windows |
| --- | --- |
| Playwright | Node.js 20+ with npm, Edge or Chrome |
| Filesystem | Node.js 20+ with npm |
| Windows-MCP, MarkItDown, Time | uv on PATH |
| Git | uv and Git on PATH |

Castorice installs one profile at a time. npm uses the shipped lockfile
with lifecycle scripts disabled. uv uses isolated environments and pinned
wheels, downloading a Python runtime when needed. The installer accepts
only catalog IDs and the displayed version. It shows the current stage
and can be cancelled. A new installation must pass version checks, MCP
initialization and tool discovery before activation. Existing sessions
block repair of that profile. A failed or cancelled installation leaves
the previous active version in place. A successful repair cleans up the
previous installer-owned copy, leaving script installations untouched.
The application loads the new version immediately and on subsequent
starts via the selected generation under `.mcp/managed`.

**托管工具** uses the same per-method permissions as custom services.
Try the [Time MCP server](https://github.com/modelcontextprotocol/servers/tree/main/src/time).
After installation, choose **选择工具**, select `convert_time`, keep the
alias `time`, press **应用选择**, then **保存设置**. Try
`/mcp time 将 2026-01-15 上海时间 16:30 换算成伦敦时间`.
The Agent launches the stdio process for discovery or after approval,
checks the saved method contract and closes it after the request.
Disabling a profile and saving revokes active sessions. Fully exiting
the desktop app stops managed processes and installation jobs. Closing
the window to the tray keeps the Agent available. Independently launched
HTTP servers stay under their owner's control.

### Optional command-line setup

After the ordinary setup, close Castorice, install Node.js 20+, Git for Windows and uv,
and run `.\scripts\setup-mcp.ps1` in Windows PowerShell. Use
`-Service playwright`, `-Service windows`, `-Service filesystem`,
`-Service office`, `-Service git` or `-Service time` for a single profile. The
Playwright profile needs Microsoft Edge or Google Chrome. The Windows
profile uses a separate managed CPython 3.14.5 environment. The
[Filesystem server](https://github.com/modelcontextprotocol/servers/tree/main/src/filesystem)
runs on Node.js with read-only mode enabled.
[MarkItDown MCP](https://github.com/microsoft/markitdown/tree/main/packages/markitdown-mcp)
and the [Git server](https://github.com/modelcontextprotocol/servers/tree/main/src/git)
use separate Python 3.13 environments. Git also requires `git.exe` on PATH.
The script
uses the version locks in `scripts/mcp` and leaves the backend on Python
3.13. Development installs live in `.mcp` under the repository. For a
packaged installation run the same script from a prepared checkout with
`-Destination "$env:APPDATA\Castorice AI\.mcp"`. Restart after script installation.
An active managed version takes precedence over a script installation of the same profile.
Keep this directory under your control. No user-supplied server commands
or remote endpoints are accepted.

### Connecting a custom local service

To connect an existing Streamable HTTP service without changing the
Agent source, use **应用设置 → MCP 工具 → 自定义本机服务 → 添加服务**.
Start and stop the service yourself. To try the included two-integer
addition example after the ordinary setup, run this in the project root.

```powershell
.\.venv\Scripts\python.exe .\scripts\mcp\example.py
```

1. Enter `math` and `http://127.0.0.1:19091/mcp`. Choose **测试连接并发现工具**.
   Discovery connects and reads the tool list without invoking a tool.
2. Check `add`. Optionally enter a short purpose in your own words.
   Select **应用选择** and **保存设置**.
3. With a local Ollama Agent, type `/mcp math 调用加法工具计算 17 加 24`.
   Review the address, tool and arguments on the one-time approval card.
   The example returns 41. The next message uses the previous tool mode.
4. Use **管理工具** to rediscover and change permissions. Disable or remove
   the entry and save to revoke access. Stop the example with Ctrl+C.

Use only trusted services. A service may modify files, connect to the
network or incur costs under its own permissions. An approval authorizes
one call and cannot undo a side effect. A loopback address does not
authenticate the process at that address. Castorice blocks redirects,
proxies, credential fields, non-loopback destinations and custom launch
commands. Supported addresses use HTTP, `127.0.0.1` or `localhost`, a
port from 1024 to 65535, and `/mcp` with an optional trailing slash.

The manager accepts up to eight profiles with twelve selected methods
each. It supports closed object inputs with up to sixteen simple fields
(strings, numbers, integers, booleans, optional nullable values and
one-dimensional arrays). Unsupported schemas are visible but cannot be
selected. Service instructions and descriptions stay out of model
instructions. The server checks the tool name, input schema, defaults
and description again before sending arguments. Rediscover and reselect
changed tools. Each call uses a fresh session. The compact JSON argument
limit is 1,400 characters so the approval can show the entire request.
Text and structured JSON results are capped at 10,000 characters.

Custom services are available by explicit selection only, including when
automatic MCP routing is enabled. They receive no automatic access to
prior conversation history, uploads, Studio, team workers or fully offline
turns. The native capability API publishes tool names under a
`custom:<service>` server key. A client requests the exact selected
names in `tools` for a single service. The discovery endpoint is
`POST /api/settings/mcp/discover` with the `X-Castorice-Settings: 1`
header and a JSON body containing only `url`.

### Adding another built-in integration

The Python MCP SDK handles stdio. `agent/mcp_bridge.py` owns the pinned
profiles, startup checks, discovery, result limits and session lifecycle.
Each profile uses a temporary directory and a separate session per turn.
Shutdown, cancellation, idle timeout and disabling a profile close sessions.
The settings connection test performs initialization and discovery only.
Built-in profiles use the reviewed adapters in `agent/mcp_tools.py`.
To add a server, pin its package, register its profile and allowed schemas,
define validated operations with review text, and add the settings switch,
client selection and tests. Custom HTTP profiles use `agent/custom_mcp.py`
and a separate per-method allowlist.

## Windows desktop actions

Use **智能选择** (Auto) or **桌面应用** (Desktop apps) on the Agent page in
the desktop window or its local web UI. Both cloud and tool-capable Ollama
models can use these local tools. Independent application grants require
a loopback Ollama route or the official pure cloud route, with hub review. The manual Studio key and compatible
chat endpoint cannot use these tools.

- `search_apps` finds apps by name, executable stem, initials or part of the
  name. Matching ignores case, spacing and most punctuation. It returns up
  to eight matching names to the active model. The full catalog stays local.
- `launch_app` resolves the name locally and checks the target's permission.
  Windows PowerShell reads the user and public desktops, both Start menus,
  registered App Paths and packaged Start apps on demand. The query never
  enters the PowerShell script. Repeated shortcuts to one executable count
  as one target. The tool skips links with arguments, scripts, URL files,
  recognized uninstallers and common command hosts. Some launchers that
  need a special working directory, arguments or a URI will be unavailable.
- `open_folder` opens Explorer. It can find a folder on the desktop, a
  common or granted folder, a named subpath such as `桌面\项目\资料`, or a
  full local directory path. It grants no permission to read files. Network
  locations, device paths and protected folder names are excluded.
- `close_app` handles a direct request such as “帮我退出 Castorice Studio”.
  It checks the executable name or an installed shortcut's target path,
  asks for one-time approval and rechecks the window and process before
  dispatch. With multiple matches, select one. Save work before approval.
  The tool requests a normal window close. For Castorice Studio it looks up
  the enabled **File → Exit** command because closing the window can hide
  it in the tray. It checks process exit for five seconds and reports a
  remaining window or background process. It never kills a process or
  answers a save dialog. Launch grants do not apply to closing.

For launches and folders, check the path or packaged app ID on the approval card. Select a
target first when several match. Choose **始终允许** (Always allow),
**仅本次** (Allow once) or **拒绝** (Decline). A saved permission persists
across restarts for that destination only. Clear it in
**设置 → 数据与隐私 → 桌面应用与文件夹授权** with **移除** and **保存设置**. Only an explicit
request naming a single matching destination can use a saved grant.
Ambiguous requests or changes to the executable's file identity require a
new confirmation. If saving fails, only the current action is approved.
Folder grants cover opening that exact directory in Explorer. File reading
and subfolders have separate permissions.
For local EXEs, Hub 1.6.1 launches the approved path in a disposable Windows
helper. The helper resets the frozen DLL search directory, filters its environment
and rechecks file identity before requesting Windows to open the application.
See [PyInstaller's external program guidance](https://pyinstaller.org/en/stable/common-issues-and-pitfalls.html#launching-external-programs-from-the-frozen-application).

A new responsive window is observed for at least 1.5 seconds, with a minimum
startup observation of four seconds. The observation budget is ten seconds.
A nonzero exit without a replacement window reports a failure with the exit code.
Use the [launch receipt guide](native-review.md#启动结果) for the other outcomes.
Packaged apps and folder opens can still report only a request.
The Agent does not click inside the app, close it or pass command arguments.

## Opening web pages on Windows

In **智能选择** (Auto), a request to open a web page or online video
uses **系统默认浏览器** (Default browser). The `open_url` tool shows
the exact HTTP or HTTPS URL for approval before passing it to Windows.
An accepted launch request does not confirm video playback.

For a direct Chinese request such as “帮我打开并播放 B 站原神官方账号的最新视频”,
use the exact Bilibili account name. With web search enabled, the native
Agent looks up the name on Bilibili's public user search page and reads
the account's public upload list. This lookup sends only the account name
and UID to Bilibili and needs no login or paid search call. The selected
Agent model's usual charges still apply.

The Agent checks the organization verification, account UID, first entry
in the latest uploads list, video owner, BV identifier and publication
time. The approval card shows the publisher, UID, China time, title and
exact video link. Both browser tools accept only the verified video for
that request. A similar name is at most a spelling hint. If the account
is ambiguous, the page format changes or verification fails, the Agent
keeps the browser closed. This check covers recognized single-account
requests for the latest official upload.

For a standalone Chinese character video playback request such as
“帮我搜索并播放异环官方的妮夏角色演示视频”, Auto uses Bilibili by
default when no site is specified. This requires web search permission.
Direct links, local files and requests naming another service such as
YouTube or Douyin stay outside this default. The first
confirmation shows the search terms. For character videos, the Agent
checks a named channel or uses recurring title tags to suggest one for
verification. It checks the channel's organization status, recent uploads
and the video's title, BV identifier, owner name and UID. For older uploads
it can check up to two matching search results. A gameplay demonstration
can have a title like “角色实机战斗”. PVs and shorts have separate matches.
General keyword matches without a verified publisher are labeled as such.
The Bilibili reader accepts a redirect that removes the language prefix
while preserving the HTTPS origin, resource and search terms. It reads
literal and referenced title and BV fields without running page scripts.
If the request fails, the result distinguishes a timeout, connection
failure, refused redirect or HTTP error from a search with no matches.

For a playback request, the Agent passes the exact result URL to the
browser tool without asking a model to rewrite it. The second confirmation
shows the destination. When verification is required and fails, only the
search page is offered. The final reply reports the browser tool's result.
Automatic playback depends on the browser and site. A client with only
search permission receives a link. No installed Bilibili client is needed.

VS Code is optional. Its integrated browser tool and instructions are
excluded from ordinary Auto requests. To use it, explicitly name VS Code
as the destination in the current request or select **VS Code 内置浏览器**.
An unspecified embedded browser does not automatically select VS Code.

### VS Code integrated browser

Start VS Code and keep the intended window available. On the Agent page
choose **VS Code 内置浏览器** or **智能选择**, then ask
“在 VS Code 内置浏览器里打开 https://example.org”. Confirm the exact
address and destination window. If several windows match, choose one.
The action is approved once per URL. Desktop executable and folder grants
do not allow navigation. When the destination needs research, the browser
tool group also offers public web tools on-device or paid search in hybrid mode.

`open_in_app_browser` uses Windows accessibility controls to create a
browser tab in an existing Code.exe window. It requires the built-in
[integrated browser](https://code.visualstudio.com/docs/debugtest/integrated-browser).
No VS Code extension, debugging port or source change is needed. The
adapter recognizes English and Simplified Chinese controls. If VS Code
does not come forward, switch to the selected window. If the entry is
hidden, open the browser once with Ctrl+Alt+/ before trying again.

Only HTTP and HTTPS navigation is supported. A verified address confirms
the address bar, not successful page loading or playback. If the window,
focus or address cannot be matched, the tool does not fall back to the
system browser. This first adapter targets VS Code explicitly. It does
not infer the caller from a chat request or control Studio, arbitrary hosts,
page content, accounts or media. The Studio bridge does not expose it.

The offline suite uses fake windows. An optional real check requires
`CASTORICE_TEST_CODE_PID` set to the PID of a dedicated VS Code instance
with one visible window. In `castorice_backend`, run
`python -m unittest test_embedded_browser.IntegratedBrowserSmoke`.
It navigates twice to unique addresses on a temporary loopback server
and checks the requests and the integrated address bar. To exercise a
local model instead of recorded tool calls, set
`CASTORICE_TEST_BROWSER_MODEL` to an installed Ollama model name.
