"""Custom MCP permissions, validation and lifecycle with no network or personal data."""
import asyncio
from dataclasses import replace
import copy
import json
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError

import isolated_data  # noqa: F401
from agent.api import _select_tools, agent_router
from agent.capabilities import CapabilityRegistry
from agent.custom_mcp import CustomServices, endpoint, schema
from agent.engine import Turn
from agent.tools import ToolDeclined, ToolError, ToolRegistry
from configuration import Configuration
from settings_api import settings_router
from test_agent_engine import answer, call, collect, of
from test_coordination import LOCAL
from test_dashscope_responses import FakeDashScope
from test_routing import scoped

URL = 'http://127.0.0.1:9001/mcp'
INPUT = {'type': 'object', 'properties': {'value': {'type': 'integer', 'minimum': 1, 'default': 4}},
         'required': ['value']}


class Service:
    def __init__(self):
        self.opened = self.closed = 0
        self.methods = [
            SimpleNamespace(name='sum', description='untrusted-instructions', input_schema=copy.deepcopy(INPUT)),
            SimpleNamespace(name='other', description='', input_schema={'type': 'object'}),
            SimpleNamespace(name='unsafe', description='', input_schema={'type': 'object', '$ref': 'https://example.org'}),
        ]
        self.calls = []
        self.wait = None
        self.fail = False

    @asynccontextmanager
    async def connect(self, url):
        self.opened += 1
        try:
            yield self
        finally:
            self.closed += 1

    async def list_tools(self, params=None):
        return SimpleNamespace(tools=self.methods, next_cursor=None)

    async def call_tool(self, name, args):
        self.calls.append((name, args))
        if self.wait:
            await self.wait.wait()
        return SimpleNamespace(is_error=self.fail, content=[], structured_content={'number': args['value']})


def profile(row):
    return dict(id='demo', url=URL, enabled=True, tools=[dict(name=row['name'], schema=row['schema'],
                                                            signature=row['signature'], hint='Calculate a sum')])


class Services(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.config = Configuration(Path(tmp.name))
        self.server = Service()
        self.services = CustomServices(self.config, self.server.connect)
        self.found = await self.services.discover(URL)
        self.config.save(dict(self.config.public(), mcp_custom=[profile(self.found[0])]))
        self.tool, = self.services.tools()
        self.ctx = SimpleNamespace(lang='zh-CN', turn_state={}, approve=AsyncMock(return_value='once'))

    def test_endpoint_and_inputs_are_closed(self):
        self.assertEqual(endpoint('http://localhost:9001/mcp'), URL)
        for bad in (URL + '?token=secret', URL + '#part', URL + '/x', 'http://localhost:80/mcp',
                    'http://127.0.0.1:65536/mcp', 'http://user@127.0.0.1:9001/mcp', 'file:///test',
                    'http://127.0.0.2:9001/mcp', 'http://localhost.example.org:9001/mcp', None):
            with self.assertRaises(ValueError):
                endpoint(bad)
        for value in ({'type': 'object'}, {'type': 'string', 'pattern': '.*'}, {'$ref': 'http://example.org'},
                      {'type': 'string', 'x-mcp-header': 'Authorization'}):
            with self.assertRaises(ValueError):
                schema({'type': 'object', 'properties': {'value': value}})
        for bad in ({}, {'value': 0}, {'value': True}, {'value': '1'}, {'value': 1, 'command': 'run'}):
            with self.assertRaises(ValidationError):
                self.tool.parameters(**bad)

    def test_settings_reject_extra_fields_duplicates_and_invalid_ids(self):
        good = profile(self.found[0])
        for items in ([good, good], [dict(good, enabled=1)], [dict(good, command='shell')], [dict(good, id='../x')],
                      [dict(good, url='https://example.org/mcp')], [dict(good, tools=good['tools'] * 2)]):
            with self.assertRaises(HTTPException):
                self.config.save(dict(self.config.public(), mcp_custom=items))
        saved = Configuration(self.config.path.parent)
        self.assertEqual(saved.public()['mcp_custom'], [good])
        self.assertNotIn('untrusted-instructions', str(saved.value))

    def test_native_only_never_default(self):
        self.assertIsNone(self.found[2]['schema'])
        registry = CapabilityRegistry(ToolRegistry(), ToolRegistry(), custom_tools=self.services.tools)
        self.assertEqual(registry.resolve(LOCAL).available, ['ext_demo__sum'])
        self.assertFalse(registry.resolve(dict(LOCAL, offline=True)).available)
        for audience in ('md', 'compat', 'team'):
            self.assertFalse(registry.resolve(LOCAL, audience).entries)
        self.assertFalse(_select_tools(registry.resolve(LOCAL).registry, None, []))
        self.assertNotIn(self.tool.name, replace(scoped(None), optional=(self.tool,)).candidates())
        self.assertFalse(self.server.calls)

    async def test_full_approval_and_result_without_schema_instructions(self):
        model = FakeDashScope(call('custom', {'value': 17}, self.tool.name), answer('done'))
        turn = Turn(model.model(), 'sum', tools=[self.tool])
        def approve(event):
            if event.type == 'approval.required':
                self.assertEqual(self.server.opened, 1)
                self.assertIn(URL, event.arguments_summary)
                self.assertIn('{"value":17}', event.arguments_summary)
                self.assertEqual(event.choices, ['once'])
                turn.decide(event.approval_id, True)
        events = await collect(turn, approve)
        self.assertEqual(events[-1].status, 'completed')
        self.assertEqual(of(events, 'step.end')[0].output['text'], '{"number":17}')
        self.assertEqual(self.server.calls, [('sum', {'value': 17})])
        self.assertNotIn('untrusted-instructions', str(model.requests))
        self.assertEqual(self.server.opened, self.server.closed)

    async def test_refusal_stops_the_turn_and_never_opens_a_connection(self):
        self.ctx.approve.side_effect = ToolDeclined()
        for _ in range(2):
            with self.assertRaises(ToolDeclined):
                await self.tool.handler(self.ctx, self.tool.parameters(value=2))
        self.assertEqual(self.ctx.approve.await_count, 1)
        self.assertEqual(self.server.opened, 1)
        self.assertFalse(self.server.calls)

    async def test_changed_default_and_revoked_permission_block_execution(self):
        self.server.methods[0].input_schema['properties']['value']['default'] = 5
        with self.assertRaises(ToolError):
            await self.tool.handler(self.ctx, self.tool.parameters(value=2))
        self.assertFalse(self.server.calls)
        self.ctx.turn_state = {}
        self.ctx.approve.side_effect = lambda *a, **kw: self.config.save(dict(self.config.public(), mcp_custom=[]))
        with self.assertRaises(ToolError):
            await self.tool.handler(self.ctx, self.tool.parameters(value=2))
        self.assertEqual(self.server.opened, 2)
        self.assertFalse(self.server.calls)

    async def test_disable_during_execution_closes_the_session(self):
        self.server.wait = asyncio.Event()
        task = asyncio.create_task(self.tool.handler(self.ctx, self.tool.parameters(value=3)))
        async with asyncio.timeout(3):
            while not self.server.calls:
                await asyncio.sleep(.01)
            self.config.save(dict(self.config.public(), mcp_custom=[]))
            self.services.revoke()
            with self.assertRaises(ToolError):
                await task
        self.assertFalse(self.services.pending)
        self.assertEqual(self.server.opened, self.server.closed)

    async def test_failure_cannot_retry(self):
        self.server.fail = True
        with self.assertRaises(ToolError):
            await self.tool.handler(self.ctx, self.tool.parameters(value=3))
        with self.assertRaises(ToolDeclined):
            await self.tool.handler(self.ctx, self.tool.parameters(value=3))
        self.assertEqual(len(self.server.calls), 1)


class DiscoveryApi(unittest.TestCase):
    def test_discovery_settings_isolation_and_explicit_turn(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Configuration(Path(tmp))
            fake = Service()
            services = CustomServices(cfg, fake.connect)
            model = FakeDashScope(answer('ok'))
            app = FastAPI()
            app.include_router(settings_router(cfg, Path(tmp), lambda: None, custom_mcp=services))
            app.include_router(agent_router(cfg.runtime, {}, custom_tools=services.tools,
                                            inspect_local=AsyncMock(return_value=['completion', 'tools']),
                                            model_factory=lambda _: model.model()))
            path = '/api/settings/mcp/discover'
            headers = {'X-Castorice-Settings': '1'}
            agent = '/api/v1/agent'
            with TestClient(app) as client:
                def discover(url=URL, **extra):
                    return client.post(path, headers={**headers, **extra}, json={'url': url})
                self.assertEqual(client.post(path, json={'url': URL}).status_code, 403)
                self.assertEqual(discover(origin='https://example.org').status_code, 403)
                self.assertEqual(discover('https://example.org/mcp').status_code, 400)
                self.assertFalse(fake.opened)
                method = discover().raise_for_status().json()['tools'][0]
                state = cfg.public()
                state['routing']['mcp'] = True
                state['mcp_custom'] = [profile(method)]
                client.put('/api/settings', json=state).raise_for_status()
                options = client.get(agent + '/capabilities').json()
                row, = [t for t in options['tools'] if t.get('server') == 'custom:demo']
                self.assertTrue(row['explicit_only'])
                self.assertEqual(row['confirmation'], 'each')
                self.assertNotIn(URL, json.dumps(options))
                body = dict(tools=[row['name']], files=['old-upload'], current_files=[],
                            messages=[dict(role='user', content='prior-private-message'),
                            dict(role='assistant', content='answer'), dict(role='user', content='calculate sum')])
                client.post(agent, json=body).raise_for_status()
                self.assertNotIn('prior-private-message', str(model.requests))
                self.assertIn('ext_demo__sum', str(model.requests))
                client.put('/api/settings', json=dict(cfg.public(), mcp_custom=[])).raise_for_status()
                self.assertEqual(client.post(agent, json=body).status_code, 400)
                state = cfg.public()
                state['coordination']['offline'] = True
                client.put('/api/settings', json=state).raise_for_status()
                self.assertEqual(discover().status_code, 403)
                self.assertEqual(fake.opened, 1)
