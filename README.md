# Castorice Hub

[![Windows checks](https://github.com/CastoriceLv999/CastoriceHub/actions/workflows/ci.yml/badge.svg)](https://github.com/CastoriceLv999/CastoriceHub/actions/workflows/ci.yml)

A Windows x64 service for sharing Agent capabilities across desktop applications. Castorice Hub runs a local web interface, coordinates up to six workers, and exposes a paired loopback API for clients such as Castorice MD.

| Component | What it does |
| --- | --- |
| Inference | Local Ollama, ModelBest, Bailian, and adaptive routing with per-turn cloud consent |
| Tools | Document search, desktop actions, reviewed local code, sandboxed Python and optional MCP services |
| Integrations | Short-code pairing, app-specific grants, host capability negotiation and SSE task updates |
| Maintenance | Versioned installation, signed release metadata, process leases and rollback through the [Go SDK](sdk/go/README.md) |

## Run from source

Use Windows x64, Python 3.13 and Node.js 22.12+ with npm. Go 1.25+ is required for the SDK. In PowerShell:

```powershell
git clone https://github.com/CastoriceLv999/CastoriceHub.git
Set-Location CastoriceHub
.\scripts\setup.ps1
.\start-dev.ps1
```

Open [the development UI](http://127.0.0.1:5173/). The local API listens on port 8000. Configure **应用设置 → 模型与功能**. A PC without Ollama can use **云端＋本地 → 智能调度** with an explicitly configured cloud provider. Provider calls can incur fees. The offline test suite uses simulated providers.

## Build and verify

```powershell
.\scripts\test.ps1 -Build
Push-Location sdk\go
go test ./...
go vet ./...
Pop-Location
.\desktop\build.ps1 -Edition Lite
.\.venv\Scripts\python.exe scripts\check_hub.py --exe .\desktop-build\CastoriceHub\CastoriceHub.exe
```

The portable archive is written under `desktop-build/releases/<version>/`. Extract the entire ZIP and run `CastoriceHub.exe open`. The packaged UI and API share [127.0.0.1:18573](http://127.0.0.1:18573/). Keep the service on loopback.

A public checkout builds **Lite** with initials. **Full** uses the same code and requires seven local team GIFs. Both editions work independently. Model weights, MCP installations, personal media, private signing material, databases and credentials are excluded. The SDK includes the public verification key.

## Integration and maintenance

- [Windows application launch receipts](docs/native-review.md#启动结果)

- [In-chat launch approval preview and MD integration](docs/chat-review.md)
- [Native confirmations for paired desktop applications](docs/native-review.md)

- [Common permissions, automatic selection and MD integration](docs/common-permissions.md)

- [Native video sessions, Bilibili dispatch and MD integration](docs/native-video.md)
- [Visible browser, playback verification and MD handlers](docs/visible-browser.md)

- [Setup, model providers and operation](docs/standalone-hub.md) · [Agent and tool guide](docs/agent-guide.md)
- [Adaptive routing and privacy](docs/adaptive-routing.md) · [Team profiles and task recovery](docs/team-protocol.md)
- [Signing, lifecycle and SDK integration](docs/hub-service.md) · [App pairing](docs/local-pairing.md)
- [Tool dispatch](docs/application-dispatch.md) · [Host operations](docs/host-protocol.md)
- [Castorice MD integration](docs/castorice-md.md) · [MD team UI](docs/castorice-md-team.md)

The repository contains the shared FastAPI backend in `castorice_backend/`, the Vite UI in `castorice_vue/`, the Windows launcher and build scripts in `desktop/`, and the client library in `sdk/go/`. It is maintained separately from [Castorice AI](https://github.com/CastoriceLv999/CastoriceAI). The optional Electron application and the MD editor have their own source trees.

Use a dedicated Windows user account for sensitive work. The local management interface trusts the current OS user. Never commit API credentials, logs, private keys or local documents. Review provider destinations, file access and executable code before approval.
