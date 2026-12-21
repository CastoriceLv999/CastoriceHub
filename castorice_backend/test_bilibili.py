"""Public account verification and browser binding. No real site, model or browser is used."""
import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx

from agent.api import _select_tools
from agent.bilibili import Upload, lookup, official_account, upload_search, video_results, video_search
from agent.embedded_browser import OpenUrl, default_browser_tool, embedded_browser_tool
from agent.engine import Turn
from agent.tools import ToolError, ToolRegistry
from agent.web_search import SearchWeb, hybrid_web_extract, hybrid_web_search
from test_agent_engine import answer, call, collect, of
from test_dashscope_responses import FakeDashScope

REQUEST = '帮我打开并播放B站原神官方账号的最新视频'
WRONG = 'https://www.bilibili.com/video/BV1J8U4z7E2Z/'
VIDEO = Upload('原神', 401742377, '测试投稿', 'BV1TESTONLY1', '2024-01-01 08:00')
USERS = ('<a href="//space.bilibili.com/261498098" title="梅绅士HT">原神官方账号最新视频</a>'
         '<a href="//space.bilibili.com/123" title="原神动画项目">原神动画项目</a>'
         '<a href="//space.bilibili.com.evil.test/1" title="原神">原神</a>'
         '<a href="//space.bilibili.com/401742377" title="原神">原神</a>')


def listing():
    return {
        'playlist': {'id': str(VIDEO.mid), 'type': 1}, 'mediaListInfo': {'mid': VIDEO.mid},
        'upInfo': {'mid': str(VIDEO.mid), 'name': VIDEO.name, 'Official': {'type': 1, 'title': '原神官方账号'}},
        'listError': {'trueCode': 0}, 'direction': False, 'playReverse': False, 'pn': 1, 'sortField': 1,
        'resourceList': [{'index': 0, 'bvid': VIDEO.bvid}, {'index': 1, 'bvid': 'BV1J8U4z7E2Z'}],
        'bvid': VIDEO.bvid, 'videoData': {
            'owner': {'mid': VIDEO.mid, 'name': VIDEO.name}, 'title': VIDEO.title, 'state': 0,
            'pubdate': 1704067200, 'bvid': VIDEO.bvid,
        },
    }


class AccountTests(unittest.IsolatedAsyncioTestCase):
    async def resolve(self, state, users=USERS):
        def respond(request):
            self.assertEqual(request.method, 'GET')
            if request.url.host == 'search.bilibili.com':
                self.assertEqual(request.url.path, '/zh-Hans/upuser')
                self.assertEqual(dict(request.url.params), {'keyword': '原神'})
                return httpx.Response(200, text=users)
            self.assertEqual(str(request.url), VIDEO.listing)
            return httpx.Response(200, text='<script>window.__INITIAL_STATE__=' + json.dumps(state) + ';</script>')
        return await lookup('原神', transport=httpx.MockTransport(respond))

    async def test_topic_matches_channel_and_detail_page(self):
        demo = {'bvid': 'BV1TESTONLY2', 'title': '《原神》角色实机战斗丨甲乙'}
        pv = {'bvid': 'BV1TESTONLY3', 'title': '《原神》甲乙角色PV丨故事'}
        data = listing()
        data['resourceList'].extend([pv, demo])
        owner = data['videoData']['owner'].copy()

        def reply(request):
            path = request.url.path
            if path.endswith('/upuser'):
                self.assertEqual(request.url.params['keyword'], VIDEO.name)
                return httpx.Response(200, text=USERS)
            if '/list/' in path:
                state = data
            elif path.endswith('/video'):
                return httpx.Response(200, text='bvid:"BV1TESTONLY4",title:"【原神】甲乙技能",'
                                      'bvid:"BV1TESTONLY5",title:"《原神》甲乙剪辑",'
                                      'bvid:"BV1TESTONLY2",title:"《原神》角色实机战斗丨甲乙"')
            else:
                target = next(t for t in (demo, pv) if path == f"/zh-Hans/video/{t['bvid']}/")
                state = {'videoData': {**target, 'owner': owner, 'state': 0}}
            return httpx.Response(200, text='window.__INITIAL_STATE__=' + json.dumps(state))

        transport = httpx.MockTransport(reply)
        for query in ('原神 甲乙 角色演示', '原神官方账号的甲乙角色演示', '《原神》官方的甲乙角色演示',
                      '甲乙角色演示', '原神甲乙角色演示'):
            result, = await video_results(query, transport=transport)
            self.assertEqual(result['title'], demo['title'])
            self.assertEqual(result['uid'], VIDEO.mid)
            self.assertTrue(result['url'].endswith('/BV1TESTONLY2/'))
        result, = await video_results('原神 甲乙 角色PV', transport=transport)
        self.assertEqual(result['title'], pv['title'])
        data['resourceList'].remove(demo)
        result, = await video_results('原神 甲乙 角色演示', transport=transport)
        self.assertEqual(result['title'], demo['title'])
        owner['mid'] += 1
        self.assertEqual(await video_results('原神官方的甲乙角色演示', transport=transport), [])
        self.assertEqual(await video_results('原神官方的甲乙角色PV', transport=transport), [])
        self.assertEqual(await video_results('原神官方的其他角色演示', transport=transport), [])

    async def test_public_account_and_latest_upload(self):
        self.assertEqual(await self.resolve(listing()), VIDEO)
        self.assertEqual(official_account(REQUEST), VIDEO.name)
        self.assertEqual(official_account('打开原神B站官方最新视频'), VIDEO.name)
        self.assertEqual(official_account('帮我打开并播放原神在B站官方账号发布的最新视频'), VIDEO.name)
        self.assertEqual(official_account('请帮我播放一下B站上原神官方账号的最新一期视频'), VIDEO.name)
        self.assertEqual(official_account('请帮我用 VS Code 打开哔哩哔哩《星空》官方的最新投稿'), '星空')
        self.assertEqual(official_account('测试账号官方在B站最新发布的视频是什么？'), '测试账号')
        for other in ('昨天原神的新闻', '打开B站原神的最新攻略', '不要打开原神B站官方最新视频',
                      '打开 https://www.bilibili.com/video/BV1TESTONLY1/', 'B站甲官方最新视频和乙官方最新视频'):
            self.assertIsNone(official_account(other), other)

    async def test_ambiguous_results_missing_evidence_and_inconsistent_owners(self):
        for users in ('', USERS + '<a href="//space.bilibili.com/444" title="原神">原神</a>'):
            with self.assertRaises(ValueError):
                await self.resolve(listing(), users)
        for path, wrong in (
            (('playlist', 'type'), 2), (('playlist', 'id'), '3'), (('mediaListInfo', 'mid'), 123),
            (('upInfo', 'Official', 'type'), 0), (('upInfo', 'Official', 'title'), ''),
            (('upInfo', 'name'), '原神动画项目'), (('videoData', 'owner', 'mid'), 261498098),
            (('videoData', 'owner', 'name'), '梅绅士HT'), (('videoData', 'pubdate'), 0),
            (('videoData', 'pubdate'), 9999999999), (('videoData', 'bvid'), 'BV1J8U4z7E2Z'),
            (('resourceList', 0, 'index'), 1), (('resourceList', 0, 'bvid'), 'BV1J8U4z7E2Z'),
            (('pn',), 2), (('sortField',), 2), (('playReverse',), True), (('direction',), True),
        ):
            state = listing()
            node = state
            for key in path[:-1]:
                node = node[key]
            node[path[-1]] = wrong
            with self.subTest(path=path), self.assertRaises(ValueError):
                await self.resolve(state)

    async def test_language_redirects_keep_publisher_list_and_video(self):
        state = listing()
        demo = {'title': '《原神》角色实机战斗丨甲乙', 'bvid': 'BV1TESTONLY2'}
        state['resourceList'].append(demo)
        paths = []

        def reply(request):
            path = request.url.path
            paths.append(path)
            if path.startswith('/zh-Hans/'):
                return httpx.Response(302, headers={'Location': request.url.raw_path.decode()[8:]})
            if path == '/upuser':
                self.assertEqual(dict(request.url.params), {'keyword': '原神'})
                return httpx.Response(200, text=USERS)
            body = state if path.startswith('/list/') else {
                'videoData': {**state['videoData'], **demo}}
            return httpx.Response(200, text='window.__INITIAL_STATE__=' + json.dumps(body))

        video, = await video_results('原神官方的甲乙角色演示', transport=httpx.MockTransport(reply))
        self.assertEqual(video['title'], demo['title'])
        self.assertEqual(paths, [p for tail in ('/upuser', '/list/401742377', '/video/BV1TESTONLY2/')
                                 for p in ('/zh-Hans' + tail, tail)])

    async def test_keyword_redirect_preserves_spaces(self):
        def reply(request):
            if request.url.path.startswith('/zh-Hans/'):
                return httpx.Response(302, headers={'Location': 'https://search.bilibili.com/video?keyword=A%20B'})
            self.assertEqual(request.url.params.multi_items(), [('keyword', 'A B')])
            return httpx.Response(200, text='bvid:"BV1TESTONLY1",title:"A B"')
        video, = await video_results('A B', transport=httpx.MockTransport(reply))
        self.assertEqual(video['title'], 'A B')

    async def test_redirect_cannot_change_query_origin_or_resource(self):
        for destination in ('https://example.org/upuser?keyword=abc', '//localhost/upuser?keyword=abc',
                            'http://search.bilibili.com/upuser?keyword=abc', '/upuser?keyword=abc&extra=1',
                            '/upuser?keyword=xyz', '/upuser?keyword=abc&keyword=xyz', '/video?keyword=abc',
                            '/upuser', '/zh-Hans/upuser?keyword=abc'):
            respond = Mock(return_value=httpx.Response(302, headers={'Location': destination}))
            with self.subTest(destination=destination), self.assertRaises(httpx.HTTPStatusError):
                await lookup('abc', transport=httpx.MockTransport(respond))
            respond.assert_called_once()

        for target in ('/list/123', '/video/BV1TESTONLY2/'):
            def reply(request):
                if request.url.path.endswith('/upuser'):
                    return httpx.Response(200, text=USERS)
                self.assertEqual(str(request.url), VIDEO.listing)
                return httpx.Response(302, headers={'Location': target})
            with self.assertRaises(httpx.HTTPStatusError):
                await lookup('原神', transport=httpx.MockTransport(reply))

    async def test_search_reports_failure_without_leaking_url(self):
        ctx = SimpleNamespace(lang='zh-CN', turn_state={})
        req = httpx.Request('GET', 'https://example.org/private')
        for exc, message in ((httpx.ReadTimeout('private'), '超时'),
                             (httpx.ConnectError('private'), '连接失败'),
                             (httpx.HTTPStatusError('private', request=req, response=httpx.Response(429)), 'HTTP 429'),
                             (httpx.HTTPStatusError('private', request=req, response=httpx.Response(302)), '跳转')):
            with patch('agent.bilibili.video_results', side_effect=exc):
                result = await video_search('abc').handler(ctx, SearchWeb(query='abc'))
            self.assertIn(message, result['status'])
            self.assertNotIn('private', result['status'])
            self.assertEqual(list(ctx.turn_state['bili.destinations']), [result['search_page']])

    async def test_no_redirects_or_fallback_on_blocked_pages(self):
        for status in (302, 412, 429):
            respond = Mock(return_value=httpx.Response(status, headers={'Location': 'http://localhost/'}))
            with self.assertRaises(httpx.HTTPStatusError):
                await lookup('原神', transport=httpx.MockTransport(respond))
            respond.assert_called_once()

    async def test_near_match_is_only_a_spelling_hint(self):
        first = '<a href="//space.bilibili.com/44" title="示例频道">示例频道</a>'
        second = '<a href="//space.bilibili.com/55" title="示例--频道">示例--频道</a>'

        async def simulated_lookup(name):
            return await lookup(name, transport=httpx.MockTransport(respond))

        for page, hint in ((first, '近似名称「示例频道」'), (first + second, '多个')):
            respond = Mock(return_value=httpx.Response(200, text=page))
            ctx = SimpleNamespace(lang='zh-CN', turn_state={})
            with patch('agent.bilibili.lookup', side_effect=simulated_lookup):
                with self.assertRaisesRegex(ToolError, hint):
                    await upload_search('示例:频道').handler(ctx, SearchWeb(query='视频'))
            respond.assert_called_once()
            self.assertNotIn('bili.verified', ctx.turn_state)


class DispatchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.open = Mock()
        self.discover = Mock(side_effect=AssertionError('Unexpected window lookup'))
        self.default = default_browser_tool(self.open)
        self.host = embedded_browser_tool(self.discover, Mock())
        self.web = hybrid_web_search(lambda: self.fail('Unexpected DashScope request'))
        self.registry = ToolRegistry([self.web, hybrid_web_extract(lambda: {}), self.default, self.host])
        self.ctx = SimpleNamespace(user_prompt=REQUEST, lang='zh-CN', approve=AsyncMock(return_value='once'),
                                   turn_state={}, cite=Mock(return_value='c1'))

    def test_selection_respects_tool_permissions_and_host(self):
        for selection, browser in ((None, self.default), (['web_search', 'open_in_app_browser'], self.host)):
            search, destination = _select_tools(self.registry, selection, [], prompt=REQUEST)
            self.assertIsNone(search.estimate_cost)
            self.assertEqual(destination, browser)
        self.assertEqual(_select_tools(self.registry, [], [], prompt=REQUEST), [])
        self.assertEqual(_select_tools(self.registry, ['web_search'], [], prompt=''), [self.web])
        self.assertIn(self.web, _select_tools(self.registry, None, [], prompt='查找原神的攻略'))

    async def test_ambiguous_request_cannot_dispatch_a_guess(self):
        self.ctx.user_prompt = '帮我比较 B 站甲官方最新视频和乙官方最新视频，打开更有趣的那个'
        with self.assertRaisesRegex(ToolError, '唯一'):
            await self.default.handler(self.ctx, OpenUrl(url=WRONG))
        self.ctx.approve.assert_not_awaited()
        self.open.assert_not_called()

    async def test_mismatched_url_before_or_after_search_never_reaches_either_browser(self):
        tool = upload_search('原神')
        query = SearchWeb(query='梅绅士HT ' + WRONG)
        with patch('agent.bilibili.lookup', return_value=VIDEO) as fetch:
            for browser in (self.default, self.host):
                with self.assertRaises(ToolError):
                    await browser.handler(self.ctx, OpenUrl(url=VIDEO.url))
            await asyncio.gather(tool.handler(self.ctx, query), tool.handler(self.ctx, query))
            fetch.assert_awaited_once_with('原神')
        for browser in (self.default, self.host):
            for wrong in (WRONG, VIDEO.listing, VIDEO.url + '?p=2', 'https://b23.tv/short', 'https://example.org/'):
                with self.assertRaises(ToolError):
                    await browser.handler(self.ctx, OpenUrl(url=wrong))
        self.ctx.approve.assert_not_awaited()
        self.discover.assert_not_called()
        self.open.assert_not_called()

    async def test_failed_lookup_cannot_open_search_result_or_reuse_previous_turn(self):
        tools = _select_tools(self.registry, None, [], prompt=REQUEST)
        fake = FakeDashScope(call('s', {'query': '原神'}, 'web_search'), call('b', {'url': WRONG}, 'open_url'),
                             answer('无法核实'))
        turn = Turn(fake.model(), REQUEST, tools=tools, session_state={'bili.verified': VIDEO})
        with patch('agent.bilibili.lookup', side_effect=ValueError('internal detail')):
            events = await collect(turn, lambda e: turn.decide(e.approval_id, True) if e.type == 'approval.required' else None)
        self.assertEqual([item.status for item in of(events, 'step.end')], ['failed'])
        self.assertFalse(fake.requests)  # No second agent step or guessed navigation after failure.
        self.assertEqual([a.tool for a in of(events, 'approval.required')], ['web_search'])
        self.assertNotIn('internal detail', str(events))
        self.open.assert_not_called()

    async def test_exact_upload_with_sources_and_informed_one_time_approval(self):
        for allowed in (False, True):
            fake = FakeDashScope(call('s', {'query': 'irrelevant'}, 'web_search'),
                                 call('b', {'url': VIDEO.url.rstrip('/')}, 'open_url'), answer('完成'))
            turn = Turn(fake.model(), REQUEST, tools=_select_tools(self.registry, None, [], prompt=REQUEST))

            def decide(event):
                if event.type == 'approval.required':
                    if event.tool == 'web_search':
                        self.assertIn(VIDEO.name, event.arguments_summary)
                        self.assertNotIn('irrelevant', event.arguments_summary)
                        turn.decide(event.approval_id, True)
                        return
                    for fact in (VIDEO.name, str(VIDEO.mid), VIDEO.title, VIDEO.published, VIDEO.url):
                        self.assertIn(fact, event.arguments_summary)
                    self.assertEqual(event.choices, ['once'])
                    turn.decide(event.approval_id, allowed)

            with patch('agent.bilibili.lookup', return_value=VIDEO):
                events = await collect(turn, decide)
            self.assertEqual([item.url for item in of(events, 'citation')], [VIDEO.listing, VIDEO.url])
            self.assertEqual([a.tool for a in of(events, 'approval.required')], ['web_search', 'open_url'])
            self.assertEqual(of(events, 'step.end')[-1].status, 'completed' if allowed else 'declined')
            if allowed:
                self.open.assert_called_once_with(VIDEO.url)
            else:
                self.open.assert_not_called()
