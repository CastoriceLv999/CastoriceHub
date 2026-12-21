"""Installation and resume stay inside a single native turn. No subprocess or network."""
import asyncio
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import isolated_data  # noqa: F401
from agent.custom_mcp import CustomServices
from agent.engine import Turn, TurnLimits
from agent.mcp_install import Installer
from agent.mcp_setup import plan_setup
from agent.mcp_tools import mcp_tools
from agent.tool_catalog import catalog
from agent.tools import ToolRegistry
from agent.capabilities import CapabilityRegistry
from configuration import Configuration
from test_agent_engine import answer, call, collect, of
from test_coordination import LOCAL
from test_dashscope_responses import FakeDashScope
from test_mcp_bridge import FakeServer
from test_mcp_install import Fixture, isolated_hub
from test_routing import scoped, selection
from test_tool_catalog import fake_local


class SetupTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.cfg = Configuration(root)
        self.hub = isolated_hub(root)
        self.hub.enabled = lambda key: self.cfg.value['mcp'].get(key, False)
        self.manager = Installer(self.hub, lambda: not self.cfg.value['coordination']['offline'])
        self.services = CustomServices(self.cfg, installer=self.manager)
        self.addAsyncCleanup(self.manager.close)
        self.server = FakeServer('windows')
        self.server.output = '1920x1080'
        self.install = AsyncMock()
        self.enterContext(patch.object(self.manager, '_install', self.install))
        self.enterContext(patch('agent.mcp_install.prerequisite', return_value=''))
        self.enterContext(patch('agent.mcp_setup.prerequisite', return_value=''))
        self.candidate = self.enterContext(patch('agent.mcp_install.server_at', return_value=self.server))
        self.classify = Mock()

    def plan(self, *names, prompt='查看我的显示器分辨率'):
        reg = ToolRegistry(mcp_tools(self.hub))
        center = CapabilityRegistry(reg, reg)
        def fresh():
            return catalog(center.resolve(LOCAL), 'zh-CN', managed=self.services.managed_status())
        self.classify.return_value = selection(*(names or ('mcp_displays',)))
        return replace(scoped(None, prompt), recommendations=fresh(), refresh=fresh,
                       transport=fake_local(self.classify),
                       setup=lambda router, result: plan_setup(self.services, router, result))

    def turn(self, plan=None, *, name='mcp_displays', limits=None):
        plan = plan or self.plan()
        model = FakeDashScope(call('op', {}, name), answer('done'))
        return Turn(model.model(), plan.prompt, tools=plan.tools, router=plan, limits=limits), model

    async def execute(self, turn, decline='', before=None):
        requests = []
        def decide(event):
            if event.type == 'approval.required':
                requests.append(event.tool)
                self.assertEqual(event.choices, ['once'])
                if event.tool == 'mcp_install':
                    self.install.assert_not_called()
                    self.assertIn('PyPI', event.arguments_summary)
                    self.assertFalse(turn.steer('another task'))
                    with self.assertRaises(ValueError):
                        turn.decide(event.approval_id, True, scope='always')
                if before:
                    before(event)
                turn.decide(event.approval_id, event.tool != decline)
                self.assertIsNone(turn.decide(event.approval_id, True))
        return await collect(turn, decide), requests

    async def test_visible_browser_manual_opt_in_is_single_turn(self):
        self.hub.servers['playwright'] = FakeServer('playwright')
        plan = replace(self.plan('mcp_browser', prompt='帮我搜索并播放大侦探11季第六案'), browser_only=True)
        turn, model = self.turn(plan)
        events, prompts = await self.execute(turn, decline='mcp_browser')
        self.assertEqual(prompts, ['mcp_activate', 'mcp_browser'], events)
        self.assertFalse(model.requests)
        self.assertFalse(self.cfg.value['routing']['mcp'])
        self.assertFalse(self.hub.visible.active)
        self.install.assert_not_called()

    async def test_browser_missing_can_install_without_a_supplied_url(self):
        plan = replace(self.plan('mcp_browser', prompt='播放大侦探11季第六案'), browser_only=True)
        result = await plan.classify()
        self.assertEqual(result.needs[0]['input'],'')
        self.assertEqual(plan.setup(plan,result).names,('mcp_browser',))
        self.classify.assert_not_called()

    async def test_one_turn_one_classification_one_action_two_distinct_approvals(self):
        turn, model = self.turn()
        events, prompts = await self.execute(turn)
        self.assertEqual(events[-1].status, 'completed', events)
        self.assertEqual(prompts, ['mcp_install', 'mcp_displays'])
        self.assertEqual(len(of(events, 'message.start')), 1)
        self.assertEqual(len(of(events, 'message.end')), 1)
        self.assertTrue(of(events, 'step.progress'))
        self.assertEqual(self.server.calls, [('DisplayInventory', {})])
        self.classify.assert_called_once()
        self.install.assert_awaited_once()
        self.assertEqual([t['name'] for t in model.requests[0]['body']['tools']], ['mcp_displays'])
        self.assertFalse(self.hub.active)
        self.assertFalse(self.cfg.value['routing']['mcp'])
        self.assertFalse(turn._tools['mcp_displays'].enabled())

    async def test_denied_install_or_timeout_never_starts_install_or_generation(self):
        turn, model = self.turn()
        events, prompts = await self.execute(turn, 'mcp_install')
        self.assertEqual(prompts, ['mcp_install'])
        self.assertFalse(model.requests)
        self.assertEqual(of(events, 'step.end')[-1].status, 'declined')
        turn, model = self.turn(limits=TurnLimits(approval_timeout=.01))
        events = await collect(turn)
        self.assertEqual(of(events, 'step.end')[-1].status, 'declined')
        self.install.assert_not_called()
        self.assertFalse(model.requests)

    async def test_disabled_requires_load_then_action_and_never_persists_grants(self):
        self.cfg.value['mcp']['windows'] = False
        turn, model = self.turn()
        _, prompts = await self.execute(turn, 'mcp_displays')
        self.assertEqual(prompts, ['mcp_install', 'mcp_activate', 'mcp_displays'])
        self.assertFalse(self.server.calls)
        self.assertFalse(self.hub.enabled('windows'))
        self.assertFalse(self.cfg.value['routing']['mcp'])
        self.assertNotIn('mcp_activate', str(model.requests[0]['body']['tools']))

    async def test_declining_activation_leaves_package_only(self):
        self.cfg.value['mcp']['windows'] = False
        turn, model = self.turn()
        events, prompts = await self.execute(turn, 'mcp_activate')
        self.assertEqual(prompts, ['mcp_install', 'mcp_activate'])
        self.assertFalse(self.server.calls)
        self.assertFalse(model.requests)
        self.assertEqual(of(events, 'step.end')[-1].status, 'declined')
        self.assertIs(self.hub.servers['windows'], self.server)

    async def test_managed_addon_only_grants_the_reviewed_method_for_one_turn(self):
        fake = self.candidate.return_value = Fixture()
        turn, model = self.turn(self.plan('managed_get_current_time', prompt='纽约几点了'), name='ext_time__get_current_time')
        events, prompts = await self.execute(turn)
        self.assertEqual(prompts, ['mcp_install', 'mcp_activate', 'ext_time__get_current_time'], events)
        self.assertEqual(fake.calls, [('get_current_time', {})])
        self.assertEqual(len(model.requests[0]['body']['tools']), 1)
        self.assertFalse(self.cfg.value['mcp_custom'])
        self.assertFalse(self.services.pending)
        self.assertEqual(fake.closed, fake.opened)

    async def test_ineligible_mixed_or_incomplete_requests_keep_advice(self):
        for names in [('mcp_click',), ('mcp_git_log',), ('mcp_displays', 'web_search'),
                      ('mcp_displays', 'managed_get_current_time')]:
            turn, model = self.turn(self.plan(*names, prompt='点击网页链接' if 'mcp_click' in names else '查询信息'))
            events, prompts = await self.execute(turn)
            self.assertFalse(prompts)
            self.assertFalse(model.requests)
            self.assertEqual(of(events, 'step.end')[0].output['mode'], 'needs_tool')
        self.install.assert_not_called()

    async def test_unusable_url_and_wrong_office_type_never_start_setup(self):
        for method, prompt in [('mcp_click', '点击 https://127.0.0.1/ 按钮'),
                               ('mcp_office', r'提取 "D:\example.exe" 到 Markdown')]:
            turn, model = self.turn(self.plan(method, prompt=prompt))
            events, prompts = await self.execute(turn)
            self.assertFalse(prompts)
            self.assertFalse(model.requests)
            self.assertNotIn('setup', of(events, 'step.end')[0].output)
        self.install.assert_not_called()

    async def test_browser_card_lists_navigation_dependency_and_cannot_launch_when_denied(self):
        turn, model = self.turn(self.plan('mcp_click', prompt='点击 https://example.org/ 按钮'))
        events = await collect(turn, lambda e: turn.decide(e.approval_id, False) if e.type == 'approval.required' else None)
        approval, = of(events, 'approval.required')
        for value in ('Playwright MCP', 'npm', '浏览器读取网页', '点击网页控件'):
            self.assertIn(value, approval.arguments_summary)
        self.install.assert_not_called()
        self.assertFalse(model.requests)

    async def test_settings_change_after_card_blocks_before_start(self):
        turn, model = self.turn()
        events, _ = await self.execute(turn, before=lambda _: self.cfg.save(self.cfg.public()))
        self.install.assert_not_called()
        self.assertFalse(model.requests)
        self.assertEqual(of(events, 'step.end')[-1].status, 'failed')

    async def test_another_installer_job_is_never_replaced_or_cancelled(self):
        turn, model = self.turn()
        async def hold(*_):
            await asyncio.Event().wait()
        self.install.side_effect = hold
        other = []
        def start_other(_):
            other.append(self.manager.start('git'))
        events, prompts = await self.execute(turn, before=start_other)
        self.assertEqual(prompts, ['mcp_install'])
        self.assertFalse(model.requests)
        self.assertEqual(of(events, 'step.end')[-1].status, 'failed')
        self.assertEqual(self.hub.installing, 'git')
        self.assertEqual(other[0]['state'], 'running')

    async def test_changed_settings_before_operation_block_the_action(self):
        turn, _ = self.turn()
        def change(event):
            if event.tool == 'mcp_displays':
                self.cfg.save(self.cfg.public())
        await self.execute(turn, before=change)
        self.assertFalse(self.server.calls)
        self.assertFalse(self.hub.active)

    async def test_missing_runtime_has_actionable_message_and_never_asks_for_installation(self):
        turn, model = self.turn()
        with patch('agent.mcp_setup.prerequisite', return_value='install uv first'):
            events, prompts = await self.execute(turn)
        self.assertFalse(prompts)
        self.assertFalse(model.requests)
        self.assertIn('install uv first', of(events, 'text.delta')[0].text)
        self.install.assert_not_called()

    async def test_failed_validation_stops_without_fabricating_answer(self):
        self.install.side_effect = OSError('sensitive installer stderr')
        turn, model = self.turn()
        events, prompts = await self.execute(turn)
        self.assertEqual(prompts, ['mcp_install'])
        self.assertFalse(model.requests)
        self.assertNotIn('sensitive installer stderr', str(events))
        self.assertFalse(self.server.calls)

    async def test_cancel_propagates_to_owned_installation(self):
        async def wait(*_):
            await asyncio.Event().wait()
        self.install.side_effect = wait
        turn, model = self.turn()
        def stop(event):
            if event.type == 'approval.required':
                turn.decide(event.approval_id, True)
            if event.type == 'step.progress':
                turn.cancel()
        async with asyncio.timeout(5):
            events = await collect(turn, stop)
        self.assertEqual(events[-1].status, 'cancelled')
        self.assertFalse(self.manager.task)
        self.assertFalse(self.hub.installing)
        self.assertFalse(model.requests)
        self.assertFalse(self.server.calls)
