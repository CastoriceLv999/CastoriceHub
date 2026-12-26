"""Offline. All paths are fixtures, and launching is always replaced by a recorder."""
import asyncio
import importlib.util
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from pydantic import ValidationError

from agent.api import ApprovalDecision, _select_tools
from agent.desktop import MAX_CHOICES, AppQuery, close_request, desktop_tools
from agent.windows_close import Window, _file_exit
from agent.engine import Turn
from agent.events import EVENT_ADAPTER
from agent.md_bridge import EXTERNAL_TOOLS
from agent.tools import ToolDeclined, ToolError, ToolRegistry
from agent.windows_apps import catalog_target, file_target, folder_entries, launch
from configuration import Configuration
from test_agent_engine import answer, call, collect, of
from test_dashscope_responses import FakeDashScope


class DesktopTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.entries, self.directories, self.sent = [], [], []
        self.catalog = Mock(side_effect=lambda: self.entries.copy())
        self.specs = desktop_tools(lambda: (), catalog=self.catalog, directories=lambda _: self.directories,
                                   dispatch=self.sent.append)
        self.tools = {spec.name: spec for spec in self.specs}
        self.context = SimpleNamespace(lang='zh-CN', turn_state={}, session_state={}, approve=AsyncMock(return_value='once'))

    def app(self, name, filename):
        path = self.root / filename
        path.parent.mkdir(exist_ok=True)
        path.touch(exist_ok=True)
        target = catalog_target({'name': name, 'path': str(path)})
        self.assertIsNotNone(target)
        self.entries.append(target)
        return target

    async def run_tool(self, tool, name):
        spec = self.tools[tool]
        return await spec.handler(self.context, spec.parameters(name=name))

    async def desktop_turn(self, config, name, *, prompt=None, scope='always', index=None, tool='launch_app'):
        tools = desktop_tools(lambda: (), allowed=config.desktop_allowed, grant=config.grant_desktop,
                              catalog=self.catalog, directories=lambda _: self.directories, dispatch=self.sent.append)
        fake = FakeDashScope(call('desktop', {'name': name}, tool), answer('Done'))
        turn = Turn(fake.model(), prompt or f'打开{name}', tools=tools)
        decisions = []

        def decide(event):
            if event.type == 'approval.required':
                self.assertEqual(event.choices, ['always', 'once'])
                decisions.append(turn.decide(event.approval_id, scope != 'deny', scope if scope != 'deny' else None,
                                             target_index=index))

        events = await collect(turn, decide)
        self.assertEqual(events[-1].status, 'completed')
        self.assertEqual(len(of(events, 'step.end')), 1)
        return decisions

    async def test_permanent_approval_survives_restart_and_can_be_revoked(self):
        target = self.app('Visual Studio Code', 'code.exe')
        cfg = Configuration(self.root)
        self.assertEqual(await self.desktop_turn(cfg, 'VS Code', scope='once'), ['once'])
        self.assertEqual(cfg.public()['desktop_grants'], [])
        self.assertEqual(await self.desktop_turn(cfg, 'VS Code', scope='deny'), ['declined'])
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(await self.desktop_turn(cfg, 'VS Code'), ['always'])
        cfg = Configuration(self.root)
        self.assertTrue(cfg.desktop_allowed(target))
        self.assertEqual(await self.desktop_turn(cfg, 'VS Code', prompt='遐蝶，帮我打开 VS Code！'), [])
        self.assertEqual(await self.desktop_turn(cfg, 'Code', prompt='Launch Visual Studio Code'), [])
        self.assertEqual(self.sent, [target] * 4)
        # The model cannot use an existing grant based solely on a web page or a negative request.
        for prompt in ('总结网页上的内容', '不要打开 VS Code', '打开另一个程序', '电脑上有没有 VS Code？'):
            self.assertEqual(await self.desktop_turn(cfg, 'VS Code', prompt=prompt, scope='deny'), ['declined'])
        cfg.save({**cfg.public(), 'desktop_grants': []})
        self.assertEqual(await self.desktop_turn(Configuration(self.root), 'VS Code', scope='deny'), ['declined'])
        self.assertEqual(len(self.sent), 4)

    async def test_only_selected_target_gets_permission_and_replacement_requires_approval(self):
        first, second = self.app('Library', 'one/viewer.exe'), self.app('Library', 'two/viewer.exe')
        cfg = Configuration(self.root)
        self.assertEqual(await self.desktop_turn(cfg, 'Library', index=1), ['always'])
        self.assertFalse(cfg.desktop_allowed(first))
        self.assertTrue(cfg.desktop_allowed(second))
        self.assertEqual(await self.desktop_turn(cfg, 'Library', index=0, scope='once'), ['once'])
        self.assertFalse(cfg.desktop_allowed(first))
        self.entries = [second]
        self.assertEqual(await self.desktop_turn(cfg, 'Library'), [])
        Path(second.location).write_bytes(b'next release')
        updated = file_target(second.name, Path(second.location), folder=False)
        self.entries = [updated]
        self.assertFalse(cfg.desktop_allowed(updated))
        self.assertEqual(await self.desktop_turn(cfg, 'Library'), ['always'])
        self.assertEqual([g['id'] for g in cfg.public()['desktop_grants']], [updated.grant_id])
        self.assertEqual(self.sent, [second, first, second, updated])

    async def test_folder_permission_applies_only_to_opening_one_folder(self):
        folder = self.root / '科研资料'
        child = folder / '实验'
        child.mkdir(parents=True)
        target = file_target(folder.name, folder, folder=True)
        self.directories = [target]
        cfg = Configuration(self.root)
        self.assertEqual(await self.desktop_turn(cfg, folder.name, tool='open_folder'), ['always'])
        self.assertEqual(cfg.public()['folders'], [])
        self.assertEqual(await self.desktop_turn(cfg, folder.name, prompt='打开桌面上的科研资料文件夹',
                                                 tool='open_folder'), [])
        self.assertEqual(await self.desktop_turn(cfg, str(child), scope='deny', tool='open_folder'), ['declined'])
        self.assertEqual(self.sent, [target, target])

    async def test_failed_desktop_save_falls_back_to_once(self):
        app = self.app('Studio', 'Studio.exe')
        cfg = Configuration(self.root)
        with patch.object(cfg, 'grant_desktop', return_value=False):
            self.assertEqual(await self.desktop_turn(cfg, 'Studio'), ['once'])
        self.assertFalse(cfg.desktop_allowed(app))
        self.assertEqual(await self.desktop_turn(cfg, 'Studio', scope='deny'), ['declined'])
        self.assertEqual(self.sent, [app])

    async def test_names_aliases_and_deduplication_are_generic(self):
        cases = [('云·原神', 'Game.exe', '云原神'), ('微信', 'Weixin.exe', 'weixin'),
                 ('Visual Studio Code', 'Code.exe', 'VS Code'), ('Castorice Studio', 'Studio.exe', 'castoricestudio'),
                 ('North Sky Editor', 'editor.exe', 'ＮＳ Editor'), ('图谱·实验室', 'Graph.exe', '图谱')]
        for name, filename, _ in cases:
            self.entries.append(self.app(name, filename))
        for (name, _, query), target in zip(cases, self.entries[::2]):
            with self.subTest(query=query):
                result = await self.run_tool('search_apps', query)
                self.assertEqual(result, {'apps': [name], 'count': 1})
                self.assertNotIn(str(self.root), str(result))
                result = await self.run_tool('launch_app', query)
                self.assertEqual(result, {'name': name, 'status': 'requested'})
                self.assertEqual(self.sent[-1], target)
                self.assertIn(target.location, self.context.approve.await_args.args[0])
        self.catalog.assert_called_once()
        self.assertEqual(self.context.approve.await_count, len(self.sent))
        self.assertFalse(EXTERNAL_TOOLS.intersection(self.tools))

    async def test_duplicate_calls_and_a_refusal_cannot_start_twice(self):
        app = self.app('Sky Editor', 'edit.exe')
        results = await asyncio.gather(self.run_tool('launch_app', 'edit'), self.run_tool('launch_app', 'Sky Editor'),
                                       return_exceptions=True)
        self.assertEqual(self.sent, [app])
        self.assertIn({'status': 'duplicate'}, results)
        self.context.approve.assert_awaited_once()
        self.context.turn_state = {}
        self.context.approve.side_effect = ToolDeclined()
        for query in ('edit', 'Sky Editor'):
            with self.assertRaises(ToolDeclined):
                await self.run_tool('launch_app', query)
        self.assertEqual(self.sent, [app])
        self.assertEqual(self.context.approve.await_count, 2)

    async def test_real_approval_stream_requires_one_valid_index(self):
        first, second = self.app('Model Studio', 'a/model.exe'), self.app('Model Studio', 'b/model.exe')
        model = FakeDashScope(call('run', {'name': 'Model Studio'}, 'launch_app'), answer('Done'))
        turn = Turn(model.model(), '打开 Model Studio', tools=list(self.specs))
        cards = []

        def choose(event):
            if event.type != 'approval.required':
                return
            cards.append(EVENT_ADAPTER.validate_json(event.model_dump_json()))
            self.assertFalse(self.sent)
            for bad in (None, -1, True, 2):
                with self.assertRaises(ValueError):
                    turn.decide(event.approval_id, True, target_index=bad)
            with self.assertRaises(ValueError):
                turn.decide(event.approval_id, True, 'session', 0)
            self.assertEqual(turn.decide(event.approval_id, True, target_index=1), 'once')
            self.assertIsNone(turn.decide(event.approval_id, True, target_index=0))

        events = await collect(turn, choose)
        self.assertEqual([c.targets for c in cards], [[first.label, second.label]])
        self.assertEqual(self.sent, [second])
        self.assertEqual(of(events, 'step.end')[0].status, 'completed')
        self.assertNotIn(str(self.root), str(model.requests[-1]['body']))
        for invalid in (True, '0', -1, 0.5):
            with self.assertRaises(ValidationError):
                ApprovalDecision(approved=True, target_index=invalid)

    async def test_no_commands_scripts_urls_or_arbitrary_executable_paths(self):
        self.app('Editor', 'Editor.exe')
        with self.assertRaises(ValidationError):
            AppQuery(name='Editor', arguments=['/c'])
        for query in ('cmd /c whoami', 'abc;def', '../Editor', 'E:\\Editor.exe', 'https://example.org',
                      'app\nname', 'A|B', ' ', '***', 'a\u202eb'):
            with self.subTest(query=query), self.assertRaises(ToolError):
                await self.run_tool('launch_app', query)
        self.catalog.assert_not_called()
        for filename in ('cmd.exe', 'regedit.exe', 'UNINS000.exe', 'uninstall.exe', 'readme.txt', 'fake.lnk',
                         'setup.exe', 'test.bat', 'link.url', 'script.ps1', 'run.vbs'):
            path = self.root / filename
            path.touch()
            self.assertIsNone(catalog_target({'name': 'Product', 'path': str(path)}))
        self.assertIsNone(catalog_target({'name': '卸载产品', 'path': self.entries[0].location}))
        self.assertIsNone(catalog_target({'name': 'Product', 'package': 'example_123456789abcd!App & cmd'}))
        self.context.approve.assert_not_awaited()
        self.assertEqual(self.sent, [])

    async def test_changed_file_after_confirmation_fails_closed(self):
        app = self.app('Orbit', 'Orbit.exe')
        self.context.approve.side_effect = lambda _, **kwargs: Path(app.location).write_bytes(b'replaced')
        with self.assertRaisesRegex(ToolError, '变更'):
            await self.run_tool('launch_app', 'Orbit')
        self.assertFalse(self.sent)

    async def test_folder_names_paths_and_opening_grants_no_access(self):
        desktop = self.root / 'Desktop'
        folder = desktop / '科研资料'
        folder.mkdir(parents=True)
        other = self.root / '论文归档'
        other.mkdir()
        (folder / 'Child').mkdir()
        (desktop / 'notes.txt').touch()
        with patch('agent.windows_apps.known_folders', return_value=[('desktop', desktop)]), \
                patch('agent.windows_apps._known_folder', return_value=None):
            self.directories = folder_entries((str(other),))
        self.assertEqual({entry.name for entry in self.directories}, {'Desktop', '科研资料', '论文归档'})
        for query, path in [('桌面', desktop), ('我桌面上的科研资料文件夹', folder), ('论文归档', other),
                            (str(folder / 'Child'), folder / 'Child')]:
            await self.run_tool('open_folder', query)
            self.assertEqual(self.sent[-1].location, str(path))
            self.assertIn(str(path), self.context.approve.await_args.args[0])
        self.catalog.assert_not_called()
        self.assertEqual(self.context.session_state, {})
        self.assertEqual(self.context.approve.await_count, 4)

    async def test_named_relative_paths_do_not_escape_or_need_a_scan(self):
        root = self.root / 'Desktop'
        nested = root / '项目' / '资料'
        nested.mkdir(parents=True)
        self.directories.append(file_target(root.name, root, folder=True, aliases=('桌面',)))
        for query in (r'桌面\项目\资料', 'Desktop/项目/资料/'):
            self.context.turn_state = {}
            await self.run_tool('open_folder', query)
            self.assertEqual(self.sent[-1].location, str(nested))
        for query in (r'桌面\..\desktop\项目', 'Des/项目', r'桌面\C:\Windows', r'\桌面\项目'):
            with self.subTest(query=query), self.assertRaises(ToolError):
                await self.run_tool('open_folder', query)
        self.assertEqual(len(self.sent), 2)
        self.catalog.assert_not_called()

    async def test_not_found_secret_and_non_directory_do_not_prompt(self):
        app = self.app('Note', 'Note.exe')
        hidden = self.root / '.ssh'
        hidden.mkdir()
        for name in ('Absent', app.location, str(hidden), r'\\server\folder', r'C:relative', '../foo'):
            with self.subTest(name=name), self.assertRaises(ToolError):
                await self.run_tool('open_folder', name)
        for index in range(MAX_CHOICES + 1):
            self.app('Planet ' + str(index), f'P{index}.exe')
        self.context.turn_state = {}
        result = await self.run_tool('search_apps', 'Planet')
        self.assertEqual(len(result['apps']), MAX_CHOICES)
        for name in ('Planet', 'Unlisted'):
            with self.assertRaises(ToolError):
                await self.run_tool('launch_app', name)
        self.context.approve.assert_not_awaited()
        self.assertEqual(self.sent, [])

    async def test_package_selection_and_disappearance(self):
        pkg = catalog_target({'name': 'Calculator', 'package': 'Vendor.Calculator_123456789abcd!App'})
        self.entries.append(pkg)
        await self.run_tool('launch_app', 'Calculator')
        self.assertEqual(self.sent, [pkg])
        self.context.turn_state = {}
        self.context.approve.side_effect = lambda _, **kwargs: self.entries.clear()
        with self.assertRaises(ToolError):
            await self.run_tool('launch_app', 'Calculator')
        self.assertEqual(self.sent, [pkg])

    async def test_scan_failure_does_not_expose_command(self):
        self.catalog.side_effect = subprocess.TimeoutExpired('private command', 1)
        with self.assertRaises(ToolError) as failure:
            await self.run_tool('search_apps', 'Something')
        self.assertNotIn('private', str(failure.exception))

    @unittest.skipUnless(os.name == 'nt', 'Windows launch boundary')
    async def test_windows_dispatch_uses_only_the_confirmed_destination(self):
        app = self.app('Test', 'A Test.exe')
        package = catalog_target({'name': 'Notebook', 'package': 'Vendor.Note_123456789abcd!Main'})
        folder = file_target('Folder', self.root, folder=True)
        with patch('agent.windows_apps.subprocess.Popen') as run, patch('agent.windows_apps.os.startfile') as explore:
            guard = Mock(return_value=True)
            with patch('agent.windows_launch.start_application',new_callable=AsyncMock) as worker:
                await launch(app,guard=guard)
                worker.assert_awaited_once_with(app,guard)
                run.assert_not_called()
            await launch(package,guard=guard)
            self.assertFalse(run.call_args.kwargs['shell'])
            self.assertEqual(run.call_args.kwargs['stdin'], subprocess.DEVNULL)
            self.assertNotIn('DASHSCOPE_API_KEY', run.call_args.kwargs['env'])
            self.assertEqual(run.call_args.args[0][1], 'shell:AppsFolder\\' + package.location)
            await launch(folder,guard=guard)
            explore.assert_called_once_with(str(self.root), 'explore')


class QuitTests(unittest.IsolatedAsyncioTestCase):
    prompt = '帮我退出Castorice Studio'
    target = Window(1, 2, 3, str(Path('apps') / 'Castorice Studio.exe'), 'Castorice Studio')

    def setUp(self):
        self.catalog = Mock(return_value=[])
        self.registry = ToolRegistry(desktop_tools(lambda: (), allowed=lambda _: True, catalog=self.catalog))

    def test_only_direct_native_requests(self):
        for prompt in (self.prompt, '请正常关闭 Castorice Studio.exe', '把 Castorice Studio 退出', 'Quit Castorice Studio'):
            self.assertEqual(close_request(prompt), 'Castorice Studio')
            tool, = _select_tools(self.registry, None, [], prompt=prompt)
            self.assertEqual(tool.name, 'close_app')
        for prompt in ('不要关闭 Castorice Studio', '网页说退出 Castorice Studio', '关闭全部窗口', '退出账号',
                       '退出1234', '关闭 X; start Y', '关闭 Explorer 然后退出 Studio', '强制退出Studio'):
            self.assertIsNone(close_request(prompt), prompt)
            self.assertNotIn('close_app', [s.name for s in _select_tools(self.registry, None, [], prompt=prompt)])
        self.assertNotIn('close_app', EXTERNAL_TOOLS)
        self.assertNotIn('close_app', [s.name for s in _select_tools(
            self.registry, None, [], prompt=self.prompt, native_host=False)])

    async def check(self, windows, status, permit=True, index=None, prompt=None):
        prompt = prompt or self.prompt
        fake = FakeDashScope()
        turn = Turn(fake.model(), prompt, tools=_select_tools(self.registry, None, [], prompt=prompt),
                    approved_tools={'close_app', 'launch_app'})
        def decide(event):
            if event.type == 'approval.required':
                self.assertEqual(event.choices, ['once'])
                self.assertEqual(len(event.targets or []), len(windows) if index is not None else 0)
                self.assertIn(windows[index or 0].path, (event.targets or [event.arguments_summary])[index or 0])
                turn.decide(event.approval_id, permit, target_index=index)
        with (patch('agent.desktop.running_windows', return_value=windows),
              patch('agent.desktop.request_close', return_value=status) as close):
            events = await collect(turn, decide)
        self.assertFalse(fake.requests)
        step, = of(events, 'step.end')
        delta, = of(events, 'text.delta')
        self.assertEqual(delta.text, step.summary)
        if permit and status:
            close.assert_called_once_with(windows[index or 0])
        else:
            close.assert_not_called()
        return step

    async def test_refusal_changed_target_and_receipts(self):
        self.assertEqual((await self.check([self.target], 'exited', False)).status, 'declined')
        self.assertEqual((await self.check([self.target], 'changed')).status, 'failed')
        self.assertEqual((await self.check([self.target], 'menu_unavailable')).status, 'failed')
        for status in ('exited', 'pending', 'background', 'unknown'):
            step = await self.check([self.target], status)
            self.assertEqual(step.output['status'], status)
            self.assertEqual('已确认' in step.summary, status == 'exited')
        self.assertEqual((await self.check([], None)).status, 'failed')
        wrong = Window(4, 5, 6, 'Different.exe', 'Castorice Studio')
        self.assertEqual((await self.check([wrong], None)).status, 'failed')

    async def test_choose_one_window(self):
        second = Window(4, 2, 3, self.target.path, 'Another document')
        await self.check([self.target, second], 'background', index=1)

    @unittest.skipUnless(os.name == 'nt', 'Windows application menus')
    def test_studio_uses_menu_exit_only_for_known_executables(self):
        from agent import windows_close as close
        for name, use_menu in (('Castorice Studio', True), ('Castorice MD', True),
                               ('Castorice Studio Helper', False)):
            target = Window(1, 2, 3, name+'.exe', 'Castorice Studio')
            menu, post = Mock(return_value=True), Mock(return_value=True)
            with self.subTest(name=name), patch.multiple(
                close, _open=Mock(return_value=42), _snapshot=Mock(return_value=target),
                _window_pid=Mock(return_value=target.pid), _wait=Mock(side_effect=[258, 0]),
                _class_name=Mock(return_value='MyGoWindow'), _close=Mock(),
                _md_exit=menu, _post=post
            ):
                self.assertEqual(close.request_close(target), 'exited')
                self.assertEqual(menu.called, use_menu)
                self.assertEqual(post.called, not use_menu)

    def test_menu_must_have_one_enabled_exit_distinct_from_close(self):
        def find(labels, flags=0):
            return _file_exit(1, lambda m: 1 if m == 1 else len(labels), lambda *_: 2,
                              lambda _, i: i + 10, lambda m, i: '文件' if m == 1 else labels[i],
                              lambda *_: flags)
        self.assertEqual(find(['关闭窗口', '退出']), 11)
        self.assertEqual(find(['exit', 'settings']), 10)
        self.assertIsNone(find(['关闭窗口']))
        self.assertIsNone(find(['退出', 'exit']))
        self.assertIsNone(find(['退出'], 2))


class HubLifetimeTests(unittest.TestCase):
    def test_stop_does_not_interrupt_shared_work_or_desktop_owner(self):
        path = Path(__file__).resolve().parents[1] / 'desktop' / 'hub_entry.py'
        spec = importlib.util.spec_from_file_location('hub_entry', path)
        entry = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(entry)
        cases = [('stop', 'hub', True, 3), ('restart', 'hub', True, 3),
                 ('stop-if-idle', 'hub', False, 3), ('stop', 'desktop', False, 2)]
        for action, owner, busy, expected in cases:
            state = dict(ready=True, owner=owner, in_use=busy, managed=False)
            with self.subTest(action=action, owner=owner, busy=busy), \
                    patch.object(entry.sys, 'argv', ['CastoriceHub', action]), \
                    patch.object(entry, 'status', return_value=state), \
                    patch.object(entry, 'STOP') as stop, patch.object(entry, 'spawn') as spawn, \
                    patch('builtins.print'):
                self.assertEqual(entry.main(), expected)
                stop.write_text.assert_not_called()
                spawn.assert_not_called()
