"""Typed Agent adapters for trusted operations. Never import prompts or arbitrary schemas from MCP."""
from __future__ import annotations

import asyncio
import ctypes
import re
from pathlib import Path
from urllib.parse import urljoin
from dataclasses import dataclass, replace
from typing import Callable

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .mcp_bridge import BridgeError, MCPHub, MAX_TEXT, TITLES, public_url
from .mcp_paths import LOCAL, checked_path, supplied_path
from .text import text
from .tools import Rendered, Source, ToolContext, ToolDeclined, ToolError, ToolSpec
from .windows_close import running_windows


class Empty(BaseModel):
    model_config = ConfigDict(extra='forbid')


class Navigate(Empty):
    url: str = Field(max_length=1200, description='Full public HTTPS URL from the current user request.')

    @field_validator('url')
    @classmethod
    def check_url(cls, raw):
        try:
            public_url(raw)
        except BridgeError:
            raise ValueError('Use a public HTTPS address without credentials or custom ports.') from None
        return raw


class Click(Empty):
    target: str = Field(pattern=r'^e[0-9]{1,7}$', description='An exact link or button ref from the last snapshot.')


class Switch(Empty):
    title: str = Field(min_length=1, max_length=160, description='Exact title of a visible window.')


class Tail(Empty):
    lines: int = Field(default=20, ge=1, le=200, strict=True)


class History(Empty):
    count: int = Field(default=5, ge=1, le=20, strict=True)


@dataclass(frozen=True, kw_only=True)
class MCPTool(ToolSpec):
    server: str
    enabled: Callable[[], bool]
    paired_name: str = ''


async def _review(context: ToolContext, server: str, key: str, target: str = '', **details):
    if context.turn_state.get('mcp.declined'):
        raise ToolDeclined()
    summary = TITLES[server] + '\n' + text(context.lang, 'mcp.' + key, **details) + '\n' + target
    try:
        await context.approve(summary.strip(), choices=('once',))
    except ToolDeclined:
        context.turn_state['mcp.declined'] = True
        raise


def _snapshot(client, content: str, context: ToolContext) -> dict:
    page = re.search(r'(?m)^- Page URL: (https://\S+)', content)
    if not page or public_url(page[1]).host != client.origin:
        raise BridgeError('origin')
    url = page[1]
    client.refs = {}
    lines = content.splitlines()
    for i, line in enumerate(lines):
        match = re.match(r'^\s*-\s+(?:button|link)\b.*?\[ref=(e\d+)\]', line)
        if match and len(line) < 350:
            label = line.strip()
            if i + 1 < len(lines) and (link := re.match(r'^\s*-\s+/url:\s*(.+)$', lines[i + 1])):
                try:
                    destination = public_url(urljoin(url, link[1]))
                except (BridgeError, ValueError):
                    continue
                if destination.host != client.origin:
                    continue
                label += '\n' + str(destination)
            client.refs[match[1]] = label
    client.page = url
    cite = context.cite(Source('web', title=client.origin, url=url))
    return {'url': url, 'cite': cite, 'snapshot': content, 'possibly_truncated': len(content) >= MAX_TEXT}


def supplied_urls(prompt):
    return re.findall(r'https://[^\s<>"《》「」“”，。！？；]+', prompt, flags=re.I)


def has_public_url(prompt):
    for link in supplied_urls(prompt):
        try:
            public_url(link.rstrip('.,);'))
            return True
        except (BridgeError, ValueError):
            continue
    return False


def mcp_tools(hub: MCPHub) -> tuple[ToolSpec, ...]:
    async def navigate(context, args):
        supplied = supplied_urls(context.user_prompt)
        if not any(args.url == link or args.url == link.rstrip('.,);') for link in supplied):
            raise BridgeError('url')
        url = public_url(args.url)
        await _review(context, 'playwright', 'read', str(url))
        client = hub.connect('playwright', context.turn_state, url)
        client.refs = {}
        await client.call('browser_navigate', {'url': str(url)})
        return _snapshot(client, await client.call('browser_snapshot', {}), context)

    async def snapshot(context, args):
        client = hub.connect('playwright', context.turn_state)
        if not client.page:
            raise BridgeError('navigate')
        await _review(context, 'playwright', 'refresh', client.page)
        return _snapshot(client, await client.call('browser_snapshot', {}), context)

    async def click(context, args):
        client = hub.connect('playwright', context.turn_state)
        label = client.refs.get(args.target)
        if not label:
            raise BridgeError('ref')
        before = client.page
        await _review(context, 'playwright', 'click', before + '\n' + label)
        # Re-read the actual element after review. A selector or an old id cannot authorize another control.
        current = _snapshot(client, await client.call('browser_snapshot', {}), context)
        if current['url'] != before or client.refs.get(args.target) != label:
            raise BridgeError('ref')
        client.refs = {}
        try:
            await client.call('browser_click', {'target': args.target})
            return _snapshot(client, await client.call('browser_snapshot', {}), context)
        except BridgeError:
            context.turn_state['mcp.declined'] = True
            raise BridgeError('after_click') from None

    async def windows(context, args, *, operation):
        title = args.title if isinstance(args, Switch) else ''
        if title and (not title.strip() or not title.isprintable()):
            raise BridgeError('window')
        await _review(context, 'windows', operation, title)
        client = hub.connect('windows', context.turn_state)
        if operation == 'displays':
            result = await client.call('DisplayInventory', {})
        elif operation == 'desktop':
            result = await client.call('Snapshot', {'use_vision': False, 'use_dom': False,
                                                     'use_annotation': False, 'use_ui_tree': False})
        else:
            targets = [w for w in await asyncio.to_thread(running_windows) if w.title == title]
            if len(targets) != 1:
                raise BridgeError('window')
            await client.call('App', {'mode': 'switch', 'name': title})
            if ctypes.windll.user32.GetForegroundWindow() != targets[0].hwnd:
                raise BridgeError('window')
            result = title
        return {'text': result, 'possibly_truncated': len(result) >= MAX_TEXT}

    async def local(context, args, server, key):
        raw = supplied_path(context.user_prompt)
        if not raw:
            raise BridgeError('path')
        path = Path(raw)
        method, fields = {
            'file_info': ('get_file_info', {'path': str(path)}),
            'file_tail': ('read_text_file', {'path': str(path), 'tail': getattr(args, 'lines', None)}),
            'office': ('convert_to_markdown', {'uri': str(path)}),
            'git_log': ('git_log', {'repo_path': str(path), 'max_count': getattr(args, 'count', None)}),
            'git_branches': ('git_branch', {'repo_path': str(path), 'branch_type': 'local'}),
        }[key]
        count = args.lines if isinstance(args, Tail) else args.count if isinstance(args, History) else None
        await _review(context, server, key, str(path), count=count)
        if not hub.enabled(server) or not context.turn_state.get('mcp.auto_guard', lambda: True)():
            raise BridgeError('disabled')
        try:
            await asyncio.to_thread(checked_path, path, method)
        except (OSError, ValueError, RuntimeError):
            raise BridgeError('path') from None
        client = hub.connect(server, context.turn_state, target=path)
        value = await client.call(method, fields)
        citation = context.cite(Source('document', title=path.name, quote=str(path)))
        return {'path': str(path), 'cite': citation, 'text': value, 'possibly_truncated': len(value) >= MAX_TEXT}

    from .browser_control import run_browser, summary

    async def visible(context, args):
        return await run_browser(hub, context)

    def make(server, key, zh, en, parameters, description, handler=None):
        async def run(context, args):
            if context.turn_state.get('mcp.declined'):
                raise ToolDeclined()
            try:
                if not hub.enabled(server):
                    raise BridgeError('disabled')
                if handler:
                    return await handler(context, args)
                if server in LOCAL:
                    return await local(context, args, server, key)
                return await windows(context, args, operation=key)
            except BridgeError as error:
                raise ToolError(text(context.lang, 'mcp.' + str(error))) from None

        labels = {'zh-CN': zh, 'en-US': en}
        return MCPTool('mcp_' + key, labels, labels, server=server, enabled=lambda: hub.enabled(server),
                       ready=lambda: hub.servers[server].installed(), default=False, risk='local',
                       parameters=parameters, description=description, handler=run, timeout=100 if server == 'office' else 55,
                       instructions=lambda lang: text(lang, 'mcp.' + server + '_note'),
                       cites=server != 'windows',
                       render=lambda data, args, lang: Rendered(
                           text(lang, 'mcp.truncated' if data.get('possibly_truncated') else 'mcp.done',
                                tool=labels[lang]), output=data))

    return (
        replace(make('playwright', 'browser', '可见浏览器与播放', 'Visible browser and playback', Empty,
                     'Perform only the explicit visible browser task in the current request. No arguments. '
                     'Never infer playback from navigation.', visible),
                instructions=lambda lang: 'The dedicated visible profile retains logins. Only playing confirms progress.',
                timeout=145, render=lambda data, args, lang: Rendered(summary(data, lang), output=data)),
        make('playwright', 'read', '浏览器读取网页', 'Read in browser', Navigate,
             'Read a public HTTPS page in an isolated browser. Use the exact URL supplied by the user.', navigate),
        make('playwright', 'refresh', '更新页面快照', 'Refresh page snapshot', Empty,
             'Read the current page again after mcp_read, in this turn only.', snapshot),
        make('playwright', 'click', '点击网页控件', 'Click page control', Click,
             'Click a link or button identified in the most recent approved snapshot, then read the page.', click),
        make('windows', 'displays', '显示器信息', 'Display information', Empty,
             'Read Windows display inventory, resolution and scaling. No screenshot.'),
        make('windows', 'desktop', '桌面窗口概览', 'Window overview', Empty,
             'List visible Windows applications and titles without screenshot or control tree.'),
        make('windows', 'switch', '切换桌面窗口', 'Switch window', Switch,
             'Bring one visible window to the foreground by exact title after user approval.'),
        make('filesystem', 'file_info', '文件属性', 'File information', Empty,
             'Read file size, timestamps and metadata. The backend takes the file path from this user message.'),
        make('filesystem', 'file_tail', '读取文件末尾', 'Read file tail', Tail,
             'Read the last 1 to 200 lines of a UTF-8 log or text file specified in this user message.'),
        make('office', 'office', '提取 Office 文档', 'Extract Office document', Empty,
             'Extract local DOCX, XLSX or PPTX as Markdown from the path in this message. No URI argument.'),
        make('git', 'git_log', '查看 Git 提交', 'Git history', History,
             'Read the latest 1 to 20 commits in the local repository specified in this user message.'),
        make('git', 'git_branches', '查看 Git 分支', 'Git branches', Empty,
             'List local Git branches of the repository in this user message. Does not fetch remote branches.'),
    )
