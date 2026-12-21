"""Offline tests of managed installs, automatic stdio sessions and revocation."""
import asyncio
import os
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

import isolated_data  # noqa: F401
from agent.custom_mcp import CustomServices, endpoint
from agent.mcp_bridge import ADDONS, VERSIONS, BridgeError, MCPHub, servers
from agent.mcp_install import CATALOG, Installer, _discard, _environment
from agent.mcp_tools import mcp_tools
from configuration import Configuration
from settings_api import settings_router


class Fixture:
    def __init__(self):
        self.opened = self.closed = 0
        self.calls = []
        self.wait = None

    def installed(self):
        return True

    @asynccontextmanager
    async def connect(self, url):
        self.opened += 1
        try:
            if self.wait:
                await self.wait.wait()
            yield self
        finally:
            self.closed += 1

    async def list_tools(self, params=None):
        names = [*ADDONS['time']['methods'], 'not_authorized']
        return SimpleNamespace(tools=[SimpleNamespace(name=n, description='', input_schema={'type': 'object'})
                                      for n in names], next_cursor=None)

    async def call_tool(self, name, args):
        self.calls.append((name, args))
        return SimpleNamespace(is_error=False, content=[SimpleNamespace(type='text', text='ok')])


def isolated_hub(root):
    hub = MCPHub(root, lambda key: True)
    hub.root = root / '.mcp'
    hub.servers = servers(hub.root)
    return hub


class InstallTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.hub = isolated_hub(self.root)
        self.online = True
        self.manager = Installer(self.hub, lambda: self.online)
        self.addAsyncCleanup(self.manager.close)
        self.enterContext(patch('agent.mcp_install.prerequisite', return_value=''))

    async def finish(self):
        task = self.manager.task
        if task:
            await asyncio.gather(task, return_exceptions=True)
        await asyncio.sleep(0)
        self.assertFalse(self.hub.installing)

    async def test_publish_only_after_probe_and_reload_without_restart(self):
        fake = Fixture()
        old = self.hub.servers['filesystem']
        spec = next(t for t in mcp_tools(self.hub) if t.server == 'filesystem')
        self.assertFalse(spec.ready())
        with patch.object(self.manager, '_install', new=AsyncMock()), patch('agent.mcp_install.server_at', return_value=fake):
            job = self.manager.start('filesystem')
            self.assertIs(self.hub.servers['filesystem'], old)
            await self.finish()
            self.assertEqual(job['state'], 'completed')
            self.assertTrue(spec.ready())
            self.assertEqual((fake.opened, fake.closed), (1, 1))
            restored = isolated_hub(self.root)
            Installer(restored, lambda: True)
            self.assertIs(restored.servers['filesystem'], fake)
            marker = self.manager.store / 'filesystem.current'
            self.assertEqual(marker.read_text(), job['token'])
            with patch.object(fake, 'installed', return_value=False):
                failure = self.manager.start('filesystem')
                await self.finish()
                self.assertEqual(failure['state'], 'failed')
                self.assertEqual(marker.read_text(), job['token'])
                self.assertFalse((self.manager.store / ('filesystem-' + failure['token'])).exists())
            self.assertFalse(_discard(self.hub.root, 'filesystem', job['token'], retired=True))
            repaired = self.manager.start('filesystem')
            await self.finish()
            self.assertEqual(repaired['state'], 'completed')
            self.assertFalse((self.manager.store / ('filesystem-' + job['token'])).exists())
            self.assertTrue((self.manager.store / ('filesystem-' + repaired['token'])).exists())

    async def test_cancel_stale_requests_busy_and_offline(self):
        async def wait(*args):
            await asyncio.Event().wait()
        with patch.object(self.manager, '_install', wait):
            for action in ('cancel', 'offline', 'close'):
                job = self.manager.start('office')
                await asyncio.sleep(0)
                with self.assertRaises(BridgeError):
                    self.manager.start('git')
                with self.assertRaises(BridgeError):
                    self.manager.cancel('office', 'old-token')
                with self.assertRaises(BridgeError):
                    await self.hub.probe('office')
                with self.assertRaises(BridgeError):
                    self.hub.connect('office', {}, target=self.root)
                if action == 'cancel':
                    self.manager.cancel('office', job['token'])
                elif action == 'offline':
                    self.online = False
                    self.manager.revoke()
                else:
                    await self.manager.close()
                await self.finish()
                self.assertEqual(job['state'], 'cancelled')
                self.assertFalse(list(self.manager.store.iterdir()))
                self.online = True

    async def test_no_launch_on_inventory_and_automatic_shutdown(self):
        fake = self.manager.addons['time'] = Fixture()
        config = Configuration(self.root)
        services = CustomServices(config, installer=self.manager)
        self.assertEqual(self.manager.inventory()['addons'][0]['id'], 'time')
        self.assertFalse(fake.opened)
        with self.assertRaises(ValueError):
            endpoint('managed:unknown')
        rows = await services.discover('managed:time')
        self.assertEqual([r['name'] for r in rows], list(ADDONS['time']['methods']))
        self.assertFalse(fake.calls)
        method = dict(rows[0], hint='')
        method.pop('description')
        profile = dict(id='clock', url='managed:time', enabled=True, tools=[method])
        config.save(dict(config.public(), mcp_custom=[profile]))
        tool, = services.tools()
        ctx = SimpleNamespace(lang='en-US', turn_state={}, approve=AsyncMock(return_value='once'))
        result = await tool.handler(ctx, tool.parameters())
        self.assertEqual(result['text'], 'ok')
        self.assertEqual(fake.calls, [(rows[0]['name'], {})])
        self.assertEqual((fake.opened, fake.closed), (2, 2))
        self.assertEqual(self.manager.active('time'), 0)
        async with self.manager.connect('time'):
            with self.assertRaises(BridgeError):
                self.manager.start('time')

    async def test_shutdown_drains_connections_and_probes(self):
        fake = self.hub.servers['windows'] = Fixture()
        fake.wait = asyncio.Event()
        probe = asyncio.create_task(self.hub.probe('windows'))
        self.hub.connect('windows', {})
        async with asyncio.timeout(2):
            while fake.opened < 2:
                await asyncio.sleep(.01)
            await self.manager.close()
            with self.assertRaises(BridgeError):
                await probe
        self.assertEqual(fake.closed, 2)
        self.assertFalse(self.hub.active)
        self.assertFalse(self.hub.checking)

    async def test_fixed_commands_do_not_inherit_tokens_or_shell_options(self):
        with patch.dict(os.environ, {'NODE_OPTIONS': 'test', 'DASHSCOPE_API_KEY': 'test', 'UV_INDEX': 'test'}):
            self.assertTrue({'NODE_OPTIONS', 'DASHSCOPE_API_KEY', 'UV_INDEX'}.isdisjoint(_environment()))
        async def success(cmd):
            self.assertTrue(cmd.supervise_tree)
            self.assertIsNone(cmd.source)
            self.assertEqual(cmd.cwd.parent, self.root)
            if 'ci' in cmd.argv:
                self.assertIn('--ignore-scripts', cmd.argv)
            if 'install' in cmd.argv:
                self.assertIn('--no-deps', cmd.argv)
                self.assertIn('--only-binary', cmd.argv)
            return {'status': 'ok'}
        with patch('agent.mcp_install.execute', side_effect=success):
            for key in CATALOG:
                folder = self.root / key
                folder.mkdir()
                await self.manager._install(key, folder, {})

    async def test_unknown_selector_and_invalid_marker(self):
        with self.assertRaises(BridgeError):
            self.manager.start('../outside')
        self.manager.store.mkdir(parents=True)
        (self.manager.store / 'git.current').write_text('../outside', encoding='ascii')
        previous = self.hub.servers['git']
        Installer(self.hub, lambda: True)
        self.assertIs(self.hub.servers['git'], previous)
        self.assertFalse(_discard(self.hub.root, '../outside', 'b' * 32))
        directory = self.manager.store / ('git-' + 'b' * 32)
        directory.mkdir()
        self.assertFalse(_discard(self.hub.root, 'git', 'b' * 32, retired=True))
        self.assertTrue(directory.exists())


class SettingsApi(unittest.TestCase):
    def test_install_requires_local_settings_version_and_fixed_profile(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = Configuration(root)
            hub = isolated_hub(root)
            manager = Installer(hub, lambda: not cfg.value['coordination']['offline'])
            app = FastAPI()
            app.include_router(settings_router(cfg, root, lambda: None, hub, installer=manager))
            path = '/api/settings/mcp/git/install'
            headers = {'X-Castorice-Settings': '1'}
            data = dict(version=VERSIONS['git'])
            with TestClient(app) as client, patch.object(manager, 'start', return_value={'state': 'running'}) as start:
                self.assertEqual(client.post(path, json=data).status_code, 403)
                self.assertEqual(client.post(path, headers=dict(headers, Origin='https://example.org'), json=data).status_code, 403)
                self.assertEqual(client.post(path.replace('git', 'arbitrary'), headers=headers, json=data).status_code, 404)
                for payload in [dict(data, command='run'), dict(data, destination='elsewhere'), {'version': 'old'}]:
                    self.assertEqual(client.post(path, headers=headers, json=payload).status_code, 400)
                start.assert_not_called()
                self.assertEqual(client.post(path, headers=headers, json=data).status_code, 202)
                start.assert_called_once_with('git')
            self.assertTrue(manager.closed)
