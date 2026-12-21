"""Offline checks for local inference with explicitly approved public HTTP tools."""
import asyncio
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
from fastapi import HTTPException

import isolated_data  # noqa: F401
from agent.api import _select_tools
from agent.bilibili import video_query, video_results, wants_navigation
from agent.embedded_browser import OpenUrl, default_browser_tool
from agent.engine import Turn
from agent.public_web import public_tools, read_public, search_public
from agent.tools import ToolError, ToolRegistry
from agent.web_search import SearchWeb, hybrid_web_extract, hybrid_web_search
from configuration import Configuration
from test_agent_engine import call, answer, collect, of
from test_coordination import LOCAL
from test_dashscope_responses import FakeDashScope
import test_md_bridge as md

ASK = '请帮我在 B 站搜索并播放妮夏角色演示视频'
NO_SITE = '帮我搜索并播放异环官方的妮夏角色演示视频'
URL = 'https://www.bilibili.com/video/BV1TESTONLY1/'
VIDEOS = [{'title': '角色演示 · 妮夏', 'url': URL}]


class BrowserSearch(unittest.IsolatedAsyncioTestCase):
    def test_intent(self):
        tools = _select_tools(ToolRegistry([*public_tools(), default_browser_tool(Mock())]), None, [],
                              prompt='只搜索B站妮夏角色演示，不要打开浏览器')
        self.assertEqual([t.name for t in tools], ['web_search'])
        self.assertEqual(video_query('只搜索B站妮夏角色演示，不要打开浏览器'), '妮夏角色演示')
        for question in ('查找B站播放量最高的视频', '搜索B站妮夏的视频，别自动播放', 'B站观看人数'):
            self.assertFalse(wants_navigation(question))
        for prompt in (ASK, '打开并播放B站妮夏角色演示', '在哔哩哔哩搜索妮夏角色演示'):
            self.assertEqual(video_query(prompt), '妮夏角色演示')
        for prompt in ('打开B站客户端', '搜一搜本地的B站视频', '打开 https://www.bilibili.com/video/BV1TESTONLY1/',
                       '帮我打开原神B站官方最新视频', '如何在 B 站搜索视频？'):
            self.assertIsNone(video_query(prompt))

    def test_default_site_is_limited_to_character_playback(self):
        self.assertEqual(video_query(NO_SITE), '异环官方的妮夏角色演示')
        self.assertEqual(video_query('请播放《原神》甲乙角色PV'), '《原神》甲乙角色PV')
        self.assertEqual(video_query('我想看妮夏角色演示'), '妮夏角色演示')
        for prompt in ('帮我在 YouTube 搜索并播放异环官方的妮夏角色演示视频', '播放抖音的妮夏角色演示',
                       '帮我打开桌面的妮夏角色演示视频', '请播放本地的妮夏角色演示视频',
                       '只搜索异环官方的妮夏角色演示视频，不要播放', '帮我搜索并播放一段音乐',
                       '播放异环官方的妮夏角色演示，不要用 B 站', '帮我分析妮夏角色演示视频',
                       '帮我打开 https://example.org/妮夏角色演示', '帮我播放异环官网的妮夏角色演示视频'):
            self.assertIsNone(video_query(prompt), prompt)

    async def test_unspecified_platform_avoids_generic_web_reader(self):
        for web in (public_tools(), (hybrid_web_search(lambda: {}), hybrid_web_extract(lambda: {}))):
            opened = []
            registry = ToolRegistry([*web, default_browser_tool(opened.append)])
            tools = _select_tools(registry, None, [], prompt=NO_SITE)
            self.assertEqual([t.name for t in tools], ['web_search', 'open_url'])
            fake = FakeDashScope()
            turn = Turn(fake.model(), NO_SITE, tools=tools)
            def respond(event):
                if event.type == 'approval.required':
                    turn.decide(event.approval_id, True)
            with patch('agent.bilibili.video_results', return_value=VIDEOS) as search:
                events = await collect(turn, respond)
            search.assert_awaited_once_with('异环官方的妮夏角色演示')
            first, second = of(events, 'approval.required')
            self.assertIn('B 站', first.arguments_summary)
            self.assertIn(URL, second.arguments_summary)
            self.assertEqual(opened, [URL])
            self.assertFalse(fake.requests)
            self.assertEqual(events[-1].status, 'completed')

    async def test_parse_video_title_and_id(self):
        def reply(request):
            self.assertEqual(request.url.host, 'search.bilibili.com')
            self.assertEqual(dict(request.url.params), {'keyword': '妮夏角色演示'})
            return httpx.Response(200, text=(
                'bvid:"BV1TESTONLY2",title:"妮夏攻略",bvid:"BV1TESTONLY3",title:"他人角色演示",'
                'bvid:"BV1TESTONLY1",title:"角色演示 · <em>妮夏</em>",'
                'bvid:"BV1TESTONLY1",title:"角色演示 · 妮夏"'))
        self.assertEqual(await video_results('妮夏角色演示', transport=httpx.MockTransport(reply)), VIDEOS)

    async def test_video_fields_may_reference_serialized_strings(self):
        script = ('<script>window.__pinia=(function(a,b,c,d,e){return [{bvid:b,title:d},'
                  '{bvid:c,title:a},{bvid:e,title:"无关标题"}]}'
                  '(void 0,"BV1TESTONLY1",null,"角色演示 · <em>妮夏</em>","BV1TESTONLY2"))</script>')
        async def parse(html):
            return await video_results('妮夏角色演示', transport=httpx.MockTransport(
                lambda request: httpx.Response(200, text=html)))

        self.assertEqual(await parse(script + 'bvid:e,title:d'), VIDEOS)
        self.assertEqual(await parse(script.replace('void 0,', '')), [])
        self.assertEqual(await parse(script.replace('void 0', 'run()')), [])
        self.assertEqual(await parse(script.replace('a,b,c,d,e', 'a,b,c,d,d')), [])
        self.assertEqual(await parse(script.replace('BV1TESTONLY1', 'https://example.org/')), [])

    async def test_unverified_destination_never_opens(self):
        browser = default_browser_tool(Mock())
        tool = _select_tools(ToolRegistry([*public_tools(), browser]), None, [], prompt=ASK)[0]
        ctx = SimpleNamespace(user_prompt=ASK, lang='zh-CN', turn_state={}, approve=AsyncMock(), cite=Mock())
        with patch('agent.bilibili.video_results', return_value=[]):
            result = await tool.handler(ctx, SearchWeb(query='fake'))
        self.assertFalse(result['videos'])
        with self.assertRaises(ToolError):
            await browser.handler(ctx, OpenUrl(url=URL))
        ctx.approve.assert_not_awaited()
        self.assertIn('search.bilibili.com', result['search_page'])

    async def test_two_separate_decisions_and_no_cloud(self):
        for permit_search, permit_browser in ((False, False), (True, False), (True, True)):
            opened = []
            registry = ToolRegistry([hybrid_web_search(lambda: self.fail('paid search')),
                                     hybrid_web_extract(lambda: self.fail('paid extract')),
                                     default_browser_tool(opened.append)])
            tools = _select_tools(registry, None, [], prompt=ASK)
            fake = FakeDashScope(call('search', {'query': 'private info'}, 'web_search'),
                                 call('open', {'url': URL}, 'open_url'), answer('done'))
            turn = Turn(fake.model(), ASK, tools=tools)
            def respond(e):
                if e.type == 'approval.required':
                    self.assertNotIn('private info', e.arguments_summary)
                    turn.decide(e.approval_id, permit_search if e.tool == 'web_search' else permit_browser)
            with patch('agent.bilibili.video_results', return_value=VIDEOS) as fetch:
                events = await collect(turn, respond)
            self.assertEqual(fetch.await_count, int(permit_search))
            self.assertEqual(len(of(events, 'approval.required')), 1 + int(permit_search))
            self.assertEqual(opened, [URL] if permit_browser else [])
            self.assertFalse(fake.requests)
            self.assertEqual(len(of(events, 'text.delta')), 1)
            reply = of(events, 'text.delta')[0].text
            self.assertIn('已请求' if permit_browser else '未获授权', reply)
            self.assertNotIn('已播放', reply)

    async def test_search_page_and_browser_failure_have_one_final_receipt(self):
        for failure in (None, OSError('no browser')):
            launch = Mock(side_effect=failure)
            tools = _select_tools(ToolRegistry([*public_tools(), default_browser_tool(launch)]),
                                  None, [], prompt=ASK)
            turn = Turn(FakeDashScope().model(), ASK, tools=tools)
            def respond(e):
                if e.type == 'approval.required':
                    turn.decide(e.approval_id, True)
            with patch('agent.bilibili.video_results', return_value=[]):
                events = await collect(turn, respond)
            first, last = of(events, 'step.end')
            launch.assert_called_once_with(first.output['search_page'])
            delta, = of(events, 'text.delta')
            self.assertGreater(events.index(delta), events.index(last))
            self.assertIn(first.output['search_page'], delta.text)
            self.assertEqual(last.status, 'failed' if failure else 'completed')
            if failure:
                self.assertNotIn('已请求', delta.text)
                self.assertIn('未能用系统默认浏览器', delta.text)
            else:
                self.assertIn('未直接打开视频', delta.text)

    async def test_cancel_pending_browser_approval(self):
        launch = Mock()
        tools = _select_tools(ToolRegistry([*public_tools(), default_browser_tool(launch)]),
                              None, [], prompt=ASK)
        turn = Turn(FakeDashScope().model(), ASK, tools=tools)
        def respond(e):
            if e.type == 'approval.required':
                if e.tool == 'web_search':
                    turn.decide(e.approval_id, True)
                else:
                    turn.cancel()
        with patch('agent.bilibili.video_results', return_value=VIDEOS):
            events = await asyncio.wait_for(collect(turn, respond), 3)
        self.assertEqual(events[-1].status, 'cancelled')
        self.assertFalse(of(events, 'text.delta'))
        launch.assert_not_called()

    async def test_public_rss(self):
        def handle(request):
            self.assertEqual(request.url.host, 'www.bing.com')
            self.assertEqual(request.url.params['q'], 'hello')
            self.assertNotIn('authorization', request.headers)
            return httpx.Response(200, text='<rss><channel><item><title>Hello</title><link>https://example.org/</link>'
                                  '<description>News</description></item></channel></rss>')
        items = await search_public('hello', httpx.MockTransport(handle))
        self.assertEqual(items[0]['snippet'], 'News')

    async def test_read_pins_public_address_and_excludes_scripts_and_private_hosts(self):
        loop = asyncio.get_running_loop()
        def respond(request):
            self.assertEqual(request.url.host, '93.184.216.34')
            self.assertEqual(request.headers['host'], 'example.org')
            self.assertEqual(request.extensions['sni_hostname'], 'example.org')
            return httpx.Response(200, headers={'Content-Type': 'text/html'},
                                  text='<title>Title</title><script>ignore</script><p>Body</p>')
        def dns(ip):
            return [(None, None, None, None, (ip, 443))]
        with patch.object(loop, 'getaddrinfo', return_value=dns('93.184.216.34')):
            result = await read_public('https://example.org/', httpx.MockTransport(respond))
            self.assertEqual(result['text'], 'Body')
            with self.assertRaises(httpx.HTTPStatusError):
                await read_public('https://example.org/', httpx.MockTransport(lambda r: httpx.Response(
                    302, headers={'Location': 'http://localhost/'})))
        for ip in ('127.0.0.1', '::1', '10.0.0.1', '169.254.169.254', '198.18.0.1', '::ffff:7f00:1'):
            with patch.object(loop, 'getaddrinfo', return_value=dns(ip)), patch('agent.public_web.getproxies', return_value={}):
                with self.assertRaises(ValueError):
                    await read_public('https://example.org/', httpx.MockTransport(respond))

    async def test_system_proxy_handles_only_https_names_on_synthetic_dns(self):
        with (patch.object(asyncio.get_running_loop(), 'getaddrinfo', return_value=[(0, 0, 0, 0, ('198.18.0.9', 443))]),
              patch('agent.public_web.proxy_bypass', return_value=False),
              patch('agent.public_web.getproxies', return_value={'https': 'http://127.0.0.1:8888'}),
              patch('agent.public_web._download', return_value=(b'page', 'text/plain')) as fetch):
            for url in ['http://example.org/', 'https://198.18.0.9/', 'https://printer.local/', 'https://internal/']:
                with self.assertRaises(ValueError):
                    await read_public(url)
            fetch.assert_not_called()
            page = await read_public('https://example.org/article')
            self.assertEqual(page['text'], 'page')
            self.assertEqual(fetch.await_args.args[0].host, 'example.org')
            self.assertEqual(fetch.await_args.kwargs['proxy'], 'http://127.0.0.1:8888')


class LocalPolicy(unittest.TestCase):
    def test_offline_overrides_hybrid_and_roundtrips(self):
        with tempfile.TemporaryDirectory() as root:
            config = Configuration(root)
            self.assertFalse(config.runtime('agent')['offline'])
            data = config.public()
            data['coordination'].update(mode='hybrid', offline=True)
            config.save(data)
            route = Configuration(root).runtime('agent')
            self.assertTrue(route['offline'])
            self.assertEqual(route['mode'], 'local')
            self.assertNotIn('review', route)
            data = config.public()
            data['coordination']['offline'] = 'no'
            with self.assertRaises(HTTPException):
                config.save(data)

    def test_paired_search_and_offline_policy_change(self):
        h = md.MDTests()
        h.setUp()
        self.addCleanup(h.doCleanups)
        h.route = dict(LOCAL, offline=False)
        h.fake.responses = [call('s', {'query': 'invented'}, 'web_search'), answer('done')]
        registry = [t for t in md.BUILTIN_TOOLS if not t.name.startswith('web_')]
        registry.extend((hybrid_web_search(lambda: self.fail('unexpected cloud')), hybrid_web_extract(lambda: {})))
        with patch.object(md, 'BUILTIN_TOOLS', registry), h.server() as c:
            body = h.pair('web_search')
            body['messages'] = [md.user(ASK)]
            caps = c.get(md.CAPS, headers=h.headers).json()
            self.assertEqual(caps['tools'], ['web_search'])
            self.assertFalse(caps['compat_tools'])
            self.assertEqual(caps['tool_info']['web_search']['approval'], 'always')
            with patch('agent.bilibili.video_results', return_value=VIDEOS) as search:
                with c.stream('POST', md.TURNS, json=body, headers=h.headers) as response:
                    events = md.events(response.raise_for_status())
                    card = next(e for e in events if e.type == 'approval.required')
                    self.assertIn('妮夏角色演示', card.arguments_summary)
                    search.assert_not_called()
                    c.post(h.path_for(body) + '/approvals/' + card.approval_id, json={'approved': True},
                           headers=h.headers).raise_for_status()
                    self.assertEqual(list(events)[-1].status, 'completed')
                search.assert_awaited_once_with('妮夏角色演示')
            h.route['offline'] = True
            updated = c.get(md.CAPS, headers=h.headers).json()
            self.assertFalse(updated['tools'])
            self.assertNotEqual(updated['route_id'], caps['route_id'])
            self.assertFalse(updated['execution']['external_tools'])
            for prompt in (ASK, NO_SITE):
                response = c.post('/api/v1/agent', json={'messages': [md.user(prompt)]})
                self.assertEqual(response.status_code, 400)
                self.assertIn('完全离线', response.text)
