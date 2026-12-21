"""Offline fixtures for the ModelBest public Chat Completions contract."""
import json
import os
import time
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

import isolated_data  # noqa: F401
from configuration import Configuration
from settings_api import settings_router
from agent.capabilities import CapabilityRegistry
from agent.desktop import desktop_tools
from agent.engine import Turn, build_model
from agent.planning import disclosure
from agent.tools import ToolRegistry
from providers import modelbest as mb
from providers.modelbest_chat import ModelBestChatModel
from test_agent_engine import collect, of, order_tool


def event(delta, finish=None):
    return dict(choices=[dict(index=0, delta=delta, finish_reason=finish)])


def sse(*items, complete=True):
    data = ''.join('data: ' + json.dumps(row) + '\n\n' for row in items)
    return httpx.Response(200, text=data + ('data: [DONE]\n\n' if complete else ''))


def tool(index, name, args):
    return dict(index=index, id=f'id{index}', type='function', function=dict(name=name, arguments=args))


class ModelBestTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.user_key = self.enterContext(patch.object(mb, 'user_key', return_value='sample-env-key'))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cfg = Configuration(self.root)
        data = self.cfg.public()
        data['coordination']['mode'] = 'modelbest'
        next(c for c in data['connections'] if c['provider']=='modelbest')['api_key'] = 'mb-test-private'
        self.cfg.save(data)

    def test_environment_key_migration_and_no_secret_persisted(self):
        old = json.loads(self.cfg.path.read_text('utf-8'))
        slot = next(c for c in old['connections'] if c['provider'] == 'modelbest')
        slot.pop('modelbest_env_version')
        slot.update(secret='', use_environment_key=False)
        self.cfg.path.write_text(json.dumps(old), encoding='utf-8')
        cfg = Configuration(self.root)
        view = cfg.public()
        info = next(c for c in view['connections'] if c['provider']=='modelbest')
        self.assertTrue(info['has_key'])
        self.assertEqual(info['key_source'], 'MODEL_BEST')
        self.assertEqual(cfg.runtime('agent')['api_key'], 'sample-env-key')
        self.assertNotEqual(cfg.connection('bailian')['api_key'], 'sample-env-key')
        cfg._mb_verified = (cfg.mb_signature(), time.monotonic() + 60)
        self.assertTrue(cfg.runtime('agent')['tools_verified'])
        self.user_key.return_value = 'rotated-env-key'
        self.assertFalse(cfg.runtime('agent')['tools_verified'])
        self.assertEqual(cfg.runtime('agent')['api_key'], 'rotated-env-key')
        cfg.save(view)
        for key in ('sample-env-key', 'rotated-env-key'):
            self.assertNotIn(key, json.dumps(cfg.public()) + cfg.path.read_text('utf-8'))

    def test_saved_key_wins_and_clear_disables_fallback_across_restarts(self):
        view = self.cfg.public()
        slot = next(c for c in view['connections'] if c['provider']=='modelbest')
        self.assertEqual(slot['key_source'], 'saved')
        self.assertEqual(self.cfg.runtime('agent')['api_key'], 'mb-test-private')
        slot['clear_key'] = True
        self.cfg.save(view)
        cfg = Configuration(self.root)
        self.assertEqual(cfg.runtime('agent')['api_key'], '')
        view = cfg.public()
        slot = next(c for c in view['connections'] if c['provider']=='modelbest')
        self.assertFalse(slot['has_key'])
        slot['use_environment_key'] = True
        cfg.save(view)
        self.assertEqual(Configuration(self.root).runtime('agent')['api_key'], 'sample-env-key')

    def test_config_and_no_paid_fallback(self):
        route = Configuration(self.root).runtime('agent')
        self.assertEqual(route['model'], mb.VISION[0])
        self.assertEqual(disclosure(route)['execution']['destination'], 'api.modelbest.cn')
        self.assertIsInstance(build_model(route), ModelBestChatModel)
        self.assertNotIn('mb-test-private', json.dumps(self.cfg.public()) + self.cfg.path.read_text('utf-8'))
        data = self.cfg.public()
        data['coordination']['modelbest_model'] = mb.TEXT[0]
        with self.assertRaises(HTTPException):
            self.cfg.save(data)
        data['coordination']['modelbest_allow_points'] = True
        self.cfg.save(data)
        self.assertEqual(self.cfg.runtime('agent')['model'], mb.TEXT[0])
        data = self.cfg.public()
        data['coordination']['offline'] = True
        self.cfg.save(data)
        self.assertEqual(self.cfg.runtime('agent')['provider'], 'ollama')
        data = self.cfg.public()
        next(c for c in data['connections'] if c['provider']=='modelbest')['base_url']='https://example.org'
        with self.assertRaises(HTTPException):
            self.cfg.save(data)

    def test_manual_probe_gates_tool_inventory_and_key_rotation(self):
        reg = ToolRegistry(desktop_tools(lambda: ()))
        center = CapabilityRegistry(reg, reg)
        def names():
            return center.resolve(self.cfg.runtime('agent')).available
        self.assertEqual(names(), [])
        app = FastAPI()
        app.include_router(settings_router(self.cfg, self.root, lambda: None))
        with TestClient(app) as client, patch.object(mb, 'probe', AsyncMock(return_value=True)) as verify:
            path='/api/settings/modelbest/probe'
            payload = dict(model=mb.VISION[0], revision=self.cfg.value['revision'])
            self.assertEqual(client.post(path,json=payload).status_code,403)
            verify.assert_not_called()
            self.assertTrue(client.post(path,headers={'X-Castorice-Settings':'1'},json=payload).json()['tools_verified'])
            self.assertIn('launch_app', names())
            data=self.cfg.public()
            next(c for c in data['connections'] if c['provider']=='modelbest')['api_key']='other-key'
            self.cfg.save(data)
            self.assertEqual(names(), [])

    async def test_probe_validates_structured_calls(self):
        for args,expected in [('{"value":37}',True),('{"wrong":37}',False)]:
            result = dict(choices=[dict(message=dict(tool_calls=[tool(0,'check_sample',args)]),finish_reason='tool_calls')])
            ok = await mb.probe(self.cfg.runtime('agent'), transport=httpx.MockTransport(lambda r:httpx.Response(200,json=result)))
            self.assertEqual(ok,expected)

    async def test_parallel_stream_and_result_order(self):
        requests=[]
        def reply(req):
            self.assertEqual(str(req.url),mb.BASE+'/chat/completions')
            self.assertEqual(req.headers['Authorization'],'Bearer sample')
            requests.append(json.loads(req.content))
            if len(requests)==1:
                return sse(event(dict(reasoning_content='sample plan')),
                           event(dict(tool_calls=[tool(1,'lookup_order','{"order_id":"B"}'),tool(0,'lookup_order','{"order_')])),
                           event(dict(tool_calls=[dict(index=0,function=dict(arguments='id":"A"}'))]),'tool_calls'),
                           dict(choices=[],usage=dict(prompt_tokens=12,completion_tokens=9)))
            return sse(event(dict(content='all done'),'stop'),dict(choices=[],usage=dict(prompt_tokens=6,completion_tokens=3)))
        async def handler(context,args):
            return {'received':args.order_id}
        async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
            model = ModelBestChatModel(mb.TEXT[0],api_key='sample',verified=True,http_client=client)
            turn=Turn(model,'sample',tools=[order_tool(handler)],cloud_results=True,cloud_guard=lambda:True,
                      cloud_destination=mb.TEXT[0]+' · api.modelbest.cn')
            approvals=[]
            def approve(e):
                if e.type=='approval.required':
                    approvals.append(e)
                    turn.decide(e.approval_id, True)
            events=await collect(turn,approve)
        self.assertEqual(events[-1].status,'completed',events)
        self.assertEqual(len(approvals),2)
        self.assertTrue(all('api.modelbest.cn' in a.arguments_summary for a in approvals))
        self.assertEqual(len(requests),2)
        self.assertEqual(requests[0]['tools'][0]['function']['name'],'lookup_order')
        self.assertNotIn('enable_thinking', requests[0])
        second = requests[1]['messages']
        self.assertEqual([m['tool_call_id'] for m in second if m['role']=='tool'],['id0','id1'])
        self.assertEqual(next(m for m in second if m.get('tool_calls'))['reasoning_content'],'sample plan')
        self.assertEqual(of(events,'usage')[-1].input_tokens,18)

    async def test_partial_tool_request_is_never_executed(self):
        handler=AsyncMock()
        def reply(req):
            return sse(event(dict(tool_calls=[tool(0,'lookup_order','{"order_id":"x"}')]),'tool_calls'),complete=False)
        async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
            model=ModelBestChatModel(mb.VISION[0],api_key='sample',verified=True,http_client=client)
            events=await collect(Turn(model,'test',tools=[order_tool(handler)]))
        self.assertEqual(events[-1].status,'failed')
        handler.assert_not_awaited()

    async def test_visual_input_and_no_retry_or_cross_provider_on_limit(self):
        sent=[]
        def reply(req):
            sent.append(json.loads(req.content))
            return httpx.Response(429,json={'error':'untrusted'})
        async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
            model=ModelBestChatModel(mb.VISION[0],api_key='sample',http_client=client)
            events=await collect(Turn(model,'sample',images=[(b'example','image/png')]))
        self.assertEqual(len(sent),1)
        self.assertIn('data:image/png;base64,',json.dumps(sent))
        self.assertEqual(of(events,'error')[0].code,'rate_limited')


class KeyResolutionTests(unittest.TestCase):
    @unittest.skipUnless(os.name == 'nt', 'Windows user variables')
    def test_registry_precedes_stale_process_and_missing_registry_falls_back(self):
        import winreg
        with patch.dict(os.environ, MODEL_BEST='process-value'), patch('winreg.QueryValueEx') as get:
            get.return_value = (' updated-value ', winreg.REG_SZ)
            self.assertEqual(mb.user_key(), 'updated-value')
            self.assertEqual(get.call_args.args[1], 'MODEL_BEST')
            get.side_effect = FileNotFoundError()
            self.assertEqual(mb.user_key(), 'process-value')
