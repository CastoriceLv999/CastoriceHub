"""The default suite never opens a window. A live test needs a dedicated VS Code process."""
import asyncio
import os
import secrets
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from pydantic import ValidationError

from agent.api import _select_tools
from agent.embedded_browser import BrowserFailure, BrowserWindow, OpenUrl, default_browser_tool, embedded_browser_tool, page_url
from agent.engine import Turn, build_model
from identity import AGENT_INSTRUCTIONS
from agent.md_bridge import EXTERNAL_TOOLS
from agent.tools import ToolDeclined, ToolError, ToolRegistry
from agent.vscode_browser import navigate_vscode, vscode_windows
from test_agent_engine import answer, call, collect, of
from test_dashscope_responses import FakeDashScope


class BrowserRoutingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.discover = Mock(side_effect=AssertionError('Unexpected VS Code lookup'))
        self.dispatch = Mock()
        self.browser = default_browser_tool(self.dispatch)
        self.code = embedded_browser_tool(self.discover, Mock())
        self.registry = ToolRegistry([self.browser, self.code])
        self.url = 'https://example.org/watch?v=123#video'
        self.ctx = SimpleNamespace(lang='zh-CN', turn_state={}, user_prompt='', approve=AsyncMock(return_value='once'))

    def test_smart_selection_never_guesses_an_editor(self):
        self.assertNotIn('open_url', EXTERNAL_TOOLS)
        self.assertEqual(self.registry.select(None), [self.browser])
        for message in ('帮我打开并播放B站原神的最新视频', '打开原神B站官方最新视频', '打开 VS Code 官网',
                        '请打开 https://example.org/vscode/browser', 'Open the VS Code documentation',
                        '不要用VSCode打开，使用系统默认浏览器', 'open a video without using VS Code'):
            with self.subTest(message=message):
                tools = _select_tools(self.registry, None, [], prompt=message)
                self.assertEqual(tools, [self.browser])
                self.assertNotIn('VS Code', tools[0].instructions('zh-CN'))
        for message in ('在 VS Code 内置浏览器中打开 https://example.org', '请用vscode打开网页',
                        '在 Visual Studio Code 里访问网站', 'Open https://example.org in VS Code'):
            with self.subTest(message=message):
                self.assertEqual(_select_tools(self.registry, None, [], prompt=message), [self.code])
        for message in ('用 Studio 内置浏览器打开', '请在内置浏览器打开', 'open in the embedded browser'):
            self.assertEqual(_select_tools(self.registry, None, [], prompt=message), [])
        self.assertEqual(_select_tools(self.registry, [], [], prompt='用 VS Code 打开网页'), [])
        self.assertEqual(_select_tools(self.registry, [self.code.name], [], prompt='打开网页'), [self.code])
        self.assertEqual(_select_tools(self.registry, ['open_url'], [], prompt='在 VS Code 打开网页'), [self.browser])

    async def test_bilibili_request_cannot_open_a_guessed_page_without_search(self):
        message = '帮我打开并播放B站原神的最新视频'
        self.ctx.user_prompt = message
        with self.assertRaises(ToolError):
            await self.browser.handler(self.ctx, OpenUrl(url=self.url))
        self.ctx.approve.assert_not_awaited()
        self.dispatch.assert_not_called()
        self.discover.assert_not_called()

    async def test_native_default_browser_is_approved_once_without_editor_lookup(self):
        message = '帮我打开并播放这个视频 ' + self.url
        fake = FakeDashScope(call('open', {'url': self.url}, 'open_url'), answer('Done'))
        tools = _select_tools(self.registry, None, [], prompt=message)
        turn = Turn(fake.model(), message, tools=tools)

        def decide(event):
            if event.type == 'approval.required':
                self.assertEqual(event.tool, 'open_url')
                self.assertEqual(event.choices, ['once'])
                self.assertIn(self.url, event.arguments_summary)
                self.assertIn('默认浏览器', event.arguments_summary)
                self.dispatch.assert_not_called()
                turn.decide(event.approval_id, True, 'once')

        events = await collect(turn, decide)
        self.assertEqual(of(events, 'step.end')[0].status, 'completed')
        self.assertEqual(of(events, 'step.end')[0].output['status'], 'requested')
        self.dispatch.assert_called_once_with(self.url)
        self.discover.assert_not_called()
        self.assertNotIn('open_in_app_browser', str(fake.requests))
        self.assertNotIn('VS Code', str(fake.requests))

    async def test_decline_or_invalid_url_cannot_open_another_browser(self):
        with self.assertRaises(ToolError):
            await self.browser.handler(self.ctx, OpenUrl(url='file:///fake.exe'))
        self.ctx.approve.assert_not_awaited()
        self.ctx.approve.side_effect = ToolDeclined()
        with self.assertRaises(ToolDeclined):
            await self.browser.handler(self.ctx, OpenUrl(url=self.url))
        with self.assertRaises(ToolDeclined):
            await self.code.handler(self.ctx, OpenUrl(url='https://example.org/retry'))
        self.ctx.approve.assert_awaited_once()
        self.dispatch.assert_not_called()
        self.discover.assert_not_called()

    async def test_protocol_handler_gets_one_url_no_commands_or_fallback(self):
        with patch('agent.embedded_browser.os.startfile', create=True) as start:
            tool = default_browser_tool()
            await tool.handler(self.ctx, OpenUrl(url=self.url))
            with self.assertRaises(ToolError):
                await tool.handler(self.ctx, OpenUrl(url=self.url))
            start.assert_called_once_with(self.url, 'open')
            start.side_effect = OSError('internal error')
            with self.assertRaisesRegex(ToolError, '默认浏览器'):
                await tool.handler(self.ctx, OpenUrl(url='https://example.org/other'))
            self.assertEqual(start.call_count, 2)
        self.discover.assert_not_called()


class BrowserToolTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.a = BrowserWindow(31, 7, r'D:\Test\Code.exe', 'First - Visual Studio Code')
        self.b = BrowserWindow(32, 7, r'D:\Test\Code.exe', 'Second - Visual Studio Code')
        self.windows = [self.a]
        self.navigate = Mock(return_value=True)
        self.tool = embedded_browser_tool(lambda: self.windows, self.navigate)
        self.ctx = SimpleNamespace(lang='zh-CN', turn_state={}, user_prompt='', approve=AsyncMock(return_value='once'),
                                   progress=AsyncMock())
        self.url = 'https://example.org/news?q=page#today'

    async def invoke(self):
        return await self.tool.handler(self.ctx, OpenUrl(url=self.url))

    async def test_confirm_exact_address_and_disallow_duplicate_tabs(self):
        self.assertNotIn(self.tool.name, EXTERNAL_TOOLS)
        output = await self.invoke()
        self.assertEqual(output['status'], 'address_verified')
        self.assertEqual(self.navigate.call_args.args[:2], (self.a, self.url))
        self.assertIn(self.url, self.ctx.approve.await_args.args[0])
        self.assertIn(self.a.label, self.ctx.approve.await_args.args[0])
        self.assertEqual(self.ctx.approve.await_args.kwargs['choices'], ('once',))
        self.assertNotIn(self.a.executable, str(output))
        with self.assertRaisesRegex(ToolError, '重复'):
            await self.invoke()
        self.navigate.assert_called_once()
        self.ctx.approve.assert_awaited_once()

    async def test_unverified_navigation_never_claims_success(self):
        self.navigate.return_value = False
        output = await self.invoke()
        self.assertEqual(output['status'], 'requested')
        self.assertIn('未核对', self.tool.rendered(output, {}, 'zh-CN').summary)

    async def test_missing_host_refusal_and_changed_focus_stop_without_fallback(self):
        self.windows.clear()
        with self.assertRaisesRegex(ToolError, 'VS Code'):
            await self.invoke()
        self.ctx.approve.assert_not_awaited()
        self.windows.append(self.a)
        self.ctx.turn_state.clear()
        self.ctx.approve.side_effect = ToolDeclined()
        with self.assertRaises(ToolDeclined):
            await self.invoke()
        with self.assertRaises(ToolDeclined):
            await self.tool.handler(self.ctx, OpenUrl(url='https://example.org/another'))
        self.ctx.approve.assert_awaited_once()
        self.navigate.assert_not_called()
        self.ctx.turn_state.clear()
        self.ctx.approve.side_effect = None
        self.navigate.side_effect = BrowserFailure('focus')
        with self.assertRaisesRegex(ToolError, '焦点'):
            await self.invoke()
        self.navigate.assert_called_once()

    async def test_multiple_windows_need_a_selected_index_and_allow_only_once(self):
        self.windows.append(self.b)
        fake = FakeDashScope(call('browse', {'url': self.url}, self.tool.name), answer('Done'))
        turn = Turn(fake.model(), '在内置浏览器打开 ' + self.url, tools=[self.tool])

        def decide(event):
            if event.type != 'approval.required':
                return
            self.navigate.assert_not_called()
            self.assertEqual(event.targets, [self.a.label, self.b.label])
            for scope, index in [('always', 0), ('session', 0), ('once', None), ('once', 2)]:
                with self.assertRaises(ValueError):
                    turn.decide(event.approval_id, True, scope, index)
            self.assertEqual(turn.decide(event.approval_id, True, 'once', 1), 'once')

        events = await collect(turn, decide)
        self.assertEqual(of(events, 'step.end')[0].status, 'completed')
        self.assertEqual(self.navigate.call_args.args[:2], (self.b, self.url))
        self.assertNotIn(self.b.executable, str(fake.requests))

    def test_untrusted_urls_and_arbitrary_window_input_are_not_accepted(self):
        for unsafe in ['file:///C:/foo', 'data:text/html,hello', 'javascript:alert(1)', 'vscode://command',
                       'https://alice:pwd@site.invalid/', 'http://user@foo.bar', 'https://test\\@host',
                       'https://host\r\nnext', 'http://host/%0D', 'https://', 'www.example.org',
                       'http://[bad/', 'http://example.org:65536/', 'https://site/\u202ehere']:
            with self.subTest(url=unsafe), self.assertRaises(BrowserFailure):
                page_url(unsafe)
        with self.assertRaises(ValidationError):
            OpenUrl(url=self.url, handle=31, keys='Ctrl+A')
        self.assertEqual(page_url('https://example.org/中文'), 'https://example.org/%E4%B8%AD%E6%96%87')

    async def test_cancellation_signals_background_adapter(self):
        started = threading.Event()
        stopped = threading.Event()

        def wait_for_cancel(window, url, stop):
            started.set()
            if stop.wait(3):
                stopped.set()

        self.navigate.side_effect = wait_for_cancel
        task = asyncio.create_task(self.invoke())
        self.assertTrue(await asyncio.to_thread(started.wait, 2))
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(await asyncio.to_thread(stopped.wait, 2))


@unittest.skipUnless(os.environ.get('CASTORICE_TEST_CODE_PID'), 'needs an isolated VS Code test window')
class IntegratedBrowserSmoke(unittest.TestCase):
    def test_loopback_navigation(self):
        pid = int(os.environ['CASTORICE_TEST_CODE_PID'])
        windows = [w for w in vscode_windows() if w.pid == pid]
        self.assertEqual(len(windows), 1, 'Use exactly one visible test window')
        hits = {'/probe-' + secrets.token_hex(12): threading.Event() for _ in range(2)}

        class Probe(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path not in hits:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header('Content-Type', 'text/html; charset=utf-8')
                self.end_headers()
                self.wfile.write(b'<title>Castorice Browser Check</title><h1>Castorice Browser Check</h1>')
                hits[self.path].set()

            def log_message(self, *args):
                pass

        with ThreadingHTTPServer(('127.0.0.1', 0), Probe) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                tool = embedded_browser_tool(lambda: [w for w in vscode_windows() if w.pid == pid], navigate_vscode)
                for index, (path, hit) in enumerate(hits.items()):
                    url = page_url(f'http://127.0.0.1:{server.server_port}{path}')
                    model_name = os.environ.get('CASTORICE_TEST_BROWSER_MODEL')
                    if model_name:
                        model = build_model({'provider': 'ollama', 'model': model_name, 'api_key': '',
                                             'base_url': 'http://127.0.0.1:11434', 'can_think': False})
                    else:
                        model = FakeDashScope(call(f'nav_{index}', {'url': url}, tool.name), answer('Done')).model()
                    turn = Turn(model, '用 VS Code 的内置浏览器打开 ' + url, tools=[tool],
                                instructions=AGENT_INSTRUCTIONS, thinking=False)

                    def approve(event):
                        if event.type == 'approval.required':
                            # Never grant a different URL, another process or multiple actions.
                            expected = event.arguments_summary.endswith('\n\n' + url)
                            turn.decide(event.approval_id, expected and event.tool == tool.name and not event.targets,
                                        scope='once')

                    events = asyncio.run(collect(turn, approve))
                    ends = of(events, 'step.end')
                    self.assertEqual([e.status for e in ends], ['completed'], [e.summary for e in ends])
                    self.assertTrue(hit.wait(4), 'The test page did not receive a request')
                    self.assertIn('address_verified', str(ends[0].output))
                    print('Confirmed one matching URL in the test host')
            finally:
                server.shutdown()
                thread.join(3)
