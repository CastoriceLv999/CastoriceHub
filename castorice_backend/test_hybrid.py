"""Adaptive selection, no-inference probes, approval boundaries and real HTTP with fake providers."""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import httpx
from fastapi import HTTPException
from pydantic_ai.exceptions import ModelHTTPError
from test_dashscope_responses import FakeDashScope

import isolated_data  # noqa: F401
import test_md_bridge as md
import test_host_pairing as hp
from agent import hybrid as h
from agent.desktop import desktop_tools
from agent.hybrid_model import ScheduledModel
from configuration import Configuration
from providers.modelbest import BASE, VISION
from test_agent_engine import answer, call
from test_coordination import LOCAL, QUESTION, PLAN
from test_host_protocol import stream

CLOUD = dict(provider='modelbest', base_url=BASE, api_key='test-only', model=VISION[0],
             tools_verified=True, mode='cloud', routing={}, offline=False)
RAW = dict(LOCAL, mode='hybrid', adaptive_cloud=CLOUD)
CPU = h.Device(4, 8192)
GPU = h.Device(12, 15000, 8192)
ABSENT = h.Sample(CPU)
SMALL = h.Sample(CPU, ('completion', 'tools'), '', 2048)
FAST = h.Sample(GPU, ('completion', 'tools', 'vision'), '', 7100, 6600)
AGENT = '/api/v1/agent'


class Selection(unittest.IsolatedAsyncioTestCase):
    def test_devices_privacy_and_complexity(self):
        for state, prompt, images, target, count in [
                (ABSENT, 'hi', False, 'cloud', 2),
                (ABSENT, '只用本地模型', False, 'unavailable', 0),
                (SMALL, 'hello', False, 'local', 1),
                (SMALL, QUESTION, False, 'cloud', 2),
                (SMALL, '全面分析所有发票', False, 'local', 1),
                (SMALL, 'look', True, 'cloud', 2),
                (FAST, QUESTION, False, 'local', 2),
                (h.Sample(h.Device(2, 900), ('completion',), ''), 'hi', False, 'cloud', 2)]:
            with self.subTest(prompt=prompt, target=target):
                route=h.choose(RAW, state, prompt=prompt, images=images)
                self.assertEqual(route['hybrid']['inference'], target)
                self.assertEqual(route['hybrid']['concurrency'], count)
        self.assertEqual(h.choose(RAW, h.Sample(CPU, ('completion',), ''), prompt='打开微信')['provider'], 'modelbest')
        self.assertEqual(h.choose(dict(RAW,adaptive_cloud=dict(CLOUD,api_key='')),ABSENT)['hybrid']['inference'],'unavailable')
        self.assertEqual(h.choose(dict(RAW,adaptive_cloud=dict(CLOUD,api_key='')),SMALL,prompt=QUESTION)['provider'],'ollama')

    async def test_health_single_flight_remote_addresses_never_probed(self):
        endpoints=[]
        def reply(r):
            endpoints.append(r.url.path)
            return httpx.Response(200,json={'models':[dict(name=LOCAL['model'],size=7100*h.MIB,size_vram=6600*h.MIB)]})
        inspect=AsyncMock(return_value=['completion','tools'])
        raw=dict(RAW)
        scheduler=h.Scheduler(lambda _:raw,inspect,lambda:GPU,httpx.MockTransport(reply))
        await asyncio.gather(*(scheduler.refresh() for _ in range(6)))
        inspect.assert_awaited_once()
        self.assertEqual(set(endpoints),{'/api/tags','/api/ps'})
        self.assertEqual(scheduler.resolve()['hybrid']['concurrency'],2)
        raw['base_url']='https://example.invalid'
        await scheduler.refresh()
        self.assertEqual(scheduler.resolve()['provider'],'modelbest')
        raw['offline']=True
        await scheduler.refresh()
        self.assertNotIn('hybrid',scheduler.resolve())
        inspect.assert_awaited_once()

    async def test_cancelled_waiter_and_backpressure(self):
        pool=h.Capacity()
        async def task():
            async with pool.slot():
                return 1
        async with pool.slot():
            queued=asyncio.create_task(task())
            await asyncio.sleep(0)
            self.assertFalse(queued.done())
            queued.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await queued
        self.assertEqual(pool.busy,0)
        self.assertEqual(await task(),1)

    async def test_cooldown_prevents_another_remote_attempt(self):
        pool=h.Capacity()
        model=ScheduledModel(FakeDashScope().model(), pool, lambda:True)
        called=[]
        with self.assertRaises(ModelHTTPError):
            async with model.admission():
                called.append(1)
                raise ModelHTTPError(429, 'example', 'limit')
        with self.assertRaises(ModelHTTPError):
            async with model.admission():
                called.append(2)
        self.assertEqual(called,[1])
        self.assertEqual(pool.busy,0)

    def test_existing_hybrid_profiles_keep_review(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg=Configuration(directory)
            data=cfg.public()
            data['coordination']['mode']='hybrid'
            cfg.save(data)
            self.assertTrue(h.adaptive(cfg.runtime('agent')))
            old=json.loads(cfg.path.read_text(encoding='utf-8'))
            del old['coordination']['hybrid_strategy']
            cfg.path.write_text(json.dumps(old),encoding='utf-8')
            legacy=Configuration(directory)
            self.assertFalse(h.adaptive(legacy.runtime('agent')))
            self.assertEqual(legacy.runtime('agent')['review']['provider'],'dashscope')


class HybridHTTP(unittest.TestCase):
    server=md.MDTests.server
    discover=hp.PairingTests.discover
    start=hp.PairingTests.start
    pair=hp.PairingTests.pair
    body=hp.PairingTests.body
    review=hp.PairingTests.review

    def setUp(self):
        md.MDTests.setUp(self)
        self.route=dict(RAW)
        self.inspect=AsyncMock(side_effect=HTTPException(502, 'Ollama unavailable'))
        self.routes=[]
        self.apps=Mock(return_value=[])
        self.enterContext(patch.object(md,'BUILTIN_TOOLS', [*md.BUILTIN_TOOLS,*desktop_tools(lambda:(),catalog=self.apps)]))
        real=md.agent_router
        def factory(route):
            self.routes.append(route['provider'])
            return self.fake.model()
        def router(*a,**kw):
            kw.update(model_factory=factory,inspect_local=self.inspect,device_probe=lambda:CPU,
                      health_transport=httpx.MockTransport(lambda r:httpx.Response(200,json={'models':[]})))
            return real(*a,**kw)
        self.enterContext(patch.object(md,'agent_router',router))

    def turn(self, prompt='hello', decisions=(), before=None, **extra):
        events=[]
        requests=[]
        with self.client.stream('POST',AGENT,json=dict(messages=[md.user(prompt)],**extra)) as response:
            for event in stream(response):
                events.append(event)
                if event['type']=='message.start':
                    message=event['message_id']
                if event['type']=='approval.required':
                    approved=len(requests)<len(decisions) and decisions[len(requests)]
                    if before:
                        before(event)
                    requests.append(event['tool'])
                    url=AGENT+'/'+message+'/approvals/'+event['approval_id']
                    self.client.post(url,json={'approved':approved}).raise_for_status()
        return events,requests

    def test_missing_ollama_decline_and_change_never_send(self):
        with self.server() as c:
            cap=c.get(AGENT+'/capabilities').raise_for_status().json()
            self.assertEqual(cap['execution']['inference'],'cloud')
            self.assertNotIn('test-only',json.dumps(cap))
            events,requests=self.turn()
            self.assertEqual(requests,['cloud_inference'],events)
            self.assertFalse(self.fake.requests)
            self.assertEqual(events[-1]['status'],'cancelled')
            def change(e):
                self.route['adaptive_cloud']=dict(CLOUD,api_key='other')
            events,_=self.turn(decisions=[True],before=change)
            self.assertFalse(self.fake.requests)
            self.assertEqual(events[-1]['status'],'cancelled')
            self.assertEqual(c.post(AGENT,json={'messages':[md.user('仅本机处理')]}).status_code,503)

    def test_no_gpu_cloud_lead_with_reviewed_desktop_operation(self):
        self.fake.responses=[call('app',dict(name='Demo'),'search_apps'),answer('done')]
        with self.server():
            events,requests=self.turn('查找应用 Demo',[True,True,True],tools=['search_apps'])
            self.assertEqual(requests,['cloud_inference','search_apps','cloud_export'],events)
            self.assertEqual(events[-1]['status'],'completed',events)
            self.apps.assert_called_once()
            self.assertEqual(self.routes,['modelbest'])
            self.assertEqual(len(self.fake.requests),2)

    def test_cloud_plans_parallel_text_workers(self):
        self.fake.responses=[answer(PLAN),answer('income'),answer('cost'),answer('verified'),answer('done')]
        with self.server():
            events,requests=self.turn(QUESTION,[True])
            self.assertEqual(requests,['cloud_inference'],events)
            workers=[e for e in events if e['type']=='step.start' and e['tool']=='subtask']
            self.assertEqual(len(workers),3,events)
            self.assertEqual({e['input']['location'] for e in workers},{'cloud'})
            self.assertEqual(events[-1]['status'],'completed',events)
            self.assertTrue(all(not req['body'].get('tools') for req in self.fake.requests[1:4]))

    def test_manual_text_team_and_privacy_override(self):
        self.fake.responses=[answer('A'),answer('B'),answer('done')]
        with self.server():
            events,requests=self.turn('Summarize A\nSummarize B',[True],team=True,tools=[])
            self.assertEqual(requests,['cloud_inference'])
            self.assertEqual(events[-1]['status'],'completed',events)
            self.assertEqual(len(self.fake.requests),3)
            self.assertTrue(all(not r['body'].get('tools') for r in self.fake.requests))

    def test_cloud_chat_compatibility_cannot_skip_consent(self):
        with self.server() as client:
            _,auth=self.pair('demo')
            response=client.post('/api/v1/chat/completions',headers=auth,
                                 json={'model':'castorice-chat','messages':[md.user('Hello')]})
            self.assertEqual(response.status_code,403)
            self.assertFalse(self.fake.requests)

    def test_modelbest_cannot_grant_paid_bailian_video(self):
        with self.server() as client:
            _, auth = self.pair('demo','generate_video')
            caps = client.get(md.CAPS,headers=auth).raise_for_status().json()
            self.assertNotIn('generate_video', caps['tools'])
            body = dict(self.body(auth),tools=['generate_video'])
            self.assertEqual(client.post(md.TURNS,headers=auth,json=body).status_code,403)
            self.assertFalse(self.fake.requests)

    def test_local_simple_and_no_provider(self):
        self.inspect.side_effect=None
        self.inspect.return_value=['completion','tools']
        self.fake.responses=[answer('ok')]
        with self.server() as client:
            events,requests=self.turn(tools=[])
            self.assertEqual(self.routes,['ollama'])
            self.assertEqual(events[-1]['status'],'completed',events)
            self.assertFalse(requests)
            self.inspect.side_effect=HTTPException(502,'down')
            self.route['adaptive_cloud']=dict(CLOUD,api_key='')
            self.assertEqual(client.get(AGENT+'/capabilities?refresh=true').json()['execution']['inference'],'unavailable')
            self.assertEqual(client.post(AGENT,json=dict(messages=[md.user('Hello')])).status_code,503)

    def test_inline_cloud_decision(self):
        from agent.native_reviews import NativeReviews
        from agent.service import Service
        import threading
        window=Mock()
        window.current.return_value=True
        service=Service()
        legacy=Mock()
        reviewer=service.native_reviews=NativeReviews(self.path.parent,lambda *args:window,legacy)
        reviewer.same_peer=AsyncMock(return_value=True)
        ready=threading.Event()
        def render(slot):
            self.assertFalse(slot.remember)
            self.assertIn('api.modelbest.cn',slot.cloud[1])
            self.assertIn('hello',slot.cloud[2].lower())
            if not ready.wait(4):
                return None
            epoch,_=slot.snapshot()
            slot.report(epoch,'visible',slot.height)
            self.assertFalse(slot.commit(epoch,('always',None)))
            self.assertTrue(slot.commit(epoch,(self.decision,None)))
            return slot.committed
        reviewer.render_chat=render
        with patch('agent.md_bridge.Service',return_value=service),self.server() as client:
            _,auth=self.pair('demo')
            for decision in ('deny','once','session','reuse','reuse-history','new-login','history'):
                expected=decision not in ('reuse','reuse-history')
                ready.clear()
                self.decision=decision if decision in ('once','session') else 'deny'
                self.fake.requests.clear()
                self.fake.responses=[answer('reply')]
                body=dict(self.body(auth),review_surface='chat',inline_review=True,owner_window=312,
                          login_id=('b' if decision=='new-login' else 'a')*32,history_rounds=49,history_budget=32768 if decision=='history' else 16384,
                          messages=([md.user('first'),{'role':'assistant','content':'ok'}] if decision in ('history','reuse-history') else [])+[md.user('hello')])
                shown=0
                with client.stream('POST',md.TURNS,headers=auth,json=body) as response:
                    response.raise_for_status()
                    for e in stream(response):
                        self.assertNotEqual(e['type'],'approval.required')
                        if e.get('review_at')!='hub':
                            continue
                        self.assertEqual(e.get('review_surface'),'chat')
                        self.assertEqual(e['review_kind'],'cloud_inference')
                        self.assertNotIn('approval_id',e)
                        self.assertNotIn('hello',str(e))
                        self.assertFalse(self.fake.requests)
                        url=hp.ROOT+'/turns/'+body['request_id']+'/reviews/'+e['review_ref']+'/layout'
                        rect=dict(x=1,y=1,width=400,height=350)
                        frame=dict(seq=1,step_id=e['step_id'],visible=True,slot=rect,viewport=rect)
                        client.post(url,headers=auth,json=frame).raise_for_status()
                        shown+=1
                        ready.set()
                self.assertEqual(shown,int(expected),decision)
                self.assertEqual(len(self.fake.requests),int(decision in ('once','session','reuse','reuse-history')),decision)
                legacy.assert_not_called()

    def test_paired_client_must_wait_for_hub_before_cloud(self):
        self.fake.responses=[answer('hello')]
        with self.server() as client:
            _,auth=self.pair('demo')
            body=self.body(auth)
            with client.stream('POST',md.TURNS,headers=auth,json=body) as response:
                events=stream(response)
                seen=[]
                for event in events:
                    self.assertNotEqual(event['type'],'approval.required')
                    if event.get('review_at')=='hub':
                        self.assertFalse(self.fake.requests)
                        row,=client.get(hp.CLIENTS+'/reviews',headers=self.ui).json()['reviews']
                        seen.append(row['tool'])
                        url=hp.CLIENTS+'/reviews/'+body['request_id']+'/'+row['approval_id']
                        client.post(url,headers=self.ui,json=dict(approved=True)).raise_for_status()
            self.assertEqual(seen,['cloud_inference'])
            self.assertEqual(len(self.fake.requests),1)
            self.assertEqual(client.post(md.TURNS,headers=auth,json=body).status_code,409)
