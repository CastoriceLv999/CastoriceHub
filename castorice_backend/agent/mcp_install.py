"""Install only shipped, pinned MCP profiles. No request supplies a command, package or destination."""
from __future__ import annotations

import asyncio
import os
import re
import shutil
import sys
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from .code_process import Command, execute
from .mcp_bridge import ADDONS, MODULES, PROFILES, BridgeError, MCPHub, _executable, server_at

LOCKS = (Path(sys._MEIPASS) / 'mcp-locks' if getattr(sys, 'frozen', False)
         else Path(__file__).resolve().parents[2] / 'scripts/mcp')
CATALOG = (*PROFILES, *ADDONS)


def _npm(node):
    return node.parent / 'node_modules/npm/bin/npm-cli.js'


def prerequisite(key):
    if os.name != 'nt':
        return '一键安装仅支持 Windows。'
    if key in MODULES:
        if not _executable('uv.exe').is_absolute():
            return '请先安装 uv 并加入 PATH，然后重启 Agent。'
        if key == 'git' and not _executable('git.exe').is_absolute():
            return '请先安装 Git for Windows 并重启 Agent。'
        if not (LOCKS / f'{key}-lock.txt').is_file():
            return '缺少安装清单，请检查应用版本。'
    else:
        node = _executable('node.exe')
        if not node.is_absolute() or not _npm(node).is_file():
            return '请先安装 Node.js 20 及以上版本和 npm，然后重启 Agent。'
        if key == 'playwright' and not server_at(key, Path()).browser:
            return '请先安装 Microsoft Edge 或 Google Chrome。'
    return ''


def _environment():
    keep = {'SYSTEMROOT', 'WINDIR', 'PROGRAMFILES', 'PROGRAMFILES(X86)', 'COMMONPROGRAMFILES', 'PATH',
            'USERPROFILE', 'LOCALAPPDATA', 'APPDATA', 'TEMP', 'TMP', 'SYSTEMDRIVE', 'PATHEXT', 'COMSPEC'}
    env = {k: v for k, v in os.environ.items() if k.upper() in keep}
    return {**env, 'PYTHONUTF8': '1', 'NPM_CONFIG_USERCONFIG': os.devnull, 'UV_NO_PROGRESS': '1',
            'UV_NO_CACHE': '1', 'UV_LINK_MODE': 'copy', 'CI': '1', 'DO_NOT_TRACK': '1'}


def _plain_directory(path: Path):
    if path.is_symlink() or path.is_junction() or not path.is_dir():
        raise ValueError('invalid directory')


def _discard(root: Path, key: str, token: str, *, retired=False):
    """Remove only an installer-created generation under the fixed store. Never touch script installs."""
    if key not in CATALOG or not re.fullmatch('[a-f0-9]{32}', token):
        return False
    try:
        store = root / 'managed'
        path = store / (key + '-' + token)
        for item in (root, store, path):
            _plain_directory(item)
        if path.resolve(strict=True).parent != store.resolve(strict=True):
            return False
        marker = store / (key + '.current')
        if marker.exists() and marker.read_text(encoding='ascii') == token:
            return False
        if retired:
            # Never retire directories from an older installer lacking the ownership record.
            if (path / '.castorice-install').read_text(encoding='ascii') != token:
                return False
        shutil.rmtree(path)
        return True
    except (OSError, ValueError):
        return False


class Installer:
    def __init__(self, hub: MCPHub, online):
        self.hub = hub
        self.online = online
        self.store = hub.root / 'managed'
        self.task = None
        self.jobs = {}
        self.sessions = {}
        self.generations = {}
        self.addons = {key: server_at(key, hub.root / key) for key in ADDONS}
        self.closed = False
        for key in CATALOG:
            try:
                _plain_directory(hub.root)
                _plain_directory(self.store)
                token = self._marker(key).read_text(encoding='ascii')
                if re.fullmatch('[a-f0-9]{32}', token):
                    folder = self.store / (key + '-' + token)
                    _plain_directory(folder)
                    self._publish(key, server_at(key, folder))
                    self.generations[key] = token
            except (OSError, ValueError):
                continue

    def _marker(self, key):
        return self.store / (key + '.current')

    def _publish(self, key, server):
        (self.addons if key in ADDONS else self.hub.servers)[key] = server

    def active(self, key):
        return (int(key == 'playwright' and (self.hub.visible.active or self.hub.visible.lock.locked()))
                + int(key in self.hub.checking) + sum(c.server.key == key for c in self.hub.active)
                + sum(k == key for k in self.sessions.values()))

    def inventory(self):
        rows = self.hub.inventory()
        addons = [dict(meta, id=key, installed=self.addons[key].installed()) for key, meta in ADDONS.items()]
        for item in rows + addons:
            key = item['id']
            item.update(active=self.active(key), job=self.jobs.get(key), prerequisite=prerequisite(key),
                        package_source='PyPI · uv' if key in MODULES else 'npm')
        return {'servers': rows, 'addons': addons, 'installing': self.hub.installing, 'online': self.online()}

    @asynccontextmanager
    async def connect(self, key):
        if (self.closed or not self.online() or self.hub.installing == key or key not in self.addons
                or not self.addons[key].installed()):
            raise BridgeError('disabled')
        task = asyncio.current_task()
        self.sessions[task] = key
        try:
            async with self.addons[key].connect(None) as session:
                yield session
        finally:
            self.sessions.pop(task, None)

    def start(self, key):
        if self.closed or key not in CATALOG or not self.online():
            raise BridgeError('disabled')
        if self.hub.installing or self.active(key):
            raise BridgeError('busy')
        if prerequisite(key):
            raise BridgeError('missing')
        job = self.jobs[key] = dict(token=uuid.uuid4().hex, state='running', detail='正在准备独立安装目录')
        self.hub.installing = key
        self.task = asyncio.create_task(self._run(key, job))
        self.task.add_done_callback(lambda task: self._finished(key, task))
        return job

    def _finished(self, key, task):
        if self.task is task:
            if task.cancelled():
                self.jobs[key].update(state='cancelled', detail='已取消，原版本保持不变')
            self.task = None
            self.hub.installing = ''

    def cancel(self, key, token):
        if (not self.task or self.task.done() or self.hub.installing != key
                or self.jobs[key]['token'] != token or self.jobs[key]['state'] != 'running'):
            raise BridgeError('busy')
        self.jobs[key].update(state='cancelling', detail='正在取消并清理临时文件')
        self.task.cancel()

    def revoke(self):
        if not self.online() and self.task and not self.task.done() and not self.task.cancelling():
            self.task.cancel()

    async def close(self):
        self.closed = True
        tasks = [*self.sessions, *self.hub.checking.values(), *(c.task for c in self.hub.active)]
        if self.task:
            tasks.append(self.task)
        for task in tasks:
            if not task.done() and not task.cancelling():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _run(self, key, job):
        token = job['token']
        path = self.store / (key + '-' + token)
        temporary = self.store / (token + '.tmp')
        owned = False
        try:
            self.hub.root.mkdir(exist_ok=True)
            _plain_directory(self.hub.root)
            self.store.mkdir(exist_ok=True)
            _plain_directory(self.store)
            path.mkdir()
            owned = True
            await self._install(key, path, job)
            if not self.online() or self.closed:
                raise asyncio.CancelledError
            job['detail'] = '正在验证版本、握手与工具清单'
            candidate = server_at(key, path)
            if not candidate.installed():
                raise ValueError('version')
            async with asyncio.timeout(90):
                async with candidate.connect(None) as session:
                    if key in ADDONS:
                        from .custom_mcp import inventory
                        methods = await inventory(session)
                        if not all(methods[name]['schema'] for name in ADDONS[key]['methods']):
                            raise ValueError('schema')
            if not self.online() or self.closed or asyncio.current_task().cancelling():
                raise asyncio.CancelledError
            # Python environments keep absolute paths. Publish a pointer instead of moving the venv.
            job['detail'] = '正在保存安装结果'
            previous = self.generations.get(key)
            with (path / '.castorice-install').open('x', encoding='ascii') as stream:
                stream.write(token)
            with temporary.open('x', encoding='ascii') as stream:
                stream.write(token)
            temporary.replace(self._marker(key))
            owned = False
            self._publish(key, candidate)
            self.generations[key] = token
            job.update(state='completed', detail='安装和连接验证成功，已生效')
            if previous and not await asyncio.to_thread(_discard, self.hub.root, key, previous, retired=True):
                job['detail'] += '。旧副本仍保留在安装目录。'
        except asyncio.CancelledError:
            if owned or job['state'] != 'completed':
                job.update(state='cancelled', detail='已取消，原版本保持不变')
        except Exception:
            job.update(state='failed', detail=job['detail'] + '时失败。请检查运行环境、网络和磁盘空间，原版本保持不变。')
        finally:
            if owned:
                if not await asyncio.to_thread(_discard, self.hub.root, key, token):
                    job['detail'] += '。临时文件未完全清理。'
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass

    async def _install(self, key, path, job):
        env = _environment()

        async def run(detail, *args):
            if not self.online() or self.closed:
                raise asyncio.CancelledError
            job['detail'] = detail
            result = await execute(Command(tuple(map(str, args)), path, env, 600, supervise_tree=True))
            if result['status'] != 'ok':
                raise ValueError('installer')

        if key not in MODULES:
            node = _executable('node.exe')
            await run('正在检查 Node.js 20+', node, '-e', 'process.exit(parseInt(process.versions.node)<20?1:0)')
            manifest = LOCKS / 'filesystem' if key == 'filesystem' else LOCKS
            for file in ('package.json', 'package-lock.json'):
                shutil.copyfile(manifest / file, path / file)
            await run('正在安装 npm 锁定依赖', node, _npm(node), 'ci', '--ignore-scripts', '--no-audit',
                      '--no-fund', '--loglevel=error', '--registry=https://registry.npmjs.org/')
            return
        uv = _executable('uv.exe')
        lock = LOCKS / (key + '-lock.txt')
        for line in lock.read_text(encoding='utf-8').splitlines():
            requirement = line.partition('#')[0].strip()
            if requirement and not re.fullmatch(r'[A-Za-z0-9_.-]+==[A-Za-z0-9_.+-]+', requirement):
                raise ValueError('manifest')
        runtime = '3.14.5' if key == 'windows' else '3.13'
        env['UV_PYTHON_INSTALL_DIR'] = str(self.hub.root / 'py')
        if key != 'windows' and not getattr(sys, 'frozen', False) and sys.version_info[:2] == (3, 13):
            runtime = sys.executable
        await run('正在准备独立 Python 环境', uv, '--no-config', '--quiet', 'venv', '--python', runtime, path)
        python = path / 'Scripts/python.exe'
        await run('正在安装 PyPI 锁定依赖', uv, '--no-config', '--quiet', 'pip', 'install', '--python', python,
                  '--only-binary', ':all:', '--no-deps', '--default-index', 'https://pypi.org/simple', '-r', lock)
        await run('正在检查 Python 依赖', uv, '--no-config', '--quiet', 'pip', 'check', '--python', python)
