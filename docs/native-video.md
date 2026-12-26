# Studio 接入 Hub 原生播放器

适用于 Hub 1.4.0 的宿主协议 v1。继续使用本机推理、独立配对、逐项授权、短期协商和原有 SSE 流。只在已有授权范围内声明功能。不要为播放安装第二套浏览器。

## 旧版 Studio 立即可用的路径

1. Studio 保持窗口可见，在该轮协商 `browser.open`，并在本轮工具中授权 `web_search`。即使同时声明了 `browser.search`，明确的 B 站官方最新投稿仍由专用核验处理。
2. 用户输入“帮我搜索并播放B站原神官方最新视频”。Hub 按账号检查认证信息、投稿列表、作者 UID、BV 号与发布时间。核验失败即停止。搜索结果排名不能证明投稿属于官方账号。
3. 通过审批后，Hub 将本轮已核实的直链交给 Studio。沿用 `internal/app/agent_hub_browser.go` 中的 `hostOpen`、`media.ParseVideo`、`openFilm`、`observeHostOpen`。旧协议的 `playing`、`paused` 和 `unknown` 均可继续使用。没有播放证据时只报告打开状态。
4. 启用中枢后，保持一轮只进入一次桥接。不要并行调用本地问答入口的 `startBiliVideo`。宿主操作失败、超时、拒绝或中断后，不再切到另一个播放器。用户只要求查询时不播放。

## 新增能力

在 `GET /api/v1/host/capabilities` 检查 `host_protocol.operations`。依次检查操作是否存在、已授权、未被模式限制、当前可执行。首次配对或变更授权时用下表中的授权名。Studio 如继续使用自己的 Go 桥接层，应同步更新 `internal/mdbridge/host.go` 的 offer 类型、`agent_hub_host.go` 的能力选择与调用处理，以及授权页面上的名称。

| 协商能力 | 授权名 | claim 的 arguments | 输出 |
|---|---|---|---|
| `video.latest` | `host_video_latest` | `name`（B 站账号名） | 已核实的最新公开投稿 |
| `video.search` | `host_video_search` | `query` | 标题和直链 |
| `video.series` | `host_video_series` | `query`（保留季、案、集、期和上下集） | 分集标题和直链 |
| `video.play` | `host_video_play` | `player_id`、`url` | 播放器回执 |
| `video.status` | `host_video_status` | `player_id` | 播放器回执 |
| `video.control` | `host_video_control` | `player_id`、`action`（play 或 pause） | 播放器回执 |
| `video.fullscreen` | `host_video_fullscreen` | `player_id`、`enabled`（布尔值） | 播放器回执 |

查找操作只解析信息。可复用 Studio 的 `biliview.Resolve`、`media.ParseSeries` 等逻辑，查询端不得打开播放器。只有获得了真实认证、时间及最新投稿证据时才声明 `video.latest`。无法取得这些字段时，保留 Hub 的 `web_search` 核验。查找操作不需要声明前台播放器。

在已有的 `POST /api/v1/host/negotiate` 请求内增加如下字段。这里展示增量，原有 request、route、instance、scope、revision、space、session 等字段继续传递。独立播放器和内置浏览器分别声明。

```json
{
  "browser": "none",
  "player": {
    "id": "cinema_1",
    "visible": true,
    "providers": ["bilibili", "mango", "iqiyi", "tencent", "youku"]
  },
  "capabilities": ["video.play", "video.status", "video.control", "video.fullscreen"]
}
```

- `id` 使用稳定、不含个人数据的逻辑标识。不要发送系统窗口句柄。切换播放目标、窗口或空间时更新 scope 或 revision，旧请求不再执行。客户端需在 UI 线程执行前重新确认当前 scope 和播放器。
- 只列出实际可处理的平台。额外的 `web` 表示可识别其他公开 HTTPS 视频页面。它不会替代五个已有平台的授权。隐藏或缺少 player 时不能协商前台控制。应用处于后台时仍可提供只读查询。
- 在执行前确定唯一目的地。优先使用平台匹配的原生播放器，再使用可见的 `browser.open`。都不支持时，按本轮授权与工具设置考虑专用 Playwright 或默认浏览器。外部应用使用专用窗口需要独立授权 `mcp_browser`，安装还需要 `allow_mcp_setup`。专用工具的审批在 Hub 处理。
- 每次调用都遵循原有 `approval.required`、`host.call`、claim 和 result。仅在领取成功后执行一次。不要把 claim 成功当作执行成功。无法确定结果时返回 `unknown` 和空输出，不重播。

### 查询示例

`video.latest` 的模拟回执如下，时间为 Unix 秒。只有匹配请求的账号、已认证、确为最新、非未来时间的投稿可用。原神 UID 必须是 401742377。Hub 由 BV 号构造链接。

```json
{"name":"原神","uid":401742377,"bvid":"BV1TESTONLY1","title":"模拟投稿","published_unix":1704067200,"verified":true,"latest":true}
```

`video.search` 和 `video.series` 最多返回十条。用完整标题保留季和案件编号，便于 Hub 二次匹配。

```json
{"sources":[{"title":"示例节目 第十一季 06案（上）","url":"https://video.example/watch/6"}]}
```

### 播放器示例

```json
{"player_id":"cinema_1","url":"https://www.bilibili.com/video/BV1TESTONLY1/","visible":true,"playback":"playing","before_ms":1000,"after_ms":1800,"fullscreen":false,"advertising":false}
```

记录同一播放器、同一视频两次采样的毫秒数。只有页面可见、进度确实前进且未处于广告、拖动、缓冲或结束状态时才报告 `playing`。其他状态包括 `paused`、`waiting`、`ended`、`missing`、`error`、`blocked` 和 `unknown`。播放器 ID 和打开目标必须与请求一致。全屏回传实际值。新协议的 `video.play` 包含启动和核验，不要紧接着再发送一次 play。

## Go SDK

使用 [VideoActions](../sdk/go/video.go)。在现有 Host 上注册已实现的回调，保留原有 Review 和 Current，协商成功后用同一个 Host 调用 RunHost。方法签名见 [Go 测试](../sdk/go/video_test.go)。如果使用旧版 Hub，先检查能力目录，只注册旧 `browser.open`。

```go
actions := hub.VideoActions{
    Player: hub.VideoPlayer{ID: "cinema_1", Visible: true, Providers: []string{"bilibili", "mango"}},
    Play: playVerifiedURL,
    Status: sampleCurrentPlayer,
    Control: setPlaying,
    Fullscreen: setFullscreen,
}
if err := actions.Register(&host); err != nil {
    return err
}
if err := client.Negotiate(ctx, &turn, host); err != nil {
    return err
}
return client.RunHost(ctx, turn, host, observe)
```

验收时分别测试旧版、仅原生、原生与浏览器同时可用、播放器隐藏、平台不支持、审批拒绝和超时。核对实际打开次数与媒体回执。自动化测试使用模拟宿主，真实 Studio 仍需接入和现场验收。
