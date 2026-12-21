"""No real browsers, windows, cloud models, personal files or servers are used."""
import asyncio
import tempfile
import unittest
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError

import isolated_data  # noqa: F401
from agent.api import _select_tools
from agent.capabilities import CapabilityRegistry
from agent.engine import Turn
from agent.mcp_bridge import (BridgeError, MCPHub, PROFILES, browser_config, close_sessions,
                              public_url, validate_inventory)
from agent.mcp_tools import Click, Empty, History, Navigate, Switch, Tail, mcp_tools
from agent.mcp_paths import checked_path, supplied_path
from agent.tools import ToolDeclined, ToolError, ToolRegistry, default_registry
from configuration import Configuration
from settings_api import settings_router
from test_agent_engine import answer, call, collect, of
from test_coordination import LOCAL
from test_dashscope_responses import FakeDashScope


URL = 'https://example.org/'
SNAP = '### Page\n- Page URL: ' + URL + '\n### Snapshot r1\n- link "More" [ref=e3]'


class FakeServer:
    def __init__(self, name):
        self.key = name
        self.calls = []
        self.opened = self.closed = 0
        self.output = SNAP
        self.wait = None

    def installed(self):
        return True

    @asynccontextmanager
    async def connect(self, url, *, target=None):
        self.opened += 1
        try:
            yield self
        finally:
            self.closed += 1

    async def call_tool(self, method, args):
        self.calls.append((method, args))
        if self.wait:
            await self.wait.wait()
        return SimpleNamespace(is_error=False, content=[SimpleNamespace(type='text', text=self.output)])


class McpTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enabled = dict.fromkeys(PROFILES, True)
        self.hub = MCPHub(Path.cwd(), self.enabled.get)
        self.hub.servers = {name: FakeServer(name) for name in PROFILES}
        self.tools = ToolRegistry(mcp_tools(self.hub))
        self.web = self.hub.servers['playwright']
        self.windows = self.hub.servers['windows']
        self.ctx = SimpleNamespace(user_prompt='Read ' + URL, lang='zh-CN', turn_state={},
                                   approve=AsyncMock(return_value='once'), cite=Mock(return_value='c1'))
        self.addAsyncCleanup(close_sessions, self.ctx.turn_state)

    def test_native_explicit_only_and_offline_block(self):
        registry = CapabilityRegistry(self.tools, self.tools)
        snap = registry.resolve(LOCAL)
        self.assertEqual(len(snap.available), 12)
        self.assertIn('mcp_browser', snap.available)
        self.assertTrue(all(row['confirmation'] == 'each' and not row['default'] for row in snap.public('zh-CN')))
        self.assertFalse(_select_tools(snap.registry, None, [], prompt='read a page'))
        for audience in ('md', 'compat', 'team'):
            self.assertFalse(registry.resolve(LOCAL, audience, grants=set(snap.available)).entries)
        self.assertFalse(registry.resolve(dict(LOCAL, offline=True)).available)
        self.assertFalse(registry.resolve(dict(LOCAL, base_url='https://example.org')).available)
        self.enabled['windows'] = False
        self.assertEqual(registry.resolve(LOCAL).entries['mcp_switch'].reason, 'disabled')
        with self.assertRaises(HTTPException):
            _select_tools(self.tools, ['mcp_switch', 'mcp_read'], [])
        with self.assertRaises(HTTPException):
            _select_tools(self.tools, ['mcp_switch'], [], native_host=False)
        combined = ToolRegistry([*self.tools, *default_registry()])
        with self.assertRaises(HTTPException):
            _select_tools(combined, ['mcp_read', 'run_code'], [])

    def test_arguments_reject_unsafe_inputs(self):
        for url in ('file:///C:/x', 'http://example.org/', 'https://127.0.0.1/', 'https://[::1]/',
                    'https://localhost/', 'https://u:p@example.org/', 'https://x.lan/', 'https://example.org:8080/'):
            with self.subTest(url=url), self.assertRaises(ValidationError):
                Navigate(url=url)
        for cls, args in ((Click, {'target': 'css=button'}), (Empty, {'use_vision': True}),
                          (Switch, {'title': 'Test', 'mode': 'launch_executable'}),
                          (Navigate, {'url': URL, 'filename': 'file.txt'})):
            with self.assertRaises(ValidationError):
                cls(**args)

    def test_local_target_never_comes_from_model_or_an_ambiguous_path(self):
        self.assertEqual(supplied_path(r'总结 “D:\Projects Lab\中文.pptx”'), r'D:\Projects Lab\中文.pptx')
        self.assertEqual(supplied_path(r'读取D:\任务\readme.log 最后五行'), r'D:\任务\readme.log')
        for prompt in ('D:/', r'D:\a D:\b', r'\\server\share', 'https://example.org/', 'file:///D:/lab/t',
                       r'D:\x\.git\config', r'D:\x\settings.json', r'D:\x\..\test', r'D:\x\.env',
                       r'D:\x\file:stream', r'D:\x\id_rsa', r'\\?\D:\x', 'C:/AppData/test', r'"D:\abc'):
            with self.subTest(prompt=prompt):
                self.assertIsNone(supplied_path(prompt))
        for cls, args in ((Empty, {'uri': 'https://example.org'}), (Tail, {'lines': 0}), (Tail, {'lines': 201}),
                          (History, {'count': True}), (History, {'count': 21}), (History, {'repo_path': 'D:/a'})):
            with self.assertRaises(ValidationError):
                cls(**args)

    async def test_local_reads_require_approval_before_inspection_and_recheck_switches(self):
        read = self.tools.get('mcp_file_tail').handler
        with self.assertRaises(ToolError):
            await read(self.ctx, Tail())
        self.ctx.approve.assert_not_called()
        self.ctx.user_prompt = r'检查 "D:\Example Folder\data.log"'
        with patch('agent.mcp_tools.checked_path') as check:
            self.ctx.approve.side_effect = lambda *a, **kw: self.enabled.update(filesystem=False)
            with self.assertRaises(ToolError):
                await read(self.ctx, Tail(lines=15))
            self.assertIn('15', self.ctx.approve.await_args.args[0])
            self.enabled['filesystem'] = True
            self.ctx.approve.side_effect = ToolDeclined()
            with self.assertRaises(ToolDeclined):
                await read(self.ctx, Tail())
            check.assert_not_called()
        self.assertFalse(self.hub.servers['filesystem'].opened)

    async def test_filesystem_and_git_bind_one_target_and_cite_results(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as d:
            repo = Path(d).resolve()
            (repo / '.git').mkdir()
            log = repo / 'data.log'
            log.write_text('example', encoding='utf-8')
            try:
                for key, args, path in [('file_tail', Tail(lines=7), log), ('file_info', Empty(), log),
                                        ('git_log', History(count=2), repo), ('git_branches', Empty(), repo)]:
                    with patch('agent.mcp_tools.supplied_path', return_value=str(path)):
                        result = await self.tools.get('mcp_' + key).handler(self.ctx, args)
                        self.assertEqual(result['cite'], 'c1')
                        self.assertIn(str(path), self.ctx.approve.await_args.args[0])
                        self.assertEqual(self.ctx.approve.await_args.kwargs['choices'], ('once',))
                self.assertEqual(self.ctx.approve.await_count, 4)
                self.assertEqual(self.hub.servers['git'].calls, [
                    ('git_log', {'repo_path': str(repo), 'max_count': 2}),
                    ('git_branch', {'repo_path': str(repo), 'branch_type': 'local'})])
                self.assertEqual(self.hub.servers['filesystem'].calls, [
                    ('read_text_file', {'path': str(log), 'tail': 7}), ('get_file_info', {'path': str(log)})])
                with self.assertRaises(BridgeError):
                    self.hub.connect('filesystem', self.ctx.turn_state, target=repo / 'other')
            finally:
                await close_sessions(self.ctx.turn_state)
        self.assertFalse(self.hub.active)

    async def test_rpc_refuses_arbitrary_paths_and_mutations(self):
        for key, method, args in [('filesystem', 'write_file', {}), ('git', 'git_commit', {}),
                                  ('git', 'git_branch', {'repo_path': str(Path.cwd()), 'branch_type': 'remote'}),
                                  ('office', 'convert_to_markdown', {'uri': 'https://example.org'}),
                                  ('filesystem', 'get_file_info', {'path': 'other'})]:
            with self.subTest(method=method):
                with self.assertRaises(BridgeError):
                    self.hub.connect(key, {})
                state = {}
                client = self.hub.connect(key, state, target=Path.cwd())
                with self.assertRaises(BridgeError):
                    await client.call(method, args)
                self.assertFalse(self.hub.servers[key].calls)
                await close_sessions(state)

    async def test_office_uses_disposable_local_copy_only(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as d:
            path = Path(d).resolve() / 'report.docx'
            server = self.hub.servers['office']
            for macro in (True, False):
                with zipfile.ZipFile(path, 'w') as archive:
                    archive.writestr('[Content_Types].xml', 'types')
                    archive.writestr('word/document.xml', 'content')
                    if macro:
                        archive.writestr('word/vbaProject.bin', 'macro')
                with patch('agent.mcp_tools.supplied_path', return_value=str(path)):
                    try:
                        read = self.tools.get('mcp_office').handler
                        if macro:
                            with self.assertRaises(ToolError):
                                await read(self.ctx, Empty())
                            self.assertFalse(server.calls)
                        else:
                            await read(self.ctx, Empty())
                            method, args = server.calls[0]
                            self.assertEqual(method, 'convert_to_markdown')
                            self.assertTrue(args['uri'].startswith('file:///'))
                            copy = Path.from_uri(args['uri'])
                            self.assertNotEqual(copy, path)
                            self.assertFalse(copy.exists())
                            self.assertTrue(path.exists())
                    finally:
                        await close_sessions(self.ctx.turn_state)

    def test_path_checks_refuse_binary_logs_links_and_invalid_repo(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as d:
            folder = Path(d).resolve()
            path = folder / 'data.log'
            path.write_bytes(b'x\x00')
            with self.assertRaises(ValueError):
                checked_path(path, 'read_text_file')
            with self.assertRaises((ValueError, OSError)):
                checked_path(folder, 'git_log')
            alias = folder / 'other.log'
            alias.hardlink_to(path)
            with self.assertRaises(ValueError):
                checked_path(alias, 'get_file_info')

    async def test_private_and_mixed_dns_blocked(self):
        for ips in (['10.1.2.3'], ['127.0.0.1', '93.184.216.34']):
            with patch.object(asyncio.get_running_loop(), 'getaddrinfo',
                              return_value=[(0, 0, 0, 0, (ip, 443)) for ip in ips]):
                with self.assertRaises(BridgeError):
                    await browser_config(public_url(URL), Path('browser'))

    async def test_decline_and_wrong_url_never_start_a_process(self):
        read = self.tools.get('mcp_read').handler
        with self.assertRaises(ToolError):
            await read(self.ctx, Navigate(url='https://different.example/'))
        self.ctx.approve.assert_not_called()
        self.ctx.approve.side_effect = ToolDeclined()
        with self.assertRaises(ToolDeclined):
            await read(self.ctx, Navigate(url=URL))
        with self.assertRaises(ToolDeclined):
            await self.tools.get('mcp_refresh').handler(self.ctx, Empty())
        self.assertEqual(self.web.opened, 0)

    def test_discovery_requires_compatible_methods_and_ignores_unlisted_tools(self):
        def tool(name, fields):
            return SimpleNamespace(name=name, input_schema={'type': 'object', 'properties': dict.fromkeys(fields)})
        methods = [tool('browser_navigate', ['url']), tool('browser_click', ['target']),
                   tool('browser_snapshot', []), tool('arbitrary', [])]
        validate_inventory('playwright', methods)
        for bad in (methods[1:], [*methods, methods[0]], [tool('browser_click', ['selector']), *methods[:1], methods[2]]):
            with self.assertRaises(BridgeError):
                validate_inventory('playwright', bad)

    async def test_denied_profile_and_forbidden_rpc_never_reach_server(self):
        for method, args in [('App', {'name': 'test', 'mode': 'launch'}),
                             ('Snapshot', {'save_path': 'test.png'}), ('PowerShell', {})]:
            state = {}
            client = self.hub.connect('windows', state)
            with self.assertRaises(BridgeError):
                await client.call(method, args)
            await close_sessions(state)
        self.assertFalse(self.windows.calls)
        self.ctx.approve.side_effect = lambda *a, **kw: self.enabled.update(windows=False)
        with self.assertRaises(ToolError):
            await self.tools.get('mcp_displays').handler(self.ctx, Empty())
        self.assertFalse(self.windows.calls)

    async def test_timeout_invalidates_the_session(self):
        self.windows.wait = asyncio.Event()
        with self.assertRaises(TimeoutError):
            await asyncio.wait_for(self.tools.get('mcp_displays').handler(self.ctx, Empty()), .1)
        await close_sessions(self.ctx.turn_state)
        self.assertEqual(self.windows.closed, 1)
        self.assertFalse(self.hub.active)

    async def test_approved_label_cannot_be_rebound_to_changed_link(self):
        self.web.output = SNAP + '\n  - /url: /page'
        await self.tools.get('mcp_read').handler(self.ctx, Navigate(url=URL))
        self.web.output = SNAP + '\n  - /url: /different'
        with self.assertRaises(ToolError):
            await self.tools.get('mcp_click').handler(self.ctx, Click(target='e3'))
        self.assertFalse(any(name == 'browser_click' for name, _ in self.web.calls))

    async def test_browser_receipt_reuses_one_session_and_checks_refs(self):
        await self.tools.get('mcp_read').handler(self.ctx, Navigate(url=URL))
        click = self.tools.get('mcp_click').handler
        with self.assertRaises(ToolError):
            await click(self.ctx, Click(target='e9'))
        self.assertEqual(self.ctx.approve.await_count, 1)
        await click(self.ctx, Click(target='e3'))
        self.assertIn('More', self.ctx.approve.await_args.args[0])
        self.assertEqual(self.web.opened, 1)
        self.assertEqual([m for m, _ in self.web.calls],
                         ['browser_navigate', 'browser_snapshot', 'browser_snapshot', 'browser_click', 'browser_snapshot'])
        self.web.output = SNAP.replace('More', 'Changed')
        with self.assertRaises(ToolError):
            await click(self.ctx, Click(target='e3'))
        self.assertEqual(sum(m == 'browser_click' for m, _ in self.web.calls), 1)
        with self.assertRaises(BridgeError):
            self.hub.connect('playwright', self.ctx.turn_state, public_url('https://other.example/'))

    async def test_window_overview_uses_no_vision_and_revocation_stops_pending_work(self):
        await self.tools.get('mcp_desktop').handler(self.ctx, Empty())
        self.assertEqual(self.windows.calls[0], ('Snapshot', {'use_vision': False, 'use_dom': False,
                                                              'use_annotation': False, 'use_ui_tree': False}))
        self.windows.wait = asyncio.Event()
        task = asyncio.create_task(self.tools.get('mcp_displays').handler(self.ctx, Empty()))
        async with asyncio.timeout(2):
            while len(self.windows.calls) < 2:
                await asyncio.sleep(.01)
            self.enabled['windows'] = False
            self.hub.revoke()
            with self.assertRaises(ToolError):
                await task
        self.assertEqual(self.windows.closed, 1)
        self.assertFalse(self.hub.active)

    async def test_cancel_cleans_up(self):
        self.web.wait = asyncio.Event()
        task = asyncio.create_task(self.tools.get('mcp_read').handler(self.ctx, Navigate(url=URL)))
        async with asyncio.timeout(2):
            while not self.web.calls:
                await asyncio.sleep(.01)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            await close_sessions(self.ctx.turn_state)
        self.assertFalse(self.hub.active)
        self.assertEqual(self.web.closed, 1)

    async def test_office_asks_once_before_model_and_stops_on_refusal(self):
        spec = self.tools.get('mcp_office')
        for permit in (False, True):
            with self.subTest(permit=permit), tempfile.TemporaryDirectory(dir=Path.cwd()) as d:
                path = Path(d).resolve() / 'report.docx'
                with zipfile.ZipFile(path, 'w') as archive:
                    archive.writestr('[Content_Types].xml', 'types')
                    archive.writestr('word/document.xml', 'content')
                model = FakeDashScope(answer('Sample [c1]'))
                turn = Turn(model.model(), r'Summarize "D:\Reports\report.docx"', tools=[spec])
                self.hub.servers['office'].output = 'sample-unique-data'
                def approve(event):
                    if event.type == 'approval.required':
                        self.assertFalse(model.requests)
                        self.assertEqual(event.choices, ['once'])
                        turn.decide(event.approval_id, permit)
                with patch('agent.mcp_tools.supplied_path', return_value=str(path)):
                    events = await collect(turn, approve)
                self.assertEqual(events[-1].status, 'completed')
                self.assertEqual(len(of(events, 'approval.required')), 1)
                self.assertEqual(len(of(events, 'citation')), int(permit))
                self.assertEqual(len(model.requests), int(permit))
                if permit:
                    body = model.requests[0]['body']
                    self.assertFalse(body.get('tools'))
                    self.assertNotIn('sample-unique-data', body['instructions'])
                    self.assertIn('sample-unique-data', str(body['input']))
                else:
                    self.assertFalse(self.hub.servers['office'].calls)
                    self.assertEqual(of(events, 'step.end')[0].status, 'declined')
                self.assertFalse(self.hub.active)

    async def test_turn_approval_and_automatic_release(self):
        model = FakeDashScope(call('read', {'url': URL}, 'mcp_read'), answer('Result [c1]'))
        turn = Turn(model.model(), self.ctx.user_prompt, tools=[self.tools.get('mcp_read')])
        def approve(event):
            if event.type == 'approval.required':
                self.assertEqual(event.choices, ['once'])
                self.assertFalse(self.web.opened)
                turn.decide(event.approval_id, True)
        events = await collect(turn, approve)
        self.assertEqual(events[-1].status, 'completed')
        self.assertEqual(len(of(events, 'approval.required')), 1)
        self.assertEqual(of(events, 'citation')[0].url, URL)
        self.assertFalse(self.hub.active)
        self.assertEqual(self.web.closed, 1)


class McpSettingsTests(unittest.TestCase):
    def test_legacy_switches_and_new_installations_default_to_opt_in(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = Configuration(root)
            expected = {'playwright': True, 'windows': True, 'office': False, 'git': False, 'filesystem': False}
            self.assertEqual(cfg.public()['mcp'], expected)
            incoming = cfg.public()
            incoming['mcp'] = {'playwright': False, 'windows': True}
            cfg.save(incoming)
            self.assertEqual(Configuration(root).public()['mcp'], dict(expected, playwright=False))
            items = MCPHub(root, lambda k: False).inventory()
            self.assertEqual({i['id'] for i in items}, set(expected))
            for item in items:
                self.assertTrue(item['example'].startswith('/' + item['id'] + ' '))

    def test_test_button_and_settings_are_scoped(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = Configuration(root)
            hub = MCPHub(root, lambda name: config.value['mcp'][name])
            hub.servers = {name: FakeServer(name) for name in PROFILES}
            app = FastAPI()
            app.include_router(settings_router(config, root, lambda: None, hub))
            headers = {'X-Castorice-Settings': '1'}
            path = '/api/settings/mcp/windows/test'
            with TestClient(app) as client:
                self.assertEqual(client.post(path).status_code, 403)
                self.assertEqual(client.post(path, headers={**headers, 'origin': 'https://example.org'}).status_code, 403)
                self.assertEqual(client.post('/api/settings/mcp/other/test', headers=headers).status_code, 404)
                self.assertEqual(client.post(path, headers=headers).status_code, 200)
                server = hub.servers['windows']
                self.assertFalse(server.calls)
                self.assertEqual(server.closed, 1)
                settings = config.public()
                settings['mcp']['windows'] = False
                client.put('/api/settings', json=settings).raise_for_status()
                self.assertEqual(client.post(path, headers=headers).status_code, 400)
                self.assertFalse(Configuration(root).value['mcp']['windows'])
                settings = config.public()
                settings['mcp']['command'] = 'arbitrary.exe'
                self.assertEqual(client.put('/api/settings', json=settings).status_code, 400)
