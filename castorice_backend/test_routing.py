"""Native semantic selection. No network access, external services or desktop actions."""
import asyncio
import contextlib
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

import isolated_data  # noqa: F401
from agent.api import agent_router
from agent.desktop import desktop_tools
from agent.embedded_browser import default_browser_tool
from agent.engine import Turn, TurnLimits
from agent.events import EVENT_ADAPTER
from agent.local_code import sandbox_tool
from agent.mcp_bridge import MCPHub
from agent.mcp_tools import mcp_tools
from agent.public_web import public_tools
from agent.routing import Router
from agent.skills import SkillLibrary
from agent.tools import ToolRegistry
from configuration import Configuration
from storage import AgentLog, Database
from test_agent_engine import answer, collect, of, call
from test_coordination import LOCAL
from test_dashscope_responses import FakeDashScope


def selection(*tools, skills=()):
    return httpx.Response(200, json={'done': True, 'done_reason': 'stop', 'prompt_eval_count': 100, 'eval_count': 14,
                                     'message': {'content': json.dumps({'tools': tools, 'skills': skills})}})


def scoped(handler, prompt='调出那个程序'):
    search, extract = public_tools()
    tools = (search, replace(extract, requires=('web_search',)), replace(sandbox_tool(), ready=lambda: True),
             *[tool for tool in desktop_tools(lambda: ()) if tool.name != 'close_app'], default_browser_tool())
    skills = SkillLibrary().select(prompt, tools, 'zh-CN')
    return Router(LOCAL['base_url'], LOCAL['model'], prompt, tools, skills, transport=httpx.MockTransport(handler))


class RoutingTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_selection_reaches_model_and_has_usage(self):
        def choose(request):
            self.assertTrue(str(request.url).endswith('/api/chat'))
            self.assertNotIn('authorization', request.headers)
            body = json.loads(request.content)
            self.assertNotIn('tools', body)
            self.assertFalse(body['stream'])
            self.assertEqual(body['model'], LOCAL['model'])
            self.assertNotIn('private history', str(body))
            self.assertNotIn('run_host_code', str(body))
            self.assertNotIn('mcp_switch', str(json.loads(body['messages'][1]['content'])))
            return selection('launch_app', skills=['desktop-control'])
        router = scoped(choose)
        fake = FakeDashScope(answer('ok'))
        turn = Turn(fake.model(), router.prompt, history=[dict(role='user', content='private history')],
                    tools=router.tools, skills=router.selection, router=router)
        events = await collect(turn)
        self.assertEqual(events[-1].status, 'completed', events)
        step, = of(events, 'step.end')
        self.assertEqual(step.output['tools'], ['launch_app'])
        self.assertEqual(step.output['skills'][0]['reason'], 'semantic')
        body = fake.requests[0]['body']
        self.assertEqual([tool['name'] for tool in body['tools']], ['launch_app'])
        self.assertIn('[desktop-control]', body['instructions'])
        self.assertNotIn('[web-research]', body['instructions'])
        usage, = of(events, 'usage')
        self.assertEqual(usage.requests, 2)
        self.assertGreaterEqual(usage.input_tokens, 100)

    async def test_no_tools_and_dependencies(self):
        router = scoped(lambda _: selection('answer'))
        fake = FakeDashScope(answer('hello'))
        events = await collect(Turn(fake.model(), 'hello', router=router, tools=router.tools))
        self.assertEqual(of(events, 'step.end')[0].output['tools'], [])
        self.assertNotIn('tools', fake.requests[0]['body'])
        result = await scoped(lambda _: selection('web_extract')).classify()
        self.assertEqual([t.name for t in result.tools], ['web_search', 'web_extract'])

    async def test_explanation_keeps_actions_out_and_disabled_skills_stay_out(self):
        plan = scoped(lambda _: selection('launch_app'), '怎么开微信')
        self.assertEqual((await plan.classify()).mode, 'answer')
        selection_without_desktop = replace(plan.selection, disabled=frozenset({'desktop-control'}), matches=())
        restricted = replace(plan, selection=selection_without_desktop, prompt='把微信调出来')
        self.assertNotIn('desktop-control', restricted.catalog(restricted.candidates()))
        self.assertFalse((await restricted.classify()).skills.matches)

    async def test_browser_strategies_and_steering_do_not_expand_permission(self):
        base = scoped(lambda _: selection('web_search', 'open_url'), '打开 https://example.org/')
        self.assertEqual([t.name for t in (await base.classify()).tools], ['open_url'])
        fake = FakeDashScope(answer('ok'))
        turn = Turn(fake.model(), base.prompt, router=base, tools=base.tools)
        def steer(event):
            if event.type == 'step.start':
                self.assertTrue(turn.steer('顺便做个计算'))
        events = await collect(turn, steer)
        result = of(events, 'step.end')[0].output
        self.assertEqual(result['mode'], 'unsure')
        self.assertEqual(result['tools'], [t.name for t in base.tools])

    async def test_invalid_private_or_unavailable_choices_cannot_escalate(self):
        for values in (('run_host_code',), ('close_app',), ('run_code',), ('mcp_read',), ('web_search', 'answer'),
                       ('web_search', 'web_search'), (), ('unknown',)):
            plan = scoped(lambda _: selection(*values))
            result = await plan.classify()
            self.assertEqual(result.mode, 'fallback')
            self.assertEqual(result.tools, plan.tools)
        for reply in [httpx.Response(503), httpx.Response(200, text='not json'), httpx.Response(302),
                      httpx.Response(200, json={'done': False}), selection('web_search', skills=['programming'])]:
            self.assertEqual((await scoped(lambda _: reply).classify()).mode, 'fallback')
        blocked = Mock(side_effect=AssertionError('remote request'))
        result = await replace(scoped(blocked), base_url='https://remote.example').classify()
        self.assertEqual(result.mode, 'fallback')
        blocked.assert_not_called()

    async def test_model_selection_does_not_skip_user_approval(self):
        router = scoped(lambda _: selection('web_search'))
        fake = FakeDashScope(call('search', {'query': 'example'}, 'web_search'), answer('declined'))
        turn = Turn(fake.model(), '查询', tools=router.tools, router=router)
        def reject(event):
            if event.type == 'approval.required':
                turn.decide(event.approval_id, False)
        with patch('agent.public_web.search_public') as search:
            events = await collect(turn, reject)
            search.assert_not_called()
        self.assertEqual(len(of(events, 'approval.required')), 1)
        self.assertEqual(of(events, 'step.end')[-1].status, 'declined')

    async def test_local_profiles_require_a_single_applicable_path(self):
        hub = MCPHub(Path.cwd(), lambda _: True)
        optional = tuple(replace(t, ready=lambda: True) for t in mcp_tools(hub))
        plan = replace(scoped(lambda _: selection('mcp_office')), optional=optional)
        for prompt in ['查看提交', 'https://example.org/file.docx', 'D:/x.docx D:/y.docx', 'D:/a/.env']:
            found = replace(plan, prompt=prompt).candidates()
            self.assertFalse({'mcp_office', 'mcp_file_info', 'mcp_git_log'}.intersection(found))
        doc = replace(plan, prompt='提取 "D:/example.docx"')
        self.assertNotIn('mcp_git_log', doc.candidates())
        self.assertEqual([t.name for t in (await doc.classify()).tools], ['mcp_office'])
        git = replace(plan, prompt='Git 分支 "D:/example"')
        self.assertIn('mcp_git_branches', git.candidates())
        self.assertNotIn('mcp_office', git.candidates())

    async def test_mcp_is_exclusive_requires_an_explicit_opt_in_and_url(self):
        hub = MCPHub(Path.cwd(), lambda _: True)
        optional = tuple(replace(t, ready=lambda: True) for t in mcp_tools(hub))
        choices = lambda _: selection('mcp_read', 'mcp_click', 'open_url', 'web_search')
        plan = replace(scoped(choices), optional=optional)
        self.assertNotIn('mcp_read', plan.candidates())
        plan = replace(plan, prompt='访问 https://example.org/ 点击下一页')
        self.assertEqual([t.name for t in (await plan.classify()).tools], ['mcp_read', 'mcp_click'])
        for names in [('mcp_displays', 'run_python'), ('mcp_switch', 'mcp_read'), ('mcp_click',)]:
            invalid = replace(plan, transport=httpx.MockTransport(lambda _: selection(*names)))
            self.assertEqual((await invalid.classify()).mode, 'fallback')
        self.assertFalse(hub.active)

    async def test_stop_timeout_and_policy_change(self):
        started = asyncio.Event()
        async def slow(_):
            started.set()
            await asyncio.Event().wait()
        plan = replace(scoped(slow), timeout=.05)
        self.assertEqual((await plan.classify()).mode, 'fallback')
        started.clear()
        fake = FakeDashScope()
        turn = Turn(fake.model(), 'hi', router=replace(plan, timeout=10), tools=plan.tools)
        pending = asyncio.create_task(collect(turn))
        await asyncio.wait_for(started.wait(), 2)
        turn.cancel()
        events = await asyncio.wait_for(pending, 2)
        self.assertEqual(events[-1].status, 'cancelled')
        self.assertEqual(of(events, 'step.end')[0].status, 'cancelled')
        changed = replace(scoped(lambda _: selection('answer')), current=lambda: False)
        events = await collect(Turn(fake.model(), 'hi', router=changed, tools=changed.tools))
        self.assertEqual(events[-1].status, 'failed')
        self.assertFalse(fake.requests)

    async def test_short_budget_skips_router(self):
        handler = Mock(side_effect=AssertionError('no steps left'))
        plan = scoped(handler)
        fake = FakeDashScope(answer('done'))
        await collect(Turn(fake.model(), 'hi', tools=plan.tools, router=plan, limits=TurnLimits(max_steps=2)))
        handler.assert_not_called()


class RouteApiTests(unittest.TestCase):
    def test_configuration_and_real_native_transport(self):
        with tempfile.TemporaryDirectory() as directory, contextlib.ExitStack() as scope:
            config = Configuration(directory)
            options = config.public()
            self.assertEqual(options['routing'], {'enabled': True, 'mcp': False})
            opts = options['routing']
            self.assertEqual(config.runtime('agent')['routing'], opts)
            for malformed in ({'enabled': 'true', 'mcp': True}, {'enabled': True}, {'enabled': True, 'mcp': 1}):
                with self.assertRaises(HTTPException):
                    config.save(dict(options, routing=malformed))
            fake = FakeDashScope(*(answer('done') for _ in range(4)))
            db = Database(Path(directory) / 'test.db')
            scope.callback(db.close)
            log = AgentLog(db)
            route = dict(LOCAL, routing=opts)
            calls = []
            def choose(request):
                calls.append(json.loads(request.content))
                return selection('search_apps', skills=['desktop-control'])
            registry = ToolRegistry([*public_tools(), *desktop_tools(lambda: ())])
            app = FastAPI()
            app.include_router(agent_router(lambda _: dict(route), {}, registry=registry, log=log,
                                            model_factory=lambda _: fake.model(),
                                            inspect_local=AsyncMock(return_value=['completion', 'tools']),
                                            routing_transport=httpx.MockTransport(choose)))
            with TestClient(app) as client:
                self.assertEqual(client.get('/api/v1/agent/capabilities').json()['routing'], opts)
                def ask(prompt, **extra):
                    body = dict(messages=[dict(role='user', content=prompt)], **extra)
                    response = client.post('/api/v1/agent', json=body).raise_for_status()
                    return [EVENT_ADAPTER.validate_json(l[6:]) for l in response.text.splitlines() if l.startswith('data: ')]
                events = ask('看看电脑上有哪些编辑器')
                result = log.conversation(events[0].conversation_id)['messages'][-1]
                self.assertEqual(result['skills'][0]['reason'], 'semantic')
                self.assertEqual(result['steps'][0]['output']['tools'], ['search_apps'])
                ask('hi', tools=[])
                ask('$web-research 资料查询')
                ask('你有哪些工具？')
                opts['enabled'] = False
                config.save(options)
                self.assertFalse(Configuration(directory).runtime('agent')['routing']['enabled'])
                ask('看看电脑上有哪些编辑器')
                self.assertEqual(len(calls), 1)
