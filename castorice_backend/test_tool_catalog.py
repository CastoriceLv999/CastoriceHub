"""Intent-only entries must never become executable without normal capability checks."""
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

import isolated_data  # noqa: F401
from agent.api import agent_router
from agent.capabilities import CapabilityRegistry
from agent.engine import Turn
from agent.files import file_tools
from agent.intent_rank import Ranker, MODEL, SMALL_CATALOG, SHORTLIST
from agent.mcp_bridge import MCPHub, ADDONS
from agent.mcp_tools import mcp_tools
from agent.tool_catalog import catalog, Intent, advice, requirements, live_clock_required
from agent.tools import ToolRegistry
from storage import AgentLog, Database
from test_agent_engine import answer, collect, of
from test_coordination import LOCAL
from test_dashscope_responses import FakeDashScope
from test_routing import scoped, selection


def services(installed=False, enabled=True):
    hub = MCPHub(Path.cwd(), lambda _: enabled)
    return tuple(replace(t, ready=lambda: installed, handler=AsyncMock(side_effect=AssertionError('Execution')))
                 for t in mcp_tools(hub))


def intent_list(tools, auto=False, managed=None, lang='zh-CN'):
    reg = ToolRegistry(tools)
    snap = CapabilityRegistry(reg, reg).resolve(LOCAL)
    return catalog(snap, lang, auto_mcp=auto, managed=managed)


def fake_local(handler):
    def respond(request):
        path = request.url.path
        if path == '/api/show':
            return httpx.Response(200, json={'capabilities': ['embedding'], 'model_info': {'local': True}})
        if path == '/api/embed':
            inputs = json.loads(request.content)['input']
            return httpx.Response(200, json={'embeddings': [[1, 0]] * (len(inputs) - 1) + [[0, 1]]})
        if path == '/api/chat':
            return handler(request)
        raise AssertionError(path)
    return httpx.MockTransport(respond)


class RankingTests(unittest.IsolatedAsyncioTestCase):
    def test_wall_clock_fallback_requires_a_supported_operation_and_no_fixed_reference(self):
        items = (Intent('managed_get_time_ago', 'Time ago', 'time', 'missing'),)
        for q in ('巴黎时间倒退 90 分钟，具体是几点？', '按洛杉矶当地时间算，三小时前是哪天几点？',
                  'What time was it 2 hours ago in London?'):
            self.assertTrue(live_clock_required(q, {'run_python'}, items))
            self.assertFalse(live_clock_required(q, {'run_python'}, ()))
            self.assertFalse(live_clock_required(q, {'answer'}, items))
        for q in ('假设现在四点，3小时前是几点', '12:35 往前推 20 分钟是几点？', '用 Python 计算两小时前是几点',
                  '三小时前到现在一共有多少秒', '给我算算十的三次方'):
            self.assertFalse(live_clock_required(q, {'run_python'}, items))

    async def test_ranked_advice_does_not_override_an_explanation_or_pure_calculation(self):
        items = (Intent('managed_get_time_ago', 'Time ago', 'time', 'missing'),)
        for q, intent, expected in [('怎么查两小时前是几点？', 'answer', 'answer'),
                                    ('伦敦两小时前几点？', 'action', 'needs_tool'),
                                    ('14:15 往前推两小时几点？', 'action', 'tools')]:
            def respond(request):
                result = selection('run_python').json()
                result['message']['content'] = json.dumps(dict(intent=intent, tools=['run_python'], skills=[]))
                return httpx.Response(200, json=result)
            plan = replace(scoped(None, q), recommendations=items, transport=fake_local(respond))
            result = await plan.classify()
            self.assertEqual(result.mode, expected)

    async def test_rank_all_and_cache_only_catalog(self):
        items = intent_list(services())
        seen = []
        def respond(req):
            data = json.loads(req.content)
            self.assertEqual(data['model'], MODEL)
            if req.url.path == '/api/show':
                return httpx.Response(200, json={'model_info': {'x': 1}, 'capabilities': ['embedding']})
            seen.append(data['input'])
            self.assertEqual(data['options']['num_ctx'], 1024)
            return httpx.Response(200, json={'embeddings': [[0, 1]] * (len(data['input']) - 1) + [[1, 0]]})
        ranker = Ranker()
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            for q in ['屏幕分辨率', 'another request']:
                ranked, method = await ranker.rank(client, LOCAL['base_url'], items, q)
                self.assertEqual(method, 'hybrid')
                self.assertCountEqual(ranked, items)
        self.assertEqual(len(seen[0]), len(items) + 1)
        self.assertEqual(seen[1], ['another request'])
        self.assertNotIn('another request', repr(ranker._cache))

    async def test_embedding_failure_keeps_small_catalog_and_limits_large_one(self):
        items = intent_list(services())
        for payload in [{'model_info': {'x': 1}, 'remote_host': 'external', 'capabilities': ['embedding']},
                        {}, {'model_info': {'x': 1}, 'capabilities': ['embedding'], 'embeddings': [[0]]}]:
            paths = []
            def respond(req):
                paths.append(req.url.path)
                return httpx.Response(200, json=payload)
            async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
                ranked, method = await Ranker().rank(client, LOCAL['base_url'], items, '显示器分辨率')
                self.assertEqual(method, 'bm25')
                self.assertCountEqual(ranked, items)
                self.assertEqual(ranked[0].name, 'mcp_displays')
                if 'embeddings' not in payload:
                    self.assertEqual(paths, ['/api/show'])
                large = tuple(Intent(f'name{i}', 'tool', 'windows', 'missing') for i in range(SMALL_CATALOG + 5))
                ranked, _ = await Ranker().rank(client, LOCAL['base_url'], large, 'question')
                self.assertEqual(len(ranked), SHORTLIST)

    async def test_no_side_effect_when_missing_disabled_or_manual(self):
        for installed, enabled, expected in [(False, True, 'missing'), (False, False, 'missing_disabled'),
                                              (True, False, 'disabled'), (True, True, 'manual')]:
            tools = services(installed, enabled)
            plan = scoped(None, '我的显示器有几个')
            def choose(request):
                data = json.loads(request.content)
                brief = json.loads(data['messages'][1]['content'])
                self.assertNotIn('tools', data)
                self.assertIn('mcp_displays', brief['extensions'])
                self.assertNotIn('mcp_displays', brief['tools'])
                self.assertNotIn('private history', str(data))
                return selection('mcp_displays')
            plan = replace(plan, recommendations=intent_list(tools), transport=fake_local(choose))
            model = FakeDashScope()
            turn = Turn(model.model(), plan.prompt, tools=plan.tools, router=plan,
                        history=[dict(role='user', content='private history')])
            events = await collect(turn)
            self.assertEqual(events[-1].status, 'completed', events)
            step, = of(events, 'step.end')
            self.assertEqual(step.output['mode'], 'needs_tool')
            self.assertEqual(step.output['tools'], [])
            self.assertEqual(step.output['requirements'][0]['state'], expected)
            self.assertEqual(step.output['ranking'], 'hybrid')
            self.assertIn('Windows-MCP', of(events, 'text.delta')[0].text)
            self.assertFalse(model.requests)
            self.assertFalse(of(events, 'approval.required'))
            for t in tools:
                t.handler.assert_not_called()

    async def test_policy_refresh_and_steering_discard_stale_advice(self):
        tools = services()
        plan = replace(scoped(None), recommendations=intent_list(tools),
                       transport=fake_local(lambda _: selection('mcp_displays')), refresh=lambda: ())
        model = FakeDashScope()
        events = await collect(Turn(model.model(), plan.prompt, tools=plan.tools, router=plan))
        self.assertTrue(of(events, 'error'))
        self.assertFalse(model.requests)
        model = FakeDashScope(answer('ok'))
        turn = Turn(model.model(), plan.prompt, router=plan, tools=plan.tools)
        events = await collect(turn, lambda e: turn.steer('更新请求') if e.type == 'step.start' else None)
        self.assertEqual(of(events, 'step.end')[0].output['mode'], 'unsure')
        self.assertNotIn('requirements', of(events, 'step.end')[0].output)

    async def test_ordinary_web_and_word_do_not_require_extensions(self):
        for q, name, expected in [('用浏览器搜索杭州天气', 'mcp_read', 'web_search'),
                                  ('打开 https://example.org/', 'mcp_read', 'open_url'),
                                  (r'总结 "D:\sample.docx"', 'mcp_office', 'read_file')]:
            basic = scoped(None, q)
            plan = replace(basic, recommendations=intent_list(services()), tools=(*basic.tools, *file_tools(lambda: [])),
                           transport=fake_local(lambda _: selection(name)))
            result = await plan.classify()
            self.assertFalse(result.needs)
            self.assertIn(expected, [t.name for t in result.tools])

    def test_addons_installing_and_unknown_services(self):
        managed = {'installing': 'office', 'time': {name: ('configure', '') for name in ADDONS['time']['methods']}}
        tools = services()
        extra = replace(tools[0], server='custom:unknown', name='ext_dummy__call')
        items = intent_list((*tools, extra), managed=managed)
        self.assertEqual(len(items), 14)
        self.assertFalse(any(i.server.startswith('custom:') for i in items))
        for key, state in [('office', 'installing'), ('time', 'configure')]:
            rows = requirements([i for i in items if i.server == key], 'task')
            self.assertEqual(rows[0]['state'], state)
            self.assertIn(rows[0]['title'], advice(rows, 'en-US'))


class CatalogApi(unittest.TestCase):
    def test_catalog_receipt_and_mode_exclusions(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp) / 'test.db')
            try:
                log = AgentLog(db)
                registry = ToolRegistry([*scoped(None).tools, *services()])
                route = dict(LOCAL, routing={'enabled': True, 'mcp': False})
                app = FastAPI()
                model = FakeDashScope()
                app.include_router(agent_router(lambda _: route, {}, registry=registry, log=log,
                                                model_factory=lambda _: model.model(),
                                                inspect_local=AsyncMock(return_value=['completion', 'tools']),
                                                routing_transport=fake_local(lambda _: selection('mcp_displays'))))
                with TestClient(app) as client:
                    path = '/api/v1/agent'
                    before = client.get(path + '/capabilities').json()
                    self.assertEqual(len(before['intent_catalog']), 11)
                    self.assertFalse(any(t['available'] for t in before['tools'] if t.get('server')))
                    response = client.post(path, json={'messages': [{'role': 'user', 'content': '我的显示器分辨率'}]})
                    response.raise_for_status()
                    data = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith('data: ')]
                    record = log.conversation(data[0]['conversation_id'])['messages'][-1]
                    self.assertEqual(record['steps'][0]['output']['requirements'][0]['server'], 'windows')
                    self.assertFalse(model.requests)
                    route['offline'] = True
                    self.assertEqual(client.get(path + '/capabilities').json()['intent_catalog'], [])
                    route['offline'] = False
                    route['routing']['enabled'] = False
                    self.assertEqual(client.get(path + '/protocol').json()['intent_catalog'], [])
            finally:
                db.close()
