# 共享 Agent 模型与 API v1

Hub 1.7.0-preview.9 起，同一个 Windows 用户和 Hub 实例中，已独立配对的宿主共享 Agent 默认推理配置。各宿主必须保持独立的 client_id 和配对凭据。不会同步私人对话、文档、工具授权或个人资料。其他应用需要接入 Hub 才能使用，不能跨设备复制凭据。

## 调用流程

在 sdk/go 中通过既有 Pair 或 Restore 后的 Link.Connect 建立客户端，校验 Service.ConfigurationVersion == 1。只有人主动点击保存时才调用 SetModelConfig，并传入本进程前台窗口句柄。Hub 对发起进程、配对、修订号进行校验，使用原生窗口确认一次。开发服务器没有原生确认能力时拒绝写入。不要把接口暴露给大模型。

~~~go
cfg, err := client.ModelConfig(ctx)
if err != nil { return err }
choice := hub.ModelChange{
    Revision: cfg.Revision, Mode: "modelbest",
    ModelBestModel: cfg.Vision[0], OwnerWindow: hwnd,
    APIKey: input, // 用户新输入的密钥。空值保持已存密钥
}
saved, err := client.SetModelConfig(ctx, choice)
if err != nil { return err } // 409 重新载入，禁止自动重发
return showSaved(saved)
~~~

使用前应确认 Vision 列表非空。WatchModelConfig(ctx, 6*time.Second, callback) 首次返回快照，随后按修订号与可用状态变化通知。界面隐藏时取消上下文。已编辑内容发生版本冲突时提示重新载入，不能自动覆盖。

## HTTP

使用 SDK 自带回环身份核验和配对认证。GET /api/v1/host/configuration 只返回版本、修订号、模式、模型选项、凭据是否存在和验证状态。POST 同路径提交 revision、owner_window、mode。允许 local、offline、hybrid、cloud（百炼）、modelbest（面壁）。hybrid 额外提供 provider 为 dashscope 或 modelbest。可选 local_model、modelbest_model、api_key、allow_points、verify_tools。面壁文本模型需要明显的积分确认。勾选验证时会向面壁发送合成的工具请求，未通过时不保存。未验证的密钥不代表可用。

成功返回新快照。403 未授权或未获原生确认，408 确认超时，409 配置已更新，422 参数或模型不合法，502 工具验证失败。写入无回执先重新读取。不要记录请求体、API Key 或配对密钥。仅支持固定服务端点，配置文件由 Hub 按 Windows 用户保护。

## preview.11 · Shared model catalog

When GET /api/v1/host/configuration returns catalog_edit=true, use the returned vision, text and dashscope_models lists. Keep the revision and re-read after conflicts. The provider addresses remain fixed. A new ID is not a URL or a key.

To add and activate a model, submit a normal approved configuration change with add_model=true and the new cloud_model (DashScope) or modelbest_model (ModelBest). New ModelBest IDs require explicit allow_points=true. Hub sends a synthetic tool-call probe after approval. A failed probe leaves the key, catalog, routing and revision unchanged. Custom ModelBest IDs have no assumed vision support or free tier.

To remove a listed ID, send only revision, current mode, owner_window, optional theme, remove_provider (modelbest or dashscope), and remove_model. The configured model of each provider is protected, even in local mode. Removal changes the shared catalog only. Clients must not automatically retry writes or expose stored keys.

## Shared custom platforms (Hub 1.7.0-preview.12)

Use the same paired GET and POST /api/v1/host/configuration. In the Go SDK, check ModelConfig.PlatformEdit, list Platforms (enabled entries only in the picker) and prefer ActivePlatform over the built-in mode whenever nonempty. The built-in mode is retained as the fallback. WatchModelConfig reports revisions. Chat through the paired Agent endpoint to use the globally active provider. Stored API keys never appear in the catalog.

Use SetModelConfig with the snapshot Revision, Mode, OwnerWindow and Theme. All actions need a native approval. Never automatically retry a write or infer approval from a chat message.

- PlatformAction=discover accepts PlatformName, PlatformURL, Protocol=openai_chat, PlatformIcon (cloud, star, spark or globe) and APIKey. For editing, include PlatformID. The existing key can only be reused with the identical normalized destination. GET /models returns up to 400 choices as DiscoveredModels without a revision change. A manually entered model ID is also supported.
- PlatformAction=save also requires PlatformModel. POST /chat/completions must return the synthetic tool call before the platform becomes active. A key replacement resets the list of previously verified models. A failed verification does not change stored configuration. To verify another model, edit the same ID and save with the new PlatformModel.
- PlatformAction=select takes PlatformID and an already verified PlatformModel. An ordinary built-in configuration save switches back to built-in inference. The selected cloud receives subsequent authorized Agent requests, potentially including user text and excerpts.
- enable, disable, up, down and delete take only PlatformID plus the common fields. remove_model also takes PlatformModel. Switch before disabling or deleting the active provider. A revision conflict requires a new read and explicit review.

Only HTTPS on the public default port and bearer credentials are supported. The base URL ends before /models or /chat/completions. Redirects, private network destinations, image inputs and provider-native hosted tools are excluded. This protocol does not implement Anthropic Messages, Gemini native requests, OAuth or signature authentication.
