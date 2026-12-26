# 在聊天消息里确认启动应用

适用版本为 Windows Hub **1.7.0-preview.2** 和同一提交的 Go SDK。客户端按能力字段协商。原有配对、自动选择、实际启动和结果回执保持独立。已允许把消息发送到 Hub，不代表已同意启动程序。

## 给 Studio 会话的接入清单

1. 在 `internal/mdbridge/protocol.go` 解析下方新增字段，在 `state.go` 按请求、步骤和短期引用保存显示状态。引用仅存内存，不能作为审批凭证、写入模型上下文或从历史恢复。
2. 在 `internal/app/qa_bridge_view.go` 的 `bridgeCard` 对应位置留白，统一渲染一处「等待授权」和一个「回到审批区」入口。入口负责定位会话、滚动到步骤并刷新布局。操作按钮、标题、详情及选择均由 Hub 原生窗口绘制。不要在 Studio 重绘可操作的副本。
3. Studio 原生进程负责传布局，聊天区的滚动、布局、缩放、主题、前后台、窗口移动和全屏切换都要通知它。请勿让浏览器脚本直接访问配对令牌。普通聊天和全屏聊天复用原顶层 HWND。子控件的坐标要先转换到顶层窗口客户区。
4. 不阻塞 SSE 读取或 UI 线程。收到同一 `step.end`、整轮结束、取消或断线就停止发送位置，清空引用，平滑收起占位。保留原始工具回执、补充说明和最终文字，延用 Studio 的去重展示。仅提交启动请求与新窗口已就绪仍有区别。不要再次执行操作。

## 协商和事件

独立配对后调用 `GET /api/v1/host/capabilities`。原 `/api/v1/md/capabilities` 也可用。以下仅展示相关字段。

```json
{"dispatch":{"version":1,"native_review":1,"chat_review":1}}
```

仅当客户端也支持完整布局生命周期、当前为允许工具的会话且有可绑定窗口时，才在启动新一轮时显式传入 `review_surface`。示例使用 `POST /api/v1/host/turns`，也兼容 `POST /api/v1/md/turns`。请替换示意的路由摘要、请求 ID 和十进制 HWND。原有自动模式的省略工具范围与显式空数组含义不变。

```json
{
  "request_id":"chat_review_demo_001",
  "route_id":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "space_id":"main","session_id":"demo","dispatch":"auto",
  "owner_window":123456,"review_surface":"chat","lang":"zh-CN",
  "messages":[{"role":"user","content":"帮我打开桌面的云原神"}]
}
```

当 `launch_app` 需要确认时，在原 SSE 流中收到以下事件。已经记住且通过校验的目标可直接返回执行结果。不要假设每轮都有等待事件。

```text
event: step.progress
data: {"type":"step.progress","step_id":"step1","progress":null,"detail":"请在本条消息中确认启动目标。","review_at":"hub","review_surface":"chat","review_ref":"0123456789abcdef0123456789abcdef","review_height_dip":100}

```

只有 `review_at=hub` 且 `review_surface=chat` 和引用齐全时留位。通过相同配对、同一进程的另一个本机 HTTP 连接报告布局，保留发起 SSE 的连接。拒绝网页来源和不同进程。主机使用已配对的 IPv4 回环地址。客户端不得访问管理页私有接口、发送同意或转交审批给模型。

## 布局接口

`POST /api/v1/host/turns/{request_id}/reviews/{review_ref}/layout`，沿用配对 Bearer 认证，内容类型为 `application/json`。无论 SSE 使用哪个前缀，布局都走此地址。

```json
{
  "step_id":"step1","seq":1,"visible":true,
  "slot":{"x":720,"y":300,"width":500,"height":170},
  "viewport":{"x":680,"y":90,"width":580,"height":700},
  "scale":1.25,"theme":"dark"
}
```

- `slot` 是卡片占位，`viewport` 是扣除固定工具栏、输入框等遮挡后的聊天可见区。两者使用已验证窗口客户区左上角为原点的物理像素，不能传屏幕坐标。Hub 另外校验客户区边界。只显示完整卡片，放不下时整卡隐藏。
- `scale` 为每 DIP 对应的物理像素数，范围 0.75 至 4，默认为 1。坐标已换算过，Hub 不会再次乘以缩放。主题接受 `dark` 或 `light`。卡面使用半透明渐变，不读取文档像素。需要背景模糊时由 Studio 在留位底层处理。
- 保留 296 至 470 DIP 的原有布局宽度，卡面左对齐，实际绘制宽度为 264 至 300 DIP。初始高度由事件指定，单目标 100 DIP，多目标 216 DIP。菜单需要额外 84 DIP，详情需要额外 114 DIP。按最近响应更新占位，像素值向上取整。调整高度后立刻重报，避免等卡片可见才调整造成卡死。
- 每个引用的 `seq` 从 1 递增至多为 2^53−1。位置改变立即发送，显示期间每 250 毫秒续报。850 毫秒未收到有效布局，卡片隐藏并丢弃旧点击。位置、窗口尺寸或显示状态改变后至少稳定 250 毫秒才可点击。
- 切换会话、遮挡、离开聊天区或切换全屏布局前，立即提交隐藏帧。不要等定时器。返回后沿用本轮引用，用更高序号的新布局恢复。顶层窗口销毁后不能把原审批转移给另一个 HWND。

```json
{"step_id":"step1","seq":2,"visible":false}
```

成功响应示意如下。定位接口只报告显示状态。实际审批结果以 SSE 为准。

```json
{"seq":1,"state":"settling","height_dip":100,"min_width_dip":296,"heartbeat_ms":250,"expires_ms":850}
```

| 状态或错误 | Studio 应如何处理 |
| --- | --- |
| `settling`、`visible` | 保持留位和续报。忽略过期响应，等待用户操作。 |
| `needs_space`、`clipped` | 按响应扩展占位，提示「回到审批区」。空间不足时可引导打开全屏聊天。 |
| `inactive`、`hidden`、布局超时 | 返回原窗口和会话，重新定位并发送新帧。保持同一轮。 |
| 409 `review_layout_stale` | 丢弃过期帧。若已提交，等待终态，禁止重发启动请求。 |
| 409 `review_inactive`、401 或 403 | 停止布局并清理本地卡片，检查配对、进程与原请求状态。 |
| 422 | 检查几何、类型和字段。额外决策字段会被拒绝。 |
| 403 `chat_review_unavailable` 或 409 `chat_review_window_unavailable` | 发起阶段协商或窗口验证失败，提示检查窗口和能力。不要静默切换弹窗或自动重放。 |

没有协商时省略 `review_surface`，保留原生弹窗或原管理页路径。只有 `launch_app` 使用新卡。代码、安装、敏感外发等保留原审批。首次布局 30 秒未到时拒绝本次操作，已主动发隐藏帧的会话受本轮审批总超时限制。管理页与卡片竞争同一决策，临时缺权的启动仅允许 Hub 本机界面确认。

## Go SDK

```go
turn, err := caps.PlanCommon(space, session, prompt)
if err != nil { return err }
if caps.Dispatch.ChatReview == 1 && canReportLayout {
    if err := caps.EnableChatReview(&turn, hwnd); err != nil { return err }
} else if caps.Dispatch.NativeReview == 1 && hwnd != 0 {
    if err := caps.AttachWindow(&turn, hwnd); err != nil { return err }
}
// 继续使用原 client.Start。将等待事件交给布局线程。
```

```go
placement, err := client.PlaceReview(ctx, turn, event, hub.ReviewLayout{
    Seq: seq, Visible: true, Scale: 1.25, Theme: "dark",
    Slot: &hub.ReviewRect{X:720, Y:300, Width:500, Height:170},
    Viewport: &hub.ReviewRect{X:680, Y:90, Width:580, Height:700},
})
// 离开时递增 seq，并保持原请求有效直至隐藏帧发出。
_, hideErr := client.PlaceReview(ctx, turn, event, hub.ReviewLayout{Seq: seq+1})
```

## 独立验收

预览包不走正式更新通道。开发机完成仓库的环境准备后，在仓库根目录执行以下命令。交互预览和窗口自检只使用演示数据，不访问运行中的服务。自检期间让预览保持前台。

```powershell
.\.venv\Scripts\python.exe scripts\preview_chat_review.py
.\.venv\Scripts\python.exe scripts\preview_chat_review.py --check
.\.venv\Scripts\python.exe -m unittest discover -s castorice_backend -p test_chat_review.py
.\.venv\Scripts\python.exe -m unittest discover -s castorice_backend -p test_app_dispatch.py
Push-Location sdk/go
go test ./...
Pop-Location
```

- 在演示窗口用「新请求」测试默认单次、切换范围后再次确认、详情、拒绝、Esc 和关闭。用「多目标」确认未选时不能提交。切换主题、全屏、会话和断线均不得启动程序。演示不保存长期许可。
- 回环自动测试使用临时配对和记录式启动器，覆盖记住与撤销、管理页竞争、拒绝其他客户端及错误进程、取消、断流、撤权、渲染失败和旧客户端回退。
- 联调时为临时 Hub 进程指定隔离的 `CASTORICE_DATA_DIR` 和空闲的 `CASTORICE_HUB_PORT`，使用独立测试配对。不要导入生产凭据或切换正式安装。待 Studio 完成布局上报，再在侧栏和全屏各走一轮授权流程。

## 1.7.0-preview.13 · 应用内操作审批

已配对的原生客户端先检查 dispatch.inline_review、chat_review 和 native_review 均为 1，再通过 Go SDK 的 EnableInlineReview 发送 review_surface=chat、inline_review=true 和经校验的 owner_window。旧版 EnableChatReview 继续只请求启动卡片。

每个 step.progress 的 review_kind 表示本次审批的动作。云端推理、云端工具、工具结果外发分别使用 cloud_inference、cloud_tool、cloud_export。其余操作沿用工具名。一个步骤可能先执行本机操作，再独立确认发送结果。请以 review_ref 区分并排队，不要仅按 step_id 去重。普通聊天和全屏的留位、尺寸回执、隐藏与心跳协议不变。收到 review_inactive 后释放当前留位并处理下一张卡片。

原生层验证来源、展示目标和可翻页的完整内容，接收点击。聊天客户端只能提供位置，不能代用户授权。非启动类审批不提供永久同意。窗口失活、卡片被遮挡或布局过期时不接受点击。未协商此能力的旧客户端继续使用原先审批路径。

## preview.14 登录内授权

dispatch.session_review=1 时，已启用 inline_review 的原生客户端可在普通文字请求中传入 login_id 和 history_rounds（0、3、6、12、24、49）。login_id 使用本次登录随机值，不保存，退出、重新配对或恢复逐次确认时更换。history_rounds 表示可带入的完整问答轮数上限。history_budget 表示历史文本的估算 token 预算，支持 4096、8192、16384、32768。客户端和服务分别核算，授权绑定预算，增加预算需重新确认。发送到 Hub 和向云端发送是两次独立选择。云端授权仅由 Hub 原生卡片的显式确认产生，按配对、窗口、登录、路由、配置、目标、工具范围及上下文范围隔离。文档、图片、工具结果及团队任务不能复用。不同范围的首次发送须重新确认。

## preview.15 工具目录与播放提议

普通问答协商 dispatch.proposals=1 后可在请求中设置 proposals=true。模型可通过 request_song、request_screening、request_weather、ask_media_kind 提出目标。仅处理当前流中已完成的对应 step.end.output，重新验证参数。提议工具自身不查询、不打开、不播放。客户端应展示完整目标和可选平台，用户确认后才能调用本地执行器。拒绝或关闭时不重试，不从模型普通文本中提取命令。

同时支持 dispatch.request_access=1 的配对客户端可显式设置 request_access=true，必须同时开启 inline_review 和 proposals。模型可见当前应用允许申请的目录状态。只有兼容当前模型、运行环境及前置权限的函数可发起临时申请。禁止通过此机制直接传递宿主绑定、账户、密钥或跳过原有单项操作和外发审批。app_permission 在当前步骤上以独立 review_ref 展示。拒绝停止后续工具执行。仅本次仅批准此次请求；在允许持久化的工具上，选择始终允许后在本轮结束时按原配对修订保存，可在应用接入中撤销。

### preview.16 配对工具
自动调度时省略 tools 才能沿用中枢默认范围，显式空数组保留用户手动取消工具的意图。申请权限仍需要协商 inline_review 和 request_access。可见的目录不代表获准执行。
当 dispatch.bili_proposal 为 1 且应用能核验发布账号时，可在 auto 请求同时设置 proposals 和 bili_proposal 为 true。request_bilibili 的输入与输出均为空对象。应用只从本轮用户原文构造检索条件，等待用户确认，忽略模型生成的网址。拒绝或取消后不得继续。

### preview.17 媒体工具协商

配对客户端每轮读取 `dispatch.media_tools`，只将应用实际能承接的已知名称交集放到请求的 `media_tools` 数组。没有交集时省略字段。Go SDK 对应 `Dispatch.MediaTools` 和请求的 `MediaTools`。仅在 `dispatch="auto"`、`proposals=true` 的纯文字聊天中使用，不适用于文档选区、宿主绑定、仅对话或已取消工具的请求。旧客户端继续沿用原协议。

- `request_radio` 只提出电台名 `{"title":"暖声故事"}`，由应用显示搜索词，确认后再查找节目。
- `request_bili_live` 只接受空对象。应用使用本轮原文和已安装的频道表解析账号，展示确认卡后再核验直播状态。只允许直播中的房间，不播放轮播录像。

字段不能提供脚本、工具定义、权限或网址。中枢对未知、重复、未协商的工具名返回 422。客户端忽略未协商的返回值。取消、拒绝、换会话后不继续执行。
