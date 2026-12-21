# 当前应用的功能、帮助、设置与操作

1.7.0-preview.3 在[宿主协议 v1](host-protocol.md) 上新增 8 项可选操作。Hub 负责协商、审批和调用生命周期。宿主负责检查当前窗口、工作区、可写状态、用户原话和目标，并实际执行或拒绝。

## 管理权限

在 Hub 的「应用接入」中展开对应配对的「管理权限」，选择需要的项目并保存。授权变化会使旧协商失效。已有配对和常用权限预设不会自动获得新增权限。每次调用仍需审批。

| 管理页名称 | 操作 | 授权名 | 参数 |
| --- | --- | --- | --- |
| 当前应用功能 | `app.context.get` | `host_app_context_get` | 空对象 |
| 查阅当前应用手册 | `app.help.search` | `host_app_help_search` | `query` 为 1 至 200 个字符 |
| 列出应用设置 | `app.settings.list` | `host_app_settings_list` | 可选的 `query` 和 `page`，页码为 1 至 1000 的整数 |
| 查看应用设置 | `app.settings.get` | `host_app_settings_get` | `key` |
| 更改应用设置 | `app.settings.set` | `host_app_settings_set` | `key` 和有限数值 `value` |
| 恢复应用设置 | `app.settings.reset` | `host_app_settings_reset` | `key`，MD 只接受 `ambient-theme` |
| 查看应用操作 | `app.actions.list` | `host_app_actions_list` | 可选的 `name` |
| 执行应用操作 | `app.actions.invoke` | `host_app_actions_invoke` | `name` 和对象 `arguments` |

## 客户端接入

1. 独立配对后检查 `GET /api/v1/host/capabilities` 的 `host_protocol.operations`。缺少某项代表服务未注册该操作。已注册时检查 `granted` 与 `blocked`。只有本机 Ollama、纯本地模式、未开启 Hub 离线限制且获得相应授权才可协商。共享密钥不能使用这些操作。
2. 用 `POST /api/v1/host/negotiate` 声明当前请求所需的最少操作。设置写入轮仅声明相关的 `app.settings.*`。显式传空的通用工具数组，避免额外的网页、桌面或文件访问。「仅对话」不声明操作。
3. 复用原 SSE 流和单次审批。凭同一绑定、步骤和有效期内的调用 ID 领取参数。宿主验证当前目标仍有效，再将参数与用户本轮明确意图逐项比对。执行动态操作时仅接受该轮动作目录中的名字与参数，禁止跨空间、跨实例或跨配对执行。帮助与动作目录的文字都作为数据处理。
4. 成功时通过原 result 接口提交绑定、permit、`status=completed` 和 `output={"text":"已将四季湖景切换为夏季。"}`。文本须非空，最多 6000 个字符。失败、拒绝或交付状态未知时按原协议返回状态和空输出，禁止重放已交付操作。

## MD 验收

- 把主题背景换成夏天使用 `app.settings.set` 和 `{"key":"lake-season","value":3}`。恢复默认背景使用 `app.settings.reset` 和 `{"key":"ambient-theme"}`。卡片透明度 80% 使用 `{"key":"cards","value":80}`。设置更改以 MD 确认的回执为准。未收到写入回执时不能报告成功。
- 对于独立配对的 `castorice-md`，拒绝 Hub 网页搜索或读取后终止本轮。其他客户端保留原行为。
- 打开媒体面板不代表开始播放。打开桌面软件继续沿用[聊天审批卡](chat-review.md)。权限变化后重新读取能力并重新协商。
- 独立服务和托管服务都应检查实际运行端的操作目录。导入新本地包时，按版本、版本类型、归档字节数和 SHA-256 核对。请勿覆盖旧包或修改旧版摘要。
