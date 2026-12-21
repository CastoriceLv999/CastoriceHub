import asyncio
import io
import json
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, File, HTTPException, Request, UploadFile
from PIL import Image
from providers import modelbest

def settings_router(config, assets, invalidate, mcp_hub=None, custom_mcp=None, installer=None):
    @asynccontextmanager
    async def lifespan(app):
        try:
            yield
        finally:
            if mcp_hub is not None:
                await mcp_hub.visible.close()
            if custom_mcp is not None:
                await custom_mcp.close()
            if installer is not None:
                await installer.close()

    router = APIRouter(prefix='/api/settings', lifespan=lifespan)

    def guard(request):
        origin = request.headers.get('origin')
        if origin and urlsplit(origin).hostname not in ('localhost', '127.0.0.1', '::1'):
            raise HTTPException(403, '设置仅允许从本机应用操作')

    @router.post('/modelbest/probe')
    async def check_modelbest(request: Request):
        guard(request)
        if request.headers.get('x-castorice-settings') != '1' or request.headers.get('authorization'):
            raise HTTPException(403, '请在中枢设置中手动验证')
        body = await request.json()
        with config.lock:
            route = config.runtime('agent')
            route = route.get('adaptive_cloud', route)
            if (not modelbest.valid(route) or body != {'model':route['model'], 'revision':config.value['revision']}):
                raise HTTPException(409, '请先保存所选面壁云端配置')
            signature = config.mb_signature(route)
            config._mb_verified = None
        try:
            ok = await modelbest.probe(route)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        except httpx.HTTPError:
            raise HTTPException(502, '面壁工具能力验证连接失败') from None
        with config.lock:
            if signature != config.mb_signature() or body['revision'] != config.value['revision']:
                raise HTTPException(409, '配置发生变化，请重新验证')
            if ok:
                config._mb_verified = (signature, time.monotonic() + modelbest.PROBE_TTL)
        return {'tools_verified':ok}

    @router.get('')
    async def read(request: Request):
        guard(request)
        return config.public()

    @router.put('')
    async def save(request: Request):
        guard(request)
        before = config.runtime('embedding')
        result = await asyncio.to_thread(config.save, await request.json())
        if mcp_hub is not None:
            mcp_hub.revoke()
        if custom_mcp is not None:
            custom_mcp.revoke()
        if installer is not None:
            installer.revoke()
        if before != config.runtime('embedding'):
            invalidate()
        return result

    @router.get('/mcp')
    async def mcp_inventory(request: Request):
        guard(request)
        if installer is not None:
            return installer.inventory()
        return {'servers': mcp_hub.inventory() if mcp_hub else []}

    @router.post('/mcp/playwright/profile')
    async def browser_profile(request: Request):
        from agent.mcp_bridge import BridgeError
        guard(request)
        if (not mcp_hub or request.headers.get('x-castorice-settings') != '1'
                or request.headers.get('authorization') or request.headers.get('sec-fetch-site') == 'cross-site'):
            raise HTTPException(403, '请通过中枢设置管理专用浏览器')
        body = await request.json()
        win = mcp_hub.visible
        try:
            if body == {'action':'close'}:
                await win.close()
            elif body == {'action':'clear', 'confirm': 'clear-hub-profile'}:
                await win.clear()
            else:
                raise HTTPException(400, '请确认操作')
        except (BridgeError, OSError):
            raise HTTPException(409, '专用浏览器正在使用或目录不可用，请关闭窗口后重试') from None
        return win.inventory()

    @router.post('/mcp/{key}/install', status_code=202)
    async def install_mcp(key: str, request: Request):
        from agent.mcp_bridge import BridgeError, VERSIONS
        from agent.mcp_install import CATALOG
        from agent.text import text
        guard(request)
        if request.headers.get('x-castorice-settings') != '1':
            raise HTTPException(403, '请从设置页管理安装')
        if installer is None or key not in CATALOG:
            raise HTTPException(404, '未注册的 MCP 服务')
        try:
            body = await request.json()
            if body == {'version': VERSIONS[key]}:
                return installer.start(key)
            if isinstance(body, dict) and set(body) == {'cancel'}:
                installer.cancel(key, body['cancel'])
                return {'state': 'cancelling'}
        except BridgeError as exc:
            raise HTTPException(409, text('zh-CN', 'mcp.' + str(exc))) from None
        except ValueError:
            pass
        raise HTTPException(400, '安装请求无效或版本已经变化，请刷新后重试。')

    @router.post('/mcp/discover')
    async def discover_mcp(request: Request):
        from agent.custom_mcp import endpoint
        guard(request)
        if request.headers.get('x-castorice-settings') != '1':
            raise HTTPException(403, '请从设置页发现工具')
        if custom_mcp is None or not custom_mcp.available():
            raise HTTPException(403, '自定义 MCP 服务已停用或处于完全离线模式')
        try:
            payload = await request.json()
            if not isinstance(payload, dict) or set(payload) != {'url'}:
                raise ValueError
            url = endpoint(payload['url'])
        except (ValueError, TypeError):
            raise HTTPException(400, '请填写本机地址，例如 http://127.0.0.1:9000/mcp') from None
        try:
            return {'url': url, 'tools': await custom_mcp.discover(url)}
        except Exception:
            raise HTTPException(400, '工具发现失败，请检查本机服务、端口、Streamable HTTP 协议及工具清单。') from None

    @router.post('/mcp/{key}/test')
    async def probe_mcp(key: str, request: Request):
        from agent.mcp_bridge import BridgeError
        from agent.text import text
        guard(request)
        if request.headers.get('x-castorice-settings') != '1':
            raise HTTPException(403, '请从设置页测试连接')
        if not mcp_hub or key not in mcp_hub.servers:
            raise HTTPException(404, '未注册的 MCP 服务')
        try:
            return await mcp_hub.probe(key)
        except BridgeError as exc:
            raise HTTPException(400, text('zh-CN', 'mcp.' + str(exc))) from None

    @router.post('/models')
    async def models(request: Request):
        guard(request)
        connection = config.connection((await request.json()).get('connection'))
        start = time.monotonic()
        try:
            async with httpx.AsyncClient(timeout=15, trust_env=False) as client:
                if connection['provider'] == 'ollama':
                    result = await client.get(connection['base_url'] + '/api/tags')
                    result.raise_for_status()
                    # Ollama says what each model can do (completion, tools, vision, embedding...), so the
                    # settings page can offer only the models that suit a module.
                    entries = [{'id': item['name'], **({'capabilities': item['capabilities']} if isinstance(item.get('capabilities'), list) else {})}
                               for item in result.json().get('models', [])]
                else:
                    if not connection['api_key']:
                        raise HTTPException(400, '请先保存 API Key')
                    result = await client.get(connection['base_url'] + '/models', headers={'Authorization': 'Bearer ' + connection['api_key']})
                    result.raise_for_status()
                    entries = [{'id': item['id']} for item in result.json().get('data', [])]
            return {'models': entries, 'latency_ms': round((time.monotonic() - start) * 1000), 'note': '仅验证连接和列表读取，未生成内容；模型实际能力仍需任务验证。'}
        except httpx.HTTPStatusError as exc:
            raise HTTPException(502, f'服务返回 HTTP {exc.response.status_code}，请检查地址、密钥或账号权限')
        except httpx.HTTPError:
            raise HTTPException(502, '连接失败或超时，请检查服务地址与服务运行状态')

    @router.post('/capabilities')
    async def capabilities(request: Request):
        guard(request)
        body = await request.json()
        connection = config.connection(body.get('connection'))
        if connection['provider'] != 'ollama':
            return {'capabilities': [], 'note': '此服务未提供统一能力检测接口，请以模型说明和实测结果为准'}
        try:
            async with httpx.AsyncClient(timeout=20, trust_env=False) as client:
                response = await client.post(connection['base_url'] + '/api/show', json={'model': body.get('model')})
                response.raise_for_status()
                return {'capabilities': response.json().get('capabilities', []), 'note': '来自本地模型声明，尚不代表任务实测通过'}
        except httpx.HTTPError:
            raise HTTPException(502, '无法读取模型能力，请确认模型已下载')

    @router.post('/asset')
    async def asset(request: Request, file: UploadFile = File(...)):
        guard(request)
        kind = request.query_params.get('kind', 'avatar')
        limit = (10 if kind == 'avatar' else 200) * 1024 * 1024
        ext = Path(file.filename or '').suffix.lower()
        if kind not in ('avatar', 'background'):
            raise HTTPException(400, '媒体用途无效')
        allowed = {'.png', '.jpg', '.jpeg', '.webp', '.gif'} | ({'.mp4', '.webm'} if kind == 'background' else set())
        if ext not in allowed:
            raise HTTPException(400, '不支持此文件格式')
        content = bytearray()
        while chunk := await file.read(1024 * 1024):
            content.extend(chunk)
            if len(content) > limit:
                raise HTTPException(413, f'文件超过 {limit // 1048576} MB 限制')
        if ext in ('.mp4', '.webm'):
            if not ((ext == '.mp4' and content[4:8] == b'ftyp') or (ext == '.webm' and content[:4] == b'\x1aE\xdf\xa3')):
                raise HTTPException(400, '视频文件头与格式不一致')
        else:
            try:
                with Image.open(io.BytesIO(content)) as image:
                    if image.format not in ('PNG', 'JPEG', 'WEBP', 'GIF') or image.width * image.height > 40_000_000:
                        raise ValueError()
                    image.verify()
            except Exception:
                raise HTTPException(400, '图片无效或分辨率过大')
        name = uuid.uuid4().hex + ext
        await asyncio.to_thread((assets / name).write_bytes, content)
        return {'url': '/settings-assets/' + name, 'size': len(content), 'type': 'video' if ext in ('.mp4', '.webm') else 'image'}

    @router.get('/diagnostics')
    async def diagnostics(request: Request):
        guard(request)
        return {'status': 'running', 'data_directory': str(config.path.parent),
                'files': sum(1 for p in config.path.parent.rglob('*') if p.is_file()),
                'bytes': sum(p.stat().st_size for p in config.path.parent.rglob('*') if p.is_file()),
                'agent_engine': 'Pydantic AI：百炼模型或本机 Ollama 模型（联网搜索经百炼）；本机工具（文档检索、OCR、生图、生视频、图表）；Codex 未接入', 'cloud_fallback': False}

    @router.post('/clear-index')
    async def clear_index(request: Request):
        guard(request)
        invalidate()
        return {'message': '内存检索索引已清空，下次文档问答自动重建；原文件未删除'}
    return router
