# 可见浏览器和 Studio 播放接入

Hub 1.4 起，视频任务优先使用[宿主原生播放器](native-video.md)。下面说明可见浏览器和旧版宿主路径。

Hub 1.3.0 沿用现有配对、协商、审批和 SSE 事件流。客户端无需升级协议版本。旧版 Studio 可以继续使用原来已获授权的操作。

## 本机使用

在 Windows 安装 Node.js 和 Edge 或 Chrome。在中枢设置的「MCP 工具」启用 Playwright 并保存。可以在这里安装锁定的 Playwright MCP，或者通过智能选择处理首次安装。Lite 和 Full 使用相同代码，均按需安装 MCP。

在启用了智能路由的本机模式下试用以下指令。

- 帮我搜索并播放大侦探11季第六案
- 用可见浏览器搜索博物馆开放时间
- 在 https://www.bing.com/ 搜索天文台
- 在 https://example.org/ 按下 PageDown
- 播放 https://example.org/video
- 暂停播放、继续播放、检查播放状态、视频全屏、退出全屏（每次一条）

也可在 Hub 网页选择 Playwright MCP 或用 `/playwright` 明确指定。播放网址示例仅说明格式。默认只允许 HTTPS 公网域名。站内输入仅支持明确的搜索框，按键限定为上下方向、翻页、Home、End 和 Escape。点击需要使用当前页面上唯一匹配的按钮或链接名称。未提供网址的普通资料检索和原有 B 站专用查询仍可沿用原流程。

安装、仅本轮启用和执行分别审批。关闭自动选择 MCP 时，已安装且启用的 Playwright 可以请求本轮加载。停用整个服务或切到完全离线会使相关操作失效。独立配对的应用需单独获授 `mcp_browser`，安装还需 `allow_mcp_setup`。可见窗口操作由 Hub 确认。拒绝或失败结束当前操作，不会自动再开一个浏览器。

## 专用窗口

首次登录请在 Hub 的独立窗口手动完成。浏览器配置存放在中枢数据目录下的 `.hub-browser/profile`，与原有无界面临时会话分开。该配置由同一 Windows 用户的 Hub 共享。登录状态是否有效取决于站点会话和过期策略。关闭窗口会保留配置。清除配置会关闭专用窗口，删除其中的登录状态、缓存和历史。在设置中点击「清除专用数据」并确认。该操作不会清理个人浏览器、其他设备或 Hub 的对话记录。

- 一次执行一个可见任务。播放器后续操作会核对原始网页和发起方。审批卡上检查关键词和目标地址，网页标题属于外部内容。
- 打开搜索候选前需批准目标。浏览器通过本机临时代理连接公开 HTTPS 站点及其资源。只有已配置的本机 HTTPS 代理可处理特殊的合成 DNS 地址。
- 可见工具使用经过限定的页面检查和媒体控制，模型没有 JavaScript 入口。页面快照、用户 Cookie 和个人浏览器配置不会作为工具结果交给模型。审核过的目标和来源可出现在对话中。
- 搜索会区分季、案、集、期，筛除常见片花及搜索页。同一案可能有上下集。出现多个匹配项时，专用窗口路径要求在审批卡中选择一个。网页索引和站点布局会变化，不能确保总有匹配结果。
- 播放回执只说明当前可见视频的进度。广告、试看片段和正片可能使用同一个播放器。登录、会员、地区限制、验证码、播放器位于跨域框架或广告遮挡都可能需要手动处理。全屏以浏览器实际状态为准。

## Studio 端

1. 通过独立应用配对获取工具清单。在原有 `/api/v1/host/negotiate` 里按实际能力声明 `browser` 和能力列表。不要宣称隐藏的 WebView 可见。仅已协商且已授权的功能会进入本轮。
2. 对有前台播放器的本地推理请求，建议组合 `browser.search`、`browser.open` 和 `browser.media`。只有 `browser.open` 时，未提供链接的请求还需要可用的搜索工具。隐藏浏览器不能接收前台打开、媒体控制或交互命令。
3. 在授权范围内发送 `dispatch=auto` 和本轮允许的工具子集。没有所需前台能力、希望允许 Hub 使用专用窗口时，传入 `mcp_browser`。查询当前 route 的可用项，避免照搬另一个设备的工具清单。旧版共享密钥不会获得这项权限。
4. 通过 `approval.required` → `host.call` → claim → result 完成原有流程。由中枢审批的事件在中枢界面处理。一个 call ID 只能执行一次，超时或结果不确定时不得重放。宿主已接手后不因播放失败启动第二个浏览器。
5. SDK 使用 `github.com/CastoriceLv999/CastoriceHub/sdk/go`。构造已有的 `hub.Host`，保留原有 search 和 open handlers，设置 `Browser: "visible"`。用 `(hub.BrowserActions{Media: onMedia, Interact: onInteract}).Register(&host)` 注册已实现的回调，随后调用 `Negotiate`。未实现的回调留空。浏览器句柄、URL、作用域和页面版本在 UI 线程执行前再核对一次。

### browser.media

授权名为 `host_browser_media`。参数包含 `action` 和 `url`。允许的动作有 `play`、`pause`、`status`、`fullscreen`、`exit_fullscreen`。有 URL 时必须仍为相同页面。空值只操作已绑定的当前可见播放器。对当前视频采样两次，排除跳转、暂停、缓冲和结束状态。示例回执如下。

```json
{"url":"https://video.example/show","visible":true,"playback":"playing","before_ms":1020,"after_ms":1870,"fullscreen":false}
```

`playing` 要求后一次的毫秒数严格更大。其他可选状态包括 `paused`、`waiting`、`blocked`、`missing`、`ended`、`error`、`unknown`。缺少进度证据时不要报告播放成功。旧 `browser.open` 仍支持其原始的三种状态。

### browser.interact

授权名为 `host_browser_interact`。请求中的 `url`、`action` 和 `text` 均由用户原话限定。只在指定页面搜索、按允许的导航键或点击完全匹配的控件。禁止将输入当作脚本、CSS 选择器或快捷键组合执行。示例请求如下。

```json
{"url":"https://www.bing.com/","action":"type","text":"天文台"}
```

`type` 表示向搜索框输入并提交，`click` 按显示名称定位，`key` 只接受上述导航键。成功时返回已审核的操作页面 `url`、`visible: true` 和可选的 `playback`。页面或作用域变化、控件不唯一、权限不足时返回失败，保留用户接管机会。

## 开发验证

运行 `scripts/test.ps1 -Build` 和 Go SDK 测试。开发目录按 `scripts/mcp/package-lock.json` 安装到 `.mcp/playwright` 后，可用 `.venv/Scripts/python.exe scripts/check_browser.py` 在临时专用窗口生成静音视频，检查播放进度、暂停、恢复和全屏回执。该测试不会访问真实会员内容。
