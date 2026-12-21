"""Capabilities are computed without calling an external model or starting any programs."""
import json
import sys
import unittest
from dataclasses import replace
from unittest.mock import Mock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

import isolated_data  # noqa: F401
from agent.api import agent_router
from agent.capabilities import CapabilityRegistry
from agent.desktop import desktop_tools
from agent.embedded_browser import default_browser_tool
from agent.host_languages import Runtime
from agent.local_code import host_code_tool, sandbox_tool
from agent.tools import ToolRegistry, default_registry
from agent.web_search import hybrid_web_search, hybrid_web_extract
from test_coordination import CLOUD, LOCAL
from test_dashscope_responses import FakeDashScope


class RegistryTests(unittest.TestCase):
    def setUp(self):
        with patch('agent.local_code.discover', return_value={
            'java': Runtime(sys.executable, sys.executable), 'powershell': Runtime(sys.executable),
        }):
            self.host = host_code_tool()
        self.sandbox = replace(sandbox_tool(), ready=lambda: True)
        web = [hybrid_web_search(lambda: self.fail('web call')), hybrid_web_extract(lambda: self.fail('read call'))]
        local = [*web, self.sandbox, self.host, *desktop_tools(lambda: ()), default_browser_tool()]
        self.local = ToolRegistry(local)
        self.all = ToolRegistry([*local, *(t for t in default_registry() if not t.name.startswith('web_'))])
        self.configured = Mock(return_value=True)
        self.center = CapabilityRegistry(self.all, self.local, configured=self.configured)

    def test_local_and_offline_recheck_same_catalog(self):
        local = self.center.resolve(LOCAL)
        self.assertEqual(local.entries['web_search'].implementation, 'public')
        self.assertEqual(local.registry.get('web_search').approval, 'always')
        self.assertEqual(local.entries['run_host_code'].state, 'approval_required')
        self.assertEqual(local.entries['open_url'].confirmation, 'each')
        self.assertEqual(local.entries['close_app'].confirmation, 'each')
        self.assertEqual(local.entries['launch_app'].confirmation, 'target')
        self.assertEqual(local.entries['run_python'].state, 'available')
        self.assertEqual(local.entries['run_code'].reason, 'mode')
        self.assertEqual(set(local.available), {t.name for t in local.registry})
        offline = self.center.resolve(dict(LOCAL, offline=True))
        self.assertEqual(offline.entries['run_host_code'].reason, 'offline')
        self.assertIsNone(offline.registry.get('open_url'))
        languages = {r['name']: r for r in offline.languages()}
        self.assertTrue(languages['java']['installed'])
        self.assertEqual(languages['java']['state'], 'blocked')
        self.assertEqual(languages['rust']['state'], 'missing')
        self.assertIn('完全离线', offline.answer('你能运行 Java 吗', 'zh-CN'))
        self.assertIn('run_python', offline.available)
        self.assertIn('run_host_code', local.available)
        self.configured.assert_not_called()

    def test_client_and_dependency_filters(self):
        for audience in ('md', 'compat', 'team'):
            snapshot = self.center.resolve(LOCAL, audience, grants=set(self.center.md_catalog))
            for item in ('run_host_code', 'open_url', 'close_app'):
                self.assertNotIn(item, snapshot.entries)
            self.assertFalse(snapshot.languages())
        self.assertEqual(self.center.resolve(LOCAL, 'team').available, ['run_python'])
        self.assertFalse(self.center.resolve(LOCAL, 'compat').available)
        self.assertEqual(self.center.resolve(LOCAL, 'md', grants={'web_search'}).available, ['web_search'])
        self.assertFalse(self.center.resolve(LOCAL, 'md', grants=set()).available)
        self.assertFalse(self.center.resolve(LOCAL, 'md').available)
        native = default_registry()
        filtered = CapabilityRegistry(native, ToolRegistry()).resolve(CLOUD, 'md', grants={'web_extract'})
        self.assertEqual(filtered.entries['web_extract'].reason, 'dependency')
        self.assertFalse(filtered.available)
        with self.assertRaises(ValueError):
            self.center.resolve(LOCAL, 'other')

    def test_hybrid_explicit_cloud_tool_is_never_an_auto_tool(self):
        hybrid = dict(LOCAL, mode='hybrid', review=CLOUD)
        snapshot = self.center.resolve(hybrid)
        cloud = snapshot.entries['run_code']
        self.assertEqual(cloud.state, 'approval_required')
        self.assertFalse(cloud.public('en-US')['default'])
        self.assertIsNone(snapshot.registry.get('run_code'))
        self.assertEqual(snapshot.registry.get('web_search').approval, 'always')
        self.assertEqual(snapshot.entries['web_search'].implementation, 'cloud')
        self.assertEqual(self.center.resolve(dict(hybrid, review={})).entries['run_code'].reason, 'not_configured')
        self.assertNotIn('run_code', self.center.resolve(hybrid, 'md', grants={'run_code'}).available)
        self.configured.return_value = False
        preset = ['open_url', 'web_search', 'web_extract']
        self.assertEqual(self.center.resolve(hybrid).browser_selection(preset), ['open_url'])
        self.assertEqual(self.center.resolve(hybrid, bilibili=True).browser_selection(preset),
                         ['open_url', 'web_search'])
        self.assertIsNone(self.center.resolve(hybrid).registry.get('web_search'))
        self.assertIsNotNone(self.center.resolve(hybrid, bilibili=True).registry.get('web_search'))

    def test_missing_runtime_rechecked_and_fail_closed(self):
        ready = Mock(return_value=False)
        probe = Mock(return_value=('powershell',))
        tools = ToolRegistry([replace(self.sandbox, ready=ready), replace(self.host, detected=probe)])
        center = CapabilityRegistry(tools, tools)
        snap = center.resolve(LOCAL)
        self.assertEqual(snap.entries['run_python'].reason, 'runtime_missing')
        self.assertIsNone(snap.registry.get('run_python'))
        self.assertNotIn('java', snap.registry.get('run_host_code').languages)
        self.assertNotIn('java', snap.registry.get('run_host_code').description)
        ready.return_value = True
        self.assertIn('run_python', center.resolve(LOCAL).available)
        self.assertNotIn('run_python', snap.available)

    def test_native_endpoint_and_static_answers_do_not_infer_or_disclose_secrets(self):
        route = dict(LOCAL, api_key='secret-should-not-leak')
        model = FakeDashScope()
        app = FastAPI()
        app.include_router(agent_router(lambda _: route, {}, registry=self.all, local_registry=self.local,
                                        model_factory=lambda _: model.model(),
                                        inspect_local=Mock(side_effect=AssertionError('model probe'))))
        with TestClient(app) as client:
            data = client.get('/api/v1/agent/capabilities')
            self.assertEqual(data.headers['cache-control'], 'no-store')
            self.assertEqual(data.json()['tools'], client.get('/api/v1/agent/protocol').json()['tools'])
            self.assertNotIn('secret-should-not-leak', data.text)
            self.assertNotIn(sys.executable, json.dumps(data.json()).replace('\\\\', '\\'))
            self.assertEqual(data.json()['capability_version'], 1)
            for question, expected in [('你现在有哪些工具？', '本机执行'), ('你支持 Java 吗', 'Java')]:
                answer = client.post('/api/v1/agent', json={'messages': [{'role': 'user', 'content': question}]})
                self.assertIn(expected, answer.text)
                self.assertNotIn('step.start', answer.text)
            self.assertFalse(model.requests)
            route['offline'] = True
            result = client.get('/api/v1/agent/capabilities?lang=en-US').json()
            self.assertFalse(next(t for t in result['tools'] if t['name'] == 'run_host_code')['available'])
            blocked = client.post('/api/v1/agent', json={
                'messages': [{'role': 'user', 'content': 'Execute'}], 'tools': ['run_host_code']})
            self.assertEqual(blocked.status_code, 400)
