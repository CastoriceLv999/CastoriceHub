"""Offline regression for visible browsing. No external servers or saved user profiles."""
import asyncio
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import isolated_data  # noqa: F401
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent.browser_intent import automation, candidates, goal, search_phrase
from agent.browser_network import public_ipv4
from agent.browser_session import MEDIA, PAGE, result
from agent.engine import Turn
from agent.mcp_bridge import BridgeError, MCPHub
from agent.mcp_tools import mcp_tools
from agent.tools import ToolRegistry
from settings_api import settings_router
from test_agent_engine import collect, of
from test_coordination import LOCAL
from test_dashscope_responses import FakeDashScope
import test_md_bridge as md
from test_mcp_bridge import FakeServer

PROMPT = '帮我搜索并播放大侦探11季第六案'
URL = 'https://www.mgtv.com/b/123/456.html'
TITLE = '大侦探第十一季 06案：测试节目（上）'
ROWS = [dict(title=TITLE.replace('上','下'), url=URL.replace('456','457')),dict(title=TITLE, url=URL)]


class Matching(unittest.TestCase):
    def test_identity(self):
        g = automation(PROMPT)
        self.assertEqual(g.action, 'watch')
        self.assertIn('第十一季 "06案"', search_phrase(g))
        wrong = [dict(title=t, url=URL) for t in ('大侦探第11季第六集','大侦探第1季第六案','大侦探第11季第16案',
                                                    TITLE+'预告',TITLE+'互动篇', TITLE+'解说')]
        wrong += [dict(title=TITLE,url=u) for u in ('https://www.bing.com/search?q=test',
                  'https://www.mgtv.com/h/123.html','https://x.example/so/q_test','http://example.com')]
        self.assertEqual(candidates(g.query,wrong),[])
        self.assertEqual(candidates(g.query,ROWS+[dict(ROWS[0],url=ROWS[0]['url']+'?cpid=5')]),ROWS[::-1])
        self.assertEqual(candidates(g.query+'下',ROWS),[ROWS[0]])
        self.assertTrue(candidates('庆余年第二季第十二集',[dict(title='庆余年2季12集',url='https://v.qq.com/v')]))

    def test_command_boundaries(self):
        for p in ['如何播放大侦探？','不要播放大侦探','播放本地电影','帮我搜索并播放B站原神','播放 https://localhost/',
                  '搜索普通资料','打开 https://example.org/','播放音乐','不要联网，播放第六案','按下 Alt+F4']:
            self.assertIsNone(automation(p), p)
        self.assertEqual(goal('在 https://example.org/ 搜索机器人').action,'type')
        self.assertEqual(goal('在 https://example.org/ 按下 PageDown').action,'key')
        self.assertIsNone(goal('在 https://example.org/ 按下 Ctrl+L'))

    def test_evaluation_rejects_wrong_location(self):
        for text in ('### Error', '### Result\n{"url":"file:///x"}','### Result\n{"url":"https://localhost/"}'):
            with self.assertRaises(BridgeError):
                result(text)


class WindowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.hub = MCPHub(self.root, lambda _: True)
        self.hub.servers['playwright'] = FakeServer('playwright')
        self.tool = ToolRegistry(mcp_tools(self.hub)).get('mcp_browser')
        self.window = self.hub.visible
        self.calls = []
        self.cards = []
        self.rows = ROWS
        self.model = FakeDashScope()
        self.enterContext(patch('agent.browser_control.asyncio.sleep',new=AsyncMock()))

    async def rpc(self,server,allowed,method,**kwargs):
        self.assertTrue(allowed())
        self.calls.append((method,kwargs))
        if method == 'browser_navigate':
            self.url=kwargs['url']
            return ''
        if method == 'browser_snapshot':
            return '- searchbox "Search" [ref=e1]\n- button "更多" [ref=e2]'
        if method != 'browser_evaluate':
            return ''
        data = dict(url=self.url)
        if kwargs['function']==PAGE:
            data.update(title=TITLE,links=self.rows)
        else:
            self.assertIn(kwargs['function'], MEDIA.values())
            data['state']='playing'
        return '### Result\n'+json.dumps(data)+'\n### Ran Playwright code'

    async def run_task(self, prompt=PROMPT, deny=0):
        turn = Turn(self.model.model(),prompt,tools=[self.tool])
        def decide(event):
            if event.type=='approval.required':
                self.cards.append(event)
                turn.decide(event.approval_id, len(self.cards)!=deny, target_index=0 if event.targets else None)
        with patch.object(self.window,'rpc',self.rpc):
            events = await collect(turn,decide)
        self.assertFalse(self.model.requests)
        return events

    async def test_select_once_and_keep_browser_out_of_model(self):
        events = await self.run_task()
        self.assertEqual(len(self.cards),2,events)
        self.assertEqual(len(self.cards[-1].targets),2)
        self.assertEqual(self.url,URL)
        self.assertIn('正在播放',of(events,'text.delta')[-1].text)
        self.assertEqual(sum(kw.get('function')==MEDIA['play'] for _,kw in self.calls),1)

    async def test_refusal_and_missing_match(self):
        events=await self.run_task(deny=2)
        self.assertEqual(of(events,'step.end')[-1].status,'declined')
        self.assertEqual(sum(m=='browser_navigate' for m,_ in self.calls),1)
        self.rows=[]
        events=await self.run_task()
        self.assertIn('未点击',of(events,'text.delta')[-1].text)
        self.assertFalse(any(kw.get('function')==MEDIA['play'] for _,kw in self.calls))

    async def test_type_key_and_exact_button(self):
        for query,expected in [('搜索机器人','browser_type'),('点击更多','browser_click'),('按下 PageDown','browser_press_key')]:
            await self.run_task('在 https://example.org/ '+query)
            self.assertEqual(self.calls[-1][0],expected)
        await self.run_task('在 https://example.org/ 点击不匹配')
        self.assertFalse(self.calls[-1][0]=='browser_click')

    async def test_no_arbitrary_script_or_private_address(self):
        with self.assertRaises(BridgeError):
            await self.window.rpc(None,lambda:True,'browser_evaluate',function='() => 1')
        for ip in ['127.0.0.1','192.168.1.1','169.254.169.254','0.0.0.0','224.1.1.1']:
            with patch.object(asyncio.get_running_loop(),'getaddrinfo',AsyncMock(return_value=[(0,0,0,'',(ip,443))])):
                with self.assertRaises(BridgeError):
                    await public_ipv4('example.com')

    async def test_profile_management_boundaries(self):
        w=self.window
        w.root.mkdir()
        with self.assertRaises(BridgeError):
            await w.clear()
        (w.root/'.owned').touch()
        keep=self.root/'personal'
        keep.touch()
        app=FastAPI()
        app.include_router(settings_router(None,None,None,mcp_hub=self.hub))
        path='/api/settings/mcp/playwright/profile'
        body={'action':'clear','confirm':'clear-hub-profile'}
        headers={'X-Castorice-Settings':'1'}
        with TestClient(app) as client:
            self.assertEqual(client.post(path,json=body).status_code,403)
            self.assertEqual(client.post(path,json=body,headers=dict(headers,Origin='https://example.org')).status_code,403)
            self.assertEqual(client.post(path,json={'action':'clear'},headers=headers).status_code,400)
            self.assertTrue(w.root.is_dir())
            self.assertEqual(client.post(path,json=body,headers=headers).status_code,200)
        self.assertTrue(keep.is_file())
        self.assertFalse(w.root.exists())


class ApiTests(unittest.TestCase):
    server=md.MDTests.server

    def test_official_upload_reaches_only_reviewed_mcp_destination(self):
        from test_bilibili import VIDEO
        from agent.public_web import public_tools
        md.MDTests.setUp(self)
        self.route=dict(LOCAL, routing={'enabled':True,'mcp':True}, offline=False)
        hub=MCPHub(self.path.parent,lambda _:True)
        hub.servers['playwright']=FakeServer('playwright')
        tools=(*public_tools(), *mcp_tools(hub))
        with patch.object(md,'BUILTIN_TOOLS',tools), patch('agent.bilibili.lookup',return_value=VIDEO), self.server() as client:
            path='/api/v1/agent'
            question='帮我搜索并播放B站原神官方最新视频'
            with client.stream('POST',path,json={'messages':[md.user(question)]}) as resp:
                events=md.events(resp.raise_for_status())
                start=next(events)
                prompts=[]
                for event in events:
                    if event.type=='approval.required':
                        prompts.append(event.tool)
                        if event.tool=='mcp_browser':
                            self.assertIn(VIDEO.url,event.arguments_summary)
                            self.assertIn(str(VIDEO.mid),event.arguments_summary)
                        client.post(f'{path}/{start.message_id}/approvals/{event.approval_id}',
                                    json={'approved':event.tool=='web_search'}).raise_for_status()
                self.assertEqual(prompts,['web_search','mcp_browser'])
        self.assertFalse(hub.visible.active)
        self.assertFalse(self.fake.requests)

    def test_original_prompt_routes_without_any_url(self):
        md.MDTests.setUp(self)
        self.route=dict(LOCAL, routing={'enabled':True,'mcp':True},offline=False)
        hub=MCPHub(self.path.parent, lambda _:True)
        hub.servers['playwright']=FakeServer('playwright')
        with patch.object(md,'BUILTIN_TOOLS',mcp_tools(hub)), self.server() as client:
            path='/api/v1/agent'
            with client.stream('POST',path,json={'messages':[md.user(PROMPT)]}) as resp:
                events=md.events(resp.raise_for_status())
                start=next(events)
                card=next(e for e in events if e.type=='approval.required')
                self.assertEqual(card.tool,'mcp_browser')
                self.assertIn('06案',card.arguments_summary)
                client.post(f'{path}/{start.message_id}/approvals/{card.approval_id}',json={'approved':False}).raise_for_status()
                self.assertEqual(list(events)[-1].status,'completed')
        self.assertFalse(hub.visible.active)
        self.assertFalse(self.fake.requests)
