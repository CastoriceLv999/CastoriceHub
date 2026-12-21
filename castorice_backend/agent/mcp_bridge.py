"""Local stdio MCP sessions. Only the bundled profiles and their reviewed operations are callable."""
from __future__ import annotations

import asyncio
import copy
import ipaddress
import json
import os
import re
import socket
import sys
import tempfile
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import httpx

from .public_web import _https_proxy
from .mcp_paths import LOCAL, checked_path, office_copy

PROFILES = {
    'playwright': ('browser_navigate', 'browser_snapshot', 'browser_click'),
    'windows': ('DisplayInventory', 'Snapshot', 'App'),
    'filesystem': ('get_file_info', 'read_text_file'),
    'office': ('convert_to_markdown',),
    'git': ('git_log', 'git_branch'),
}
TITLES = {'playwright': 'Playwright MCP', 'windows': 'Windows-MCP', 'filesystem': 'Filesystem MCP',
          'office': 'MarkItDown MCP', 'git': 'Git MCP'}
VERSIONS = {'playwright': '0.0.88', 'windows': '0.9.1', 'filesystem': '2.5.0',
            'office': '0.0.1a7', 'git': '2026.12.18'}
GUIDE = {
    'playwright': ('在临时浏览器中读取公开 HTTPS 页面，点击同站链接或按钮。不会使用个人登录状态。',
                   '/playwright 读取 https://www.python.org/ 的页面标题'),
    'windows': ('查询显示器、读取可见窗口概览、按完整标题切换窗口。不会截屏。', '/windows 查看显示器分辨率'),
    'filesystem': ('只读文件属性或 UTF-8 文件末尾，最多 200 行。请用引号标出完整路径。',
                   r'/filesystem 查看 "D:\项目\运行.log" 最后 20 行'),
    'office': ('从可信的 DOCX、XLSX、PPTX 临时副本提取 Markdown。原件上限 20 MiB，不修改原件。',
               r'/office 总结 "D:\项目\报告.pptx"'),
    'git': ('只读可信本地仓库的最近提交和本地分支。请提供仓库根目录，无需 GitHub 凭据。',
            r'/git 查看 "D:\项目\示例仓库" 最近 5 次提交'),
}
MODULES = {'windows': 'windows_mcp', 'office': 'markitdown_mcp', 'git': 'mcp_server_git',
           'time': 'mcp_server_time'}
# These additional packages use the explicit custom service selector and its schema checks.
ADDONS = {'time': {'title': 'Time MCP', 'version': '2026.12.18',
                   'methods': ('get_current_time', 'convert_time', 'get_time_ago'),
                   'description': '查询当前时间、换算时区和推算过去的时间。安装后选择要授权的工具。',
                   'example': '把上海时间 16:30 换算成伦敦时间'}}
VERSIONS.update({key: info['version'] for key, info in ADDONS.items()})
MAX_TEXT = 10000
_INPUTS = {'browser_navigate': {'url'}, 'browser_snapshot': set(), 'browser_click': {'target'},
           'App': {'mode', 'name'}, 'Snapshot': {'use_vision', 'use_dom', 'use_annotation', 'use_ui_tree'},
           'DisplayInventory': set(), 'get_file_info': {'path'}, 'read_text_file': {'path', 'tail'},
           'convert_to_markdown': {'uri'}, 'git_log': {'repo_path', 'max_count'}, 'git_branch': {'repo_path', 'branch_type'}}


class BridgeError(Exception):
    """Public error code, never raw stderr, exception text or server-supplied instructions."""


def validate_inventory(key, tools):
    schemas = {tool.name: tool.input_schema for tool in tools}
    if len(schemas) != len(tools):
        raise BridgeError('incompatible')
    for name in PROFILES[key]:
        schema = schemas.get(name) or {}
        fields = _INPUTS[name]
        if (schema.get('type') != 'object' or not fields.issubset(schema.get('properties', {}))
                or not set(schema.get('required', ())).issubset(fields)):
            raise BridgeError('incompatible')


def public_url(raw: str) -> httpx.URL:
    try:
        url = httpx.URL(raw)
    except httpx.InvalidURL:
        raise BridgeError('url') from None
    host = url.raw_host.decode('ascii').lower()
    if (url.scheme != 'https' or url.port is not None or url.userinfo or len(raw) > 1200
            or not re.fullmatch(r'(?:[a-z0-9-]{1,63}\.)+[a-z]{2,63}', host)
            or host.endswith(('.localhost', '.local', '.internal', '.home', '.lan', '.arpa', '.onion'))
            or '\\' in raw or any(c.isspace() or ord(c) < 32 for c in raw)):
        raise BridgeError('url')
    return url


async def browser_config(url: httpx.URL, executable: Path) -> dict:
    host = url.raw_host.decode('ascii')
    # Use IPv4 consistently for pinning and for the existing synthetic DNS proxy policy.
    addresses = await asyncio.get_running_loop().getaddrinfo(host, 443, family=socket.AF_INET, type=socket.SOCK_STREAM)
    ips = [ipaddress.ip_address(item[4][0]) for item in addresses]
    proxy = await asyncio.to_thread(_https_proxy, url, ips)
    launch = {'executablePath': str(executable), 'headless': True, 'chromiumSandbox': True,
              'args': ['--disable-background-networking', '--disable-sync', '--disable-extensions', '--disable-quic']}
    if proxy:
        launch['proxy'] = {'server': proxy}
    else:
        if not ips or any(not ip.is_global or ip.is_multicast or getattr(ip, 'ipv4_mapped', None) for ip in ips):
            raise BridgeError('url')
        address = str(ips[0])
        launch['args'].extend(['--no-proxy-server', f'--host-resolver-rules=MAP {host} {address}, MAP * ~NOTFOUND'])
    return {'browser': {'browserName': 'chromium', 'isolated': True, 'launchOptions': launch,
                        'contextOptions': {'acceptDownloads': False, 'serviceWorkers': 'block', 'permissions': []}},
            'network': {'allowedOrigins': ['https://' + host]}, 'timeouts': {'navigation': 18000, 'action': 5000}}


@dataclass(frozen=True)
class Server:
    key: str
    command: Path
    entry: Path
    browser: Path | None = None

    def installed(self) -> bool:
        if not all(p.is_absolute() and p.is_file() for p in (self.command, self.entry)):
            return False
        if self.key in ('playwright', 'filesystem'):
            try:
                folder = self.entry.parent
                if self.key == 'filesystem':
                    folder = folder.parent
                    name = '@modelcontextprotocol/server-filesystem'
                else:
                    if not self.browser or not self.browser.is_file():
                        return False
                    name = '@playwright/mcp'
                package = json.loads((folder / 'package.json').read_text(encoding='utf-8'))
                return package['name'] == name and package['version'] == VERSIONS[self.key]
            except (OSError, ValueError, KeyError, TypeError):
                return False
        if self.key in MODULES:
            if self.key == 'git' and not _executable('git.exe').is_absolute():
                return False
            return (self.entry.parents[1] / f'{MODULES[self.key]}-{VERSIONS[self.key]}.dist-info/METADATA').is_file()
        return False

    @asynccontextmanager
    async def connect(self, url: httpx.URL | None, *, target: Path | None = None, visible=None):
        from mcp.client.session import ClientSession
        from mcp.client.stdio import StdioServerParameters, stdio_client

        if not self.installed():
            raise BridgeError('missing')
        with tempfile.TemporaryDirectory(prefix='castorice-mcp-', ignore_cleanup_errors=True) as folder:
            if self.key == 'playwright' and visible:
                profile, proxy = visible
                config = Path(folder) / 'visible.json'
                config.write_text(json.dumps({
                    'browser': {'browserName': 'chromium', 'isolated': False, 'userDataDir': str(profile),
                        'launchOptions': {'executablePath': str(self.browser), 'headless': False,
                            'chromiumSandbox': True, 'proxy': {'server': proxy, 'bypass': '<-loopback>'},
                            'args': ['--disable-background-networking', '--disable-sync', '--disable-extensions',
                                     '--disable-quic', '--disable-notifications', '--disable-features=msEdgeFirstRunExperience',
                                     '--force-webrtc-ip-handling-policy=disable_non_proxied_udp']},
                        'contextOptions': {'acceptDownloads': False, 'permissions': [], 'serviceWorkers': 'block'}},
                    'timeouts': {'navigation': 22000, 'action': 6000}}), encoding='utf-8')
                args = [str(self.entry), '--config', str(config), '--output-dir', folder]
            elif self.key == 'playwright':
                args = [str(self.entry), '--isolated', '--headless', '--output-dir', folder]
                if url:
                    config = Path(folder) / 'browser.json'
                    config.write_text(json.dumps(await browser_config(url, self.browser)), encoding='utf-8')
                    args.extend(['--config', str(config)])
            elif self.key == 'windows':
                args = ['-I', '-m', 'windows_mcp', 'serve', '--tools', ','.join(PROFILES[self.key])]
            elif self.key == 'filesystem':
                args = [str(self.entry), '--read-only', '--confine-roots', str(target.parent) if target else folder]
            elif self.key in ('office', 'git') or self.key in ADDONS:
                args = ['-I', '-m', MODULES[self.key]]
                if self.key == 'git' and target:
                    args.extend(['--repository', str(target)])
            else:
                raise BridgeError('missing')
            # The SDK inherits only a small set of platform variables. No parent secrets or shell.
            params = StdioServerParameters(command=str(self.command), args=args, cwd=folder, env={
                'ANONYMIZED_TELEMETRY': 'false', 'DO_NOT_TRACK': '1', 'FASTMCP_SHOW_SERVER_BANNER': 'false',
                'MARKITDOWN_ENABLE_PLUGINS': 'false', 'GIT_TERMINAL_PROMPT': '0', 'GIT_OPTIONAL_LOCKS': '0',
                'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_NO_LAZY_FETCH': '1',
                'GIT_ALLOW_PROTOCOL': '', 'PYTHONUTF8': '1', 'TEMP': folder, 'TMP': folder})
            with open(os.devnull, 'w') as log:
                async with stdio_client(params, errlog=log) as pair, ClientSession(*pair) as session:
                    await session.initialize()
                    tools = (await session.list_tools()).tools
                    if self.key in ADDONS:
                        if not set(ADDONS[self.key]['methods']) <= {tool.name for tool in tools}:
                            raise BridgeError('incompatible')
                    else:
                        validate_inventory(self.key, tools)
                    yield session


def _executable(name: str) -> Path:
    # Resolve only fixed executable names using absolute PATH entries.
    paths = (Path(item.strip('"')) for item in os.get_exec_path())
    return next((p / name for p in paths if p.is_absolute() and len(p.drive) == 2 and (p / name).is_file()), Path())


def server_at(key: str, folder: Path) -> Server:
    if key in MODULES:
        return Server(key, folder / 'Scripts/python.exe', folder / 'Lib/site-packages' / MODULES[key] / '__main__.py')
    node = _executable('node.exe')
    if key == 'filesystem':
        return Server(key, node, folder / 'node_modules/@modelcontextprotocol/server-filesystem/dist/index.js')
    browsers = [Path(os.environ.get(key, '')) / path for key in ('ProgramFiles(x86)', 'ProgramFiles', 'LOCALAPPDATA')
                for path in ('Microsoft/Edge/Application/msedge.exe', 'Google/Chrome/Application/chrome.exe')]
    browser = next((p for p in browsers if p.is_absolute() and p.is_file()), None)
    return Server('playwright', node, folder / 'node_modules/@playwright/mcp/cli.js', browser)


def servers(root: Path) -> dict[str, Server]:
    return {key: server_at(key, root / key) for key in PROFILES}


def _reason(error: BaseException) -> str:
    if isinstance(error, BridgeError):
        return str(error)
    if isinstance(error, BaseExceptionGroup):
        return _reason(error.exceptions[0])
    if isinstance(error, TimeoutError):
        return 'timeout'
    return 'failed'


class Connection:
    """The same task enters and leaves the SDK's AnyIO scopes, even across model steps."""
    def __init__(self, server: Server, url: httpx.URL | None, allowed: Callable[[], bool], target: Path | None = None):
        self.server = server
        self.target = target
        self.origin = url.host if url else None
        self.allowed = allowed
        self.queue = asyncio.Queue(maxsize=1)
        self.task = asyncio.create_task(self._serve(url))
        self.refs: dict[str, str] = {}
        self.page = ''

    async def _serve(self, url):
        try:
            options = {'target': self.target} if self.target else {}
            async with self.server.connect(url, **options) as session:
                while True:
                    job = await asyncio.wait_for(self.queue.get(), 120)
                    if job is None:
                        break
                    method, args, future = job
                    if future.cancelled() or not self.allowed():
                        raise BridgeError('disabled')
                    if (method not in PROFILES[self.server.key] or set(args) != _INPUTS[method]
                            or (method == 'App' and args['mode'] != 'switch')
                            or (method == 'Snapshot' and any(value is not False for value in args.values()))):
                        raise BridgeError('incompatible')
                    if self.target:
                        result = await self._read_local(session, method, args)
                    else:
                        result = await session.call_tool(method, args)
                    if getattr(result, 'is_error', True):
                        raise BridgeError('operation')
                    value = '\n'.join(item.text for item in result.content if item.type == 'text')
                    if not value.strip():
                        raise BridgeError('operation')
                    if not future.done():
                        future.set_result(value[:MAX_TEXT])
        except Exception as exc:
            return _reason(exc)

    async def _read_local(self, session, method, args):
        # The model controls only the bounded count. Never forward a URI, path, or arbitrary Git option.
        if ((method == 'read_text_file' and (type(args['tail']) is not int or not 1 <= args['tail'] <= 200))
                or (method == 'git_log' and (type(args['max_count']) is not int or not 1 <= args['max_count'] <= 20))
                or (method == 'git_branch' and args['branch_type'] != 'local')):
            raise BridgeError('incompatible')
        key = {'filesystem': 'path', 'git': 'repo_path', 'office': 'uri'}[self.server.key]
        if args[key] != str(self.target):
            raise BridgeError('path')
        with tempfile.TemporaryDirectory(prefix='castorice-read-', ignore_cleanup_errors=True) as folder:
            try:
                path = await asyncio.to_thread(checked_path, self.target, method)
                if self.server.key == 'office':
                    copy = await asyncio.to_thread(office_copy, path, Path(folder))
                    args = {'uri': copy.as_uri()}
            except Exception:
                raise BridgeError('path') from None
            if not self.allowed():
                raise BridgeError('disabled')
            return await session.call_tool(method, args)

    async def call(self, method: str, args: dict) -> str:
        if not self.allowed():
            raise BridgeError('disabled')
        if self.task.done():
            raise BridgeError('disabled' if self.task.cancelled() else self.task.result() or 'failed')
        reply = asyncio.get_running_loop().create_future()
        try:
            self.queue.put_nowait((method, args, reply))
            await asyncio.wait([self.task, reply], return_when=asyncio.FIRST_COMPLETED)
            if self.task.done():
                raise BridgeError('disabled' if self.task.cancelled() else self.task.result() or 'failed')
            if not self.allowed():
                raise BridgeError('disabled')
            return reply.result()
        except asyncio.QueueFull:
            raise BridgeError('busy') from None
        except asyncio.CancelledError:
            reply.cancel()
            self.task.cancel()
            raise

    async def close(self):
        if not self.task.done():
            if self.queue.empty():
                self.queue.put_nowait(None)
            else:
                self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)


class MCPHub:
    def __init__(self, data_dir: Path, enabled: Callable[[str], bool]):
        root = data_dir / '.mcp' if getattr(sys, 'frozen', False) else Path(__file__).resolve().parents[2] / '.mcp'
        from .browser_session import VisibleSession
        self.visible = VisibleSession(data_dir)
        self.root = root
        self.servers = servers(root)
        self.enabled = enabled
        self.active: set[Connection] = set()
        self.checking: dict[str, asyncio.Task] = {}
        self.installing = ''

    def for_turn(self, key, current):
        """Restrict a one-turn activation to a single approved profile, sharing the live session pool."""
        scoped = copy.copy(self)
        scoped.enabled = lambda name: name == key and self.installing != key and current()
        scoped.installing = ''
        return scoped

    def inventory(self) -> list[dict]:
        rows = [dict(id=key, title=TITLES[key], version=VERSIONS[key], installed=server.installed(),
                     enabled=self.enabled(key), methods=list(PROFILES[key]), description=GUIDE[key][0], example=GUIDE[key][1])
                for key, server in self.servers.items()]

        for row in rows:
            if row['id'] == 'playwright':
                row.update(browser=self.visible.inventory(),
                           description='公开网页可隔离读取。搜索、点击和播放使用独立可见窗口，保留专用登录状态。',
                           example='/playwright 帮我搜索并播放大侦探11季第六案')
        return rows

    def revoke(self):
        if not self.enabled('playwright'):
            self.visible.invalidate()
        for key, task in list(self.checking.items()):
            if not self.enabled(key):
                task.cancel()
        for connection in list(self.active):
            if not connection.allowed():
                connection.task.cancel()

    async def probe(self, key: str) -> dict:
        if key not in self.servers or not self.enabled(key):
            raise BridgeError('disabled')
        if key in self.checking or key == self.installing:
            raise BridgeError('busy')
        async def check():
            async with asyncio.timeout(75 if key == 'office' else 35):
                async with self.servers[key].connect(None):
                    if not self.enabled(key):
                        raise BridgeError('disabled')
                    return {'id': key, 'methods': list(PROFILES[key])}
        self.checking[key] = asyncio.create_task(check())
        try:
            return await self.checking[key]
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
            raise BridgeError('disabled') from None
        except Exception as exc:
            raise BridgeError(_reason(exc)) from None
        finally:
            self.checking.pop(key, None)

    def connect(self, key: str, state: dict, url: httpx.URL | None = None, *, target: Path | None = None) -> Connection:
        if key == self.installing:
            raise BridgeError('busy')
        guard = state.get('mcp.auto_guard')
        def allowed():
            return self.enabled(key) and (guard is None or guard())
        if not allowed():
            raise BridgeError('disabled')
        if (key in LOCAL) != (target is not None):
            raise BridgeError('path')
        sessions = state.setdefault('mcp.clients', {})
        if key in sessions:
            connection = sessions[key]
            if target != connection.target:
                raise BridgeError('path')
            if url and connection.origin != url.host:
                raise BridgeError('origin')
            return connection
        if key == 'playwright' and url is None:
            raise BridgeError('navigate')
        if len(self.active) >= 4:
            raise BridgeError('busy')
        connection = Connection(self.servers[key], url, allowed, target)
        sessions[key] = connection
        self.active.add(connection)
        connection.task.add_done_callback(lambda _: self.active.discard(connection))
        return connection


async def close_sessions(state: dict):
    clients = state.pop('mcp.clients', {})
    if clients:
        await asyncio.gather(*(client.close() for client in clients.values()), return_exceptions=True)
