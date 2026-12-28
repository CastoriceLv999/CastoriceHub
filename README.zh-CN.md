# Castorice Hub

[English](README.md) · 简体中文

[![Windows checks](https://github.com/CastoriceLv999/CastoriceHub/actions/workflows/ci.yml/badge.svg)](https://github.com/CastoriceLv999/CastoriceHub/actions/workflows/ci.yml)

Castorice Hub 是运行在 Windows x64 上的本机 Agent 服务，让多个桌面应用共用同一套模型和工具。它提供本机网页界面，最多调度六个工作单元，并为 Castorice Studio 等应用提供需要配对的本机接口。

| 部分 | 作用 |
| --- | --- |
| 推理 | 本机 Ollama、面壁、百炼和智能调度。使用云端前逐轮征求同意 |
| 工具 | 文档检索、桌面操作、经确认的本机代码、沙箱 Python 和可选的 MCP 服务 |
| 接入 | 短码配对、按应用授权、能力协商和任务进度推送 |
| 维护 | 分版本安装、签名发布信息、进程租约和回退，见 [Go SDK](sdk/go/README.md) |

## 下载

Windows x64 预览版在[发布页](https://github.com/CastoriceLv999/CastoriceHub/releases/tag/hub-preview)，请选择版本号最大的文件。

- **Lite** 的团队成员显示首字母，**Full** 带有七个动态头像，两者功能相同。 两个版本的 preview.25 官方预览包都包含原版背景视频。自行构建时可参考[素材与打包说明](docs/standalone-hub.md)。
- Castorice Studio 用户可以在「设置 → Agent 中枢」中安装，软件会验证发布签名。
- 单独使用时，解压整个 ZIP 后运行 `.\CastoriceHub.exe open`。程序没有 Windows 代码签名，系统可能弹出提醒。

启动、停止、升级和模型设置见[独立运行指南（英文）](docs/standalone-hub.md)。

## 从源码运行

需要 Windows x64、Python 3.13、Node.js 22.12 以上版本和 npm。SDK 需要 Go 1.25 以上版本。

```powershell
git clone https://github.com/CastoriceLv999/CastoriceHub.git
Set-Location CastoriceHub
.\scripts\setup.ps1
.\start-dev.ps1
```

打开[开发界面](http://127.0.0.1:5173/)，本机接口使用 8000 端口。在「应用设置 → 模型与功能」中选择模型。没有安装 Ollama 时，可配置云端服务后使用「云端＋本地 → 智能调度」。调用云端服务可能产生费用。

## 构建与测试

```powershell
.\scripts\test.ps1 -Build
Push-Location sdk\go
go test ./...
go vet ./...
Pop-Location
.\desktop\build.ps1 -Edition Lite
.\.venv\Scripts\python.exe scripts\check_hub.py --exe .\desktop-build\CastoriceHub\CastoriceHub.exe
```

测试使用模拟的模型服务。公开源码可以构建 Lite，构建 Full 还需要七张本地头像 GIF。

## 接入与安全

- 接入 Castorice Studio：[接入说明](docs/castorice-studio.md)、[应用配对](docs/local-pairing.md)、[模型与 API 共享配置](docs/shared-models.md)
- 其他文档见[英文 README](README.md#integration-and-maintenance)。

服务只应监听本机地址。管理界面信任当前 Windows 用户，处理敏感工作时建议使用单独的 Windows 账户。批准前请核对云端服务、文件范围和要执行的代码。不要提交密钥、日志、私钥或本地文档。

源码与 [Castorice AI](https://github.com/CastoriceLv999/CastoriceAI) 分开维护。Castorice Studio 的安装包在 [Castorice Studio 发布仓库](https://github.com/CastoriceLv999/CastoriceStudio-Releases)。

## 许可证

源代码以 [MIT License](LICENSE) 发布，第三方依赖沿用各自的许可证。遐蝶角色、相关游戏美术及其他产品名称归原权利方所有，不在此许可范围内。
