"""Offline tests for an Agent model on the local Ollama server, and the web tools that send searches
and page reading to DashScope.

The local model is the Ollama adapter talking to the fake server from test_dashscope_responses.py;
the web tools' DashScope requests go to an httpx.MockTransport. No network, GPU or API quota is used.
Ollama's shapes follow what Ollama 0.40.22 sent on 2026-12-16; DashScope's follow its API reference
for the generation API's web search and the Responses API's web_extractor.
"""
import asyncio
import json
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi import FastAPI, HTTPException
from pydantic import ValidationError
from fastapi.testclient import TestClient

from agent.api import LOCAL_PRICE, agent_router, ollama_capabilities
from agent.charts import CHART_TOOL
from agent.engine import ModelPrice, Turn, TurnLimits, build_model
from agent.pricing import chat_cost
from agent.tools import BUILTIN_TOOLS, CostEstimate, ToolError, ToolRegistry, web_sources
from agent.web_search import ReadWebPages, SearchWeb, hybrid_web_extract, hybrid_web_search
from configuration import Configuration
from providers.dashscope_responses import DEFAULT_BASE_URL, DashScopeResponsesModel
from providers.ollama_responses import OllamaResponsesModel
from test_agent_engine import answer, call, collect, kinds, of, order_tool, outputs, parse_sse
from test_dashscope_responses import FakeDashScope

SEARCH_ROUTE = {'provider': 'dashscope', 'base_url': DEFAULT_BASE_URL, 'api_key': 'offline-test-key', 'model': 'qwen4-35b-a3b'}
LOCAL_ROUTE = {'provider': 'ollama', 'base_url': 'http://127.0.0.1:11434', 'api_key': '', 'model': 'qwen3.5:4b'}
ALL_CAPABILITIES = ['completion', 'vision', 'tools', 'thinking']
MULTIMODAL_URL = 'https://dashscope.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation'
TEXT_GENERATION_URL = 'https://dashscope.aliyuncs.com/api/v1/services/aigc/text-generation/generation'
# qwen4-35b-a3b: 9,000 input tokens at 0.4 CNY and 300 output tokens at 2.4 CNY per million, plus one
# "turbo" search at 0.003 CNY.
SEARCH_COST = Decimal('0.00732')
TOKEN_COST = Decimal('0.00432')


def local_model(fake, name='qwen3.5:4b', **kwargs):
    return OllamaResponsesModel(name, http_client=httpx.AsyncClient(transport=httpx.MockTransport(fake)), **kwargs)


def search_reply(results=(('https://example.com/a', 'Paris weather today'), ('https://example.org/b', '')),
                 digest='Paris is sunny today[1], at 20 °C[1][2].', searches=1, text_api=False):
    """The generation API's answer with enable_search, enable_source and enable_citation. The multimodal
    API sends the text as a list of parts, the text API (`text_api`) as a string."""
    usage = {'input_tokens': 9000, 'output_tokens': 300, 'total_tokens': 9300}
    if searches:
        usage['plugins'] = {'search': {'count': searches, 'strategy': 'turbo'}}
    found = [{'index': index, 'title': title, 'url': url, 'site_name': 'Example', 'icon': ''}
             for index, (url, title) in enumerate(results, 1)]
    return {'request_id': 'req_1', 'usage': usage,
            'output': {'choices': [{'finish_reason': 'stop',
                                    'message': {'role': 'assistant', 'content': digest if text_api else [{'text': digest}]}}],
                       'search_info': {'search_results': found}}}


def extract_reply(pages=(('https://example.com/a', '# Paris weather\n\nSunny, 20 °C.'),), notes='The page gives the weather.',
                  status='completed'):
    """The Responses API's answer with web_search and web_extractor in thinking mode; each page is a
    web_extractor_call."""
    output = [{'id': 'rs_1', 'type': 'reasoning', 'status': 'completed', 'summary': [],
               'content': [{'type': 'reasoning_text', 'text': 'I will read the pages.'}]}]
    output += [{'id': f'we_{number}', 'type': 'web_extractor_call', 'status': 'completed', 'goal': 'read', 'urls': [url],
               'output': content} for number, (url, content) in enumerate(pages, 1)]
    output.append({'id': 'msg_0', 'type': 'message', 'role': 'assistant', 'status': 'completed',
                   'content': [{'type': 'output_text', 'text': notes, 'annotations': []}]})
    return {'id': 'resp_extract', 'status': status, 'output': output,
            'usage': {'input_tokens': 9000, 'output_tokens': 300, 'total_tokens': 9300, 'input_tokens_details': {'cached_tokens': 0}},
            'tool_usage': {'web_extractor': {'num_requests': len(pages)}}}


class FakeSearch:
    """DashScope's answer to each web search: queued (status, JSON body) pairs, or an exception to raise."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests = []

    def __call__(self, request):
        self.requests.append({'url': str(request.url), 'headers': request.headers, 'body': json.loads(request.content)})
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        status, payload = response
        return httpx.Response(status, json=payload)

    def tool(self, route=SEARCH_ROUTE):
        return hybrid_web_search(lambda: route, transport=httpx.MockTransport(self))

    def extract_tool(self, route=SEARCH_ROUTE):
        return hybrid_web_extract(lambda: route, transport=httpx.MockTransport(self))


class Context:
    """The ToolContext a handler gets, for calling the web tools' handlers directly."""

    def __init__(self, lang='zh-CN'):
        self.lang, self.call_id, self.message_id, self.attachments = lang, 'call_1', 'msg_1', ()
        self.charged = Decimal(0)
        self.cited = []

    async def progress(self, progress=None, detail=''):
        pass

    def charge(self, amount):
        self.charged += amount

    def cite(self, source):
        if source not in self.cited:
            self.cited.append(source)
        return f'c{self.cited.index(source) + 1}'


class OllamaModelTests(unittest.IsolatedAsyncioTestCase):
    async def test_requests_go_to_the_local_server_in_ollamas_dialect(self):
        fake = FakeDashScope(answer('你好。'), answer('Hello.'), answer('Hi.'))
        await collect(Turn(local_model(fake), '你好', thinking=False))
        await collect(Turn(local_model(fake), 'Hello', thinking=True))
        await collect(Turn(local_model(fake, can_think=False), 'Hi', thinking=False))
        off, on, cannot = (request['body'] for request in fake.requests)
        self.assertEqual(fake.requests[0]['url'], 'http://127.0.0.1:11434/v1/responses')
        # Ollama ignores DashScope's enable_thinking; it switches thinking off with a reasoning effort.
        self.assertEqual(off['reasoning'], {'effort': 'none'})
        for body in (off, on, cannot):
            self.assertNotIn('enable_thinking', body)
        self.assertNotIn('reasoning', on)
        self.assertNotIn('reasoning', cannot)

    def test_build_model_picks_the_adapter_by_provider(self):
        local = build_model(LOCAL_ROUTE)
        self.assertIsInstance(local, OllamaResponsesModel)
        self.assertEqual((local.base_url, local.system), ('http://127.0.0.1:11434/v1', 'ollama'))
        self.assertEqual(local.supported_native_tools(), frozenset())
        cloud = build_model(SEARCH_ROUTE)
        self.assertIs(type(cloud), DashScopeResponsesModel)
        self.assertEqual(cloud.base_url, DEFAULT_BASE_URL)

    async def test_a_full_context_window_names_the_ollama_setting(self):
        message = 'request (11136 tokens) exceeds the available context size (4096 tokens), try increasing it'
        fake = FakeDashScope((400, {'error': {'message': message, 'type': 'invalid_request_error'}}))
        events = await collect(Turn(local_model(fake), 'A long question', lang='en-US'))
        error = of(events, 'error')[0]
        self.assertEqual((error.code, events[-1].status), ('model_error', 'failed'))
        self.assertIn('4096', error.message)
        self.assertIn('11136', error.message)
        self.assertIn("Ollama's settings", error.message)


class WebSearchToolTests(unittest.IsolatedAsyncioTestCase):
    async def test_search_returns_a_cited_digest_and_sources_and_charges_its_cost(self):
        search = FakeSearch((200, search_reply()))
        tool, context = search.tool(), Context()
        output = await tool.handler(context, SearchWeb(query='巴黎今天天气'))

        # DashScope's result numbers become the turn's citation ids, which the model copies into its answer.
        self.assertEqual(output['digest'], 'Paris is sunny today[c1], at 20 °C[c1][c2].')
        self.assertEqual(output['sources'], [{'cite': 'c1', 'title': 'Paris weather today', 'url': 'https://example.com/a'},
                                             {'cite': 'c2', 'title': 'example.org', 'url': 'https://example.org/b'}])
        self.assertEqual([(source.source_type, source.url) for source in context.cited],
                         [('web', 'https://example.com/a'), ('web', 'https://example.org/b')])
        self.assertEqual(context.charged, SEARCH_COST)
        request = search.requests[0]
        self.assertEqual(request['url'], MULTIMODAL_URL)
        self.assertEqual(request['headers']['authorization'], 'Bearer offline-test-key')
        body = request['body']
        self.assertEqual(body['model'], 'qwen4-35b-a3b')
        [part] = body['input']['messages'][0]['content']
        self.assertIn('巴黎今天天气', part['text'])
        parameters = body['parameters']
        self.assertEqual((parameters['enable_search'], parameters['enable_thinking'], parameters['result_format']),
                         (True, False, 'message'))
        self.assertEqual(parameters['search_options'], {'forced_search': True, 'enable_source': True, 'enable_citation': True,
                                                        'citation_format': '[<number>]', 'search_strategy': 'turbo'})
        rendered = tool.rendered(output, {'query': '巴黎今天天气'}, 'zh-CN')
        self.assertEqual((rendered.summary, rendered.sources), ('找到 2 个来源', ()))  # The handler cited them.
        self.assertTrue(tool.cites)

    async def test_a_text_only_model_is_asked_again_on_the_text_api(self):
        # DashScope answers a model that is not on the API asked with HTTP 400 "url error", without charging.
        wrong_api = (400, {'code': 'InvalidParameter', 'request_id': 'req_0', 'message': 'url error, please check url！ '
                           'For details, see: https://help.aliyun.com/zh/model-studio/error-code#error-url'})
        search, context = FakeSearch(wrong_api, (200, search_reply(text_api=True))), Context()
        output = await search.tool({**SEARCH_ROUTE, 'model': 'qwen3.7-max'}).handler(context, SearchWeb(query='巴黎今天天气'))

        self.assertEqual(output['digest'], 'Paris is sunny today[c1], at 20 °C[c1][c2].')
        self.assertEqual([request['url'] for request in search.requests], [MULTIMODAL_URL, TEXT_GENERATION_URL])
        multimodal, text_only = (request['body'] for request in search.requests)
        self.assertEqual(text_only['input']['messages'][0]['content'], multimodal['input']['messages'][0]['content'][0]['text'])
        self.assertEqual(text_only['parameters'], multimodal['parameters'])
        self.assertEqual(context.charged, chat_cost('qwen3.7-max', 9000, 300, 1, 'turbo'))

        # Other errors are not retried.
        too_long = (400, {'code': 'InvalidParameter', 'message': 'Range of input length should be [1, 129024]'})
        search = FakeSearch(too_long)
        with self.assertRaises(ToolError) as caught:
            await search.tool().handler(Context(), SearchWeb(query='q'))
        self.assertIn('Range of input length', str(caught.exception))
        self.assertEqual(len(search.requests), 1)

    async def test_numbers_of_one_page_share_its_citation_id(self):
        page = 'https://news.example.cn/2026-12-11/detail-abc4930289.d.html'
        results = ((page + '?oid=junk-text&vt=4', 'Rain in Paris'), (page + '?vt=4', ''),
                   ('https://example.org/b', 'Forecast'), ('ftp://example.net/c', 'Not a web page'))
        digest = 'Rain today[1][2]. Cooler tomorrow[3, 1]. Windy[4]. Unknown[9].'
        context = Context()
        output = await FakeSearch((200, search_reply(results, digest))).tool().handler(context, SearchWeb(query='paris'))
        self.assertEqual(output['sources'], [{'cite': 'c1', 'title': 'Rain in Paris', 'url': page + '?vt=4'},
                                             {'cite': 'c2', 'title': 'Forecast', 'url': 'https://example.org/b'}])
        self.assertEqual(output['digest'], 'Rain today[c1]. Cooler tomorrow[c2][c1]. Windy. Unknown.')

    def test_a_page_listed_twice_is_one_source(self):
        page = 'https://news.example.cn/2026-12-11/detail-abc4930289.d.html'
        entries = [{'type': 'url', 'url': page + '?oid=junk-text-one&vt=4'}, {'type': 'url', 'url': page + '?vt=4'},
                   # These sites tell articles apart by the query string, so only identical links merge.
                   {'type': 'url', 'url': 'https://baijiahao.baidu.com/s?id=1850000000000000001'},
                   {'type': 'url', 'url': 'https://baijiahao.baidu.com/s?id=1850000000000000002'},
                   {'type': 'url', 'url': 'https://baijiahao.baidu.com/s?id=1850000000000000002'},
                   {'type': 'url', 'url': 'https://www.example.com/watch?v=abc'},
                   {'type': 'url', 'url': 'https://www.example.com/watch?v=xyz', 'title': 'Video xyz'},
                   {'type': 'url', 'url': None}, 42]
        self.assertEqual([(source.url, source.title) for source in web_sources(entries)], [
            (page + '?vt=4', 'news.example.cn'),
            ('https://baijiahao.baidu.com/s?id=1850000000000000001', 'baijiahao.baidu.com'),
            ('https://baijiahao.baidu.com/s?id=1850000000000000002', 'baijiahao.baidu.com'),
            ('https://www.example.com/watch?v=abc', 'www.example.com'),
            ('https://www.example.com/watch?v=xyz', 'Video xyz')])

    async def test_failures_are_tool_errors_and_spent_money_still_counts(self):
        unauthorized = (401, {'error': {'message': 'Invalid API-key provided.', 'code': 'invalid_api_key'}})
        search = FakeSearch(unauthorized, (200, search_reply(results=(), searches=0)), httpx.ConnectError('connection refused'))
        tool = search.tool()

        context = Context()
        with self.assertRaises(ToolError) as caught:
            await tool.handler(context, SearchWeb(query='q'))
        self.assertIn('401', str(caught.exception))
        self.assertIn('Invalid API-key provided.', str(caught.exception))
        self.assertEqual(context.charged, 0)

        # No sources: the tokens were billed, and the forced search too, although it was not reported.
        context = Context()
        with self.assertRaises(ToolError) as caught:
            await tool.handler(context, SearchWeb(query='q'))
        self.assertEqual(str(caught.exception), '搜索没有找到网页来源')
        self.assertEqual(context.charged, SEARCH_COST)

        with self.assertRaises(ToolError) as caught:
            await tool.handler(Context('en-US'), SearchWeb(query='q'))
        self.assertIn('Could not reach DashScope web search', str(caught.exception))

        no_key = FakeSearch()
        with self.assertRaises(ToolError) as caught:
            await no_key.tool({**SEARCH_ROUTE, 'api_key': ''}).handler(Context(), SearchWeb(query='q'))
        self.assertIn('API Key', str(caught.exception))
        self.assertEqual(no_key.requests, [])

    def test_estimate_uses_the_search_models_prices(self):
        # 12,000 input and 800 output tokens, and the search; for a model without prices, only the search.
        self.assertEqual(FakeSearch().tool().estimate_cost(SearchWeb(query='q')), CostEstimate(Decimal('0.00972')))
        unknown = FakeSearch().tool({**SEARCH_ROUTE, 'model': 'unknown-model'})
        self.assertEqual(unknown.estimate_cost(SearchWeb(query='q')), CostEstimate(Decimal('0.003')))


class WebExtractToolTests(unittest.IsolatedAsyncioTestCase):
    async def test_pages_come_back_with_their_text_and_citation_ids(self):
        pages = (('https://example.com/a', '# Paris weather\n\nSunny, 20 °C.'), ('https://example.org/b', 'Plain text only.'))
        fake = FakeSearch((200, extract_reply(pages)))
        tool, context = fake.extract_tool(), Context()
        args = ReadWebPages(urls=['https://example.com/a', 'https://example.org/b', ' https://example.com/a'], question='温度')
        output = await tool.handler(context, args)

        self.assertEqual(args.urls, ['https://example.com/a', 'https://example.org/b'])
        self.assertEqual(output, {'pages': [
            {'cite': 'c1', 'url': 'https://example.com/a', 'title': 'Paris weather', 'text': '# Paris weather\n\nSunny, 20 °C.'},
            {'cite': 'c2', 'url': 'https://example.org/b', 'title': 'example.org', 'text': 'Plain text only.'}],
            'notes': 'The page gives the weather.'})
        self.assertEqual(context.charged, TOKEN_COST)  # Reading pages has no fee of its own.
        request = fake.requests[0]
        self.assertEqual(request['url'], DEFAULT_BASE_URL + '/responses')
        body = request['body']
        # DashScope reads pages only in thinking mode.
        self.assertEqual((body['model'], body['tools'], body['enable_thinking'], body['stream']),
                         ('qwen4-35b-a3b', [{'type': 'web_search'}, {'type': 'web_extractor'}], True, False))
        self.assertIn('https://example.org/b', body['input'])
        self.assertIn('温度', body['input'])
        self.assertEqual(tool.rendered(output, args.model_dump(), 'zh-CN').summary, '已读取 2 个网页')
        self.assertTrue(tool.cites)

    async def test_pages_it_could_not_read_are_a_tool_error_and_still_cost(self):
        fake = FakeSearch((200, extract_reply(pages=())), (200, {**extract_reply(), 'status': 'failed',
                                                                  'error': {'code': 'Throttling', 'message': 'Too many requests'}}))
        tool = fake.extract_tool()
        context = Context()
        with self.assertRaises(ToolError) as caught:
            await tool.handler(context, ReadWebPages(urls=['https://example.com/a']))
        self.assertEqual(str(caught.exception), '没能读取这些网页')
        self.assertEqual(context.charged, TOKEN_COST)
        with self.assertRaises(ToolError) as caught:
            await tool.handler(Context('en-US'), ReadWebPages(urls=['https://example.com/a']))
        self.assertEqual(str(caught.exception), 'DashScope page reading failed: Too many requests')

    def test_only_web_addresses_are_read(self):
        for urls in (['file:///C:/Windows/win.ini'], ['javascript:alert(1)'], ['example.com'], []):
            with self.subTest(urls=urls), self.assertRaises(ValidationError):
                ReadWebPages(urls=urls)

    def test_estimate_counts_each_page_and_a_possible_search(self):
        tool = FakeSearch().extract_tool()
        # 8,000 input tokens per page and the 1,500 output tokens it may write when thinking, plus 0.004 CNY
        # if it searches.
        self.assertEqual(tool.estimate_cost(ReadWebPages(urls=['https://example.com/a'])), CostEstimate(Decimal('0.0108')))


class LocalTurnTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_local_turn_searches_through_dashscope_and_costs_only_the_search(self):
        search = FakeSearch((200, search_reply()))
        fake = FakeDashScope(call('call_1', {'query': '巴黎今天天气'}, name='web_search'), answer('巴黎今天晴[c1]，20 °C[c2]。'))
        tools = ToolRegistry([search.tool(), CHART_TOOL]).select(None)
        events = await collect(Turn(local_model(fake), '巴黎今天天气怎么样', tools=tools, price=LOCAL_PRICE))

        self.assertEqual(kinds(events), ['message.start', 'step.start', 'citation', 'citation', 'step.end',
                                         'text.delta', 'usage', 'message.end'])
        step = of(events, 'step.end')[0]
        self.assertEqual((step.status, step.summary, step.citations), ('completed', '找到 2 个来源', ['c1', 'c2']))
        self.assertEqual([(citation.id, citation.source_type, citation.url) for citation in of(events, 'citation')],
                         [('c1', 'web', 'https://example.com/a'), ('c2', 'web', 'https://example.org/b')])
        self.assertEqual(of(events, 'text.delta')[0].text, '巴黎今天晴[c1]，20 °C[c2]。')
        usage = of(events, 'usage')[0]
        self.assertEqual((usage.cost, usage.currency), (float(SEARCH_COST), 'CNY'))
        first = fake.requests[0]['body']
        self.assertEqual([(tool['type'], tool['name']) for tool in first['tools']], [('function', 'web_search'), ('function', 'create_chart')])
        self.assertIn('[c1][c3]', first['instructions'])  # How to cite, since the search cites its sources.
        # The search's text stays in the conversation for the next request.
        returned = json.loads(outputs(fake.requests[1])[0]['output'])
        self.assertEqual(returned['digest'], 'Paris is sunny today[c1], at 20 °C[c1][c2].')
        self.assertEqual(returned['sources'][0], {'cite': 'c1', 'title': 'Paris weather today', 'url': 'https://example.com/a'})

    async def test_charged_cost_replaces_the_estimate_and_counts_on_failure(self):
        async def fails(context, args):
            context.charge(Decimal('0.5'))
            raise ToolError('the service broke after billing')

        async def works(context, args):
            context.charge(Decimal('0.25'))
            return {'ok': True}

        free = ModelPrice(Decimal(0), Decimal(0))
        for handler, cost in ((fails, 0.5), (works, 0.25)):
            with self.subTest(handler.__name__):
                fake = FakeDashScope(call('call_1', {'order_id': 'A1'}), answer('Done.'))
                tool = order_tool(handler, estimate_cost=lambda args: CostEstimate(Decimal('2')))
                events = await collect(Turn(fake.model(), 'Check A1', tools=[tool], price=free))
                self.assertEqual(of(events, 'usage')[0].cost, cost)

    async def test_a_charge_over_the_cap_stops_the_next_request(self):
        async def costly(context, args):
            context.charge(Decimal('0.5'))
            return {'ok': True}

        fake = FakeDashScope(call('call_1', {'order_id': 'A1'}), answer('never sent'))
        turn = Turn(fake.model(), 'Check A1', tools=[order_tool(costly)], price=ModelPrice(Decimal(0), Decimal(0)),
                    limits=TurnLimits(turn_cost_cap=Decimal('0.4')))
        events = await collect(turn)
        self.assertEqual((of(events, 'error')[0].code, events[-1].status), ('budget_exceeded', 'incomplete'))
        self.assertEqual(len(fake.requests), 1)


class LocalApiTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        image = Path(self.directory.name) / 'photo.png'
        image.write_bytes(b'\x89PNG\r\n\x1a\n' + b'\x00' * 32)
        self.file_store = {'img_1': {'path': image, 'type': 'image', 'filename': 'photo.png'}}
        self.routes = []

    def make_client(self, fake, search=None, capabilities=ALL_CAPABILITIES):
        async def inspect(route):
            if isinstance(capabilities, Exception):
                raise capabilities
            return capabilities

        def factory(route):
            self.routes.append(route)
            return local_model(fake, can_think=route['can_think'])

        app = FastAPI()
        app.include_router(agent_router(lambda module: dict(LOCAL_ROUTE), self.file_store, instructions='Be brief.',
                                        registry=ToolRegistry([*BUILTIN_TOOLS, CHART_TOOL]),
                                        local_registry=ToolRegistry([(search or FakeSearch()).tool(), CHART_TOOL]),
                                        model_factory=factory, inspect_local=inspect))
        return TestClient(app)

    def turn(self, client, **body):
        with client.stream('POST', '/api/v1/agent', json={'messages': [{'role': 'user', 'content': 'Hi'}], **body}) as response:
            self.assertEqual(response.status_code, 200)
            return parse_sse(''.join(response.iter_text()))

    def test_a_local_turn_needs_no_api_key_and_gets_the_local_tools(self):
        fake = FakeDashScope(answer('Hello.'))
        with self.make_client(fake) as client:
            events = self.turn(client)
        self.assertEqual(kinds(events), ['message.start', 'text.delta', 'usage', 'message.end'])
        self.assertEqual(of(events, 'usage')[0].cost, 0.0)
        body = fake.requests[0]['body']
        self.assertEqual([(tool['type'], tool['name']) for tool in body['tools']], [('function', 'web_search'), ('function', 'create_chart')])
        self.assertTrue(self.routes[0]['can_think'])

    def test_tools_that_need_dashscope_are_named(self):
        with self.make_client(FakeDashScope()) as client:
            user = [{'role': 'user', 'content': 'Hi'}]
            response = client.post('/api/v1/agent', json={'messages': user, 'tools': ['web_search', 'run_code']})
            self.assertEqual(response.status_code, 400)
            self.assertIn('本机模型不能使用：代码运行', response.json()['detail'])
            self.assertEqual(client.post('/api/v1/agent', json={'messages': user, 'tools': ['nope']}).status_code, 400)

    def test_the_models_capabilities_are_checked(self):
        with self.make_client(FakeDashScope(), capabilities=['completion']) as client:
            response = client.post('/api/v1/agent', json={'messages': [{'role': 'user', 'content': 'Hi'}]})
            self.assertEqual(response.status_code, 400)
            self.assertIn('不支持工具调用', response.json()['detail'])
        with self.make_client(FakeDashScope(), capabilities=['embedding']) as client:
            response = client.post('/api/v1/agent', json={'messages': [{'role': 'user', 'content': 'Hi'}], 'tools': []})
            self.assertIn('不是对话模型', response.json()['detail'])
        with self.make_client(FakeDashScope(), capabilities=HTTPException(502, '无法连接本机 Ollama')) as client:
            self.assertEqual(client.post('/api/v1/agent', json={'messages': [{'role': 'user', 'content': 'Hi'}]}).status_code, 502)

        # Without thinking and vision: thinking stays off, and the image is not sent; the model still
        # sees the file list, so it can read the image with OCR.
        fake = FakeDashScope(answer('A photo.'))
        with self.make_client(fake, capabilities=['completion', 'tools']) as client:
            events = self.turn(client, files=['img_1'], thinking=True)
        self.assertEqual(events[-1].status, 'completed')
        body = fake.requests[0]['body']
        self.assertFalse(self.routes[-1]['can_think'])
        self.assertNotIn('reasoning', body)
        self.assertNotIn('input_image', json.dumps(body['input']))
        self.assertIn('img_1', body['instructions'])

    def test_ollama_capabilities_come_from_api_show(self):
        original = httpx.AsyncClient

        def answer_with(handler):
            return patch('agent.api.httpx.AsyncClient', side_effect=lambda *args, **kwargs: original(transport=httpx.MockTransport(handler)))

        seen = []

        def show(request):
            seen.append((str(request.url), json.loads(request.content)))
            return httpx.Response(200, json={'capabilities': ALL_CAPABILITIES})

        with answer_with(show):
            self.assertEqual(asyncio.run(ollama_capabilities(LOCAL_ROUTE)), ALL_CAPABILITIES)
        self.assertEqual(seen, [('http://127.0.0.1:11434/api/show', {'model': 'qwen3.5:4b'})])
        with answer_with(lambda request: httpx.Response(404, json={'error': "model 'qwen3.5:4b' not found"})):
            with self.assertRaises(HTTPException) as caught:
                asyncio.run(ollama_capabilities(LOCAL_ROUTE))
        self.assertEqual(caught.exception.status_code, 400)
        self.assertIn('没有模型 qwen3.5:4b', caught.exception.detail)

        def refuse(request):
            raise httpx.ConnectError('connection refused')

        with answer_with(refuse):
            with self.assertRaises(HTTPException) as caught:
                asyncio.run(ollama_capabilities(LOCAL_ROUTE))
        self.assertEqual(caught.exception.status_code, 502)

    def test_protocol_says_which_tools_local_models_can_use(self):
        with self.make_client(FakeDashScope()) as client:
            tools = client.get('/api/v1/agent/protocol').json()['tools']
        self.assertEqual({tool['name']: tool['local'] for tool in tools},
                         {'web_search': True, 'web_extract': False, 'run_code': False, 'search_images': False,
                          'find_similar_image': False, 'create_chart': True})


class LocalSettingsTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)

    def test_the_agent_may_use_ollama_but_dashscope_services_may_not(self):
        config = Configuration(self.root)
        data = config.public()
        data['modules']['agent'] = {'connection': 'ollama', 'model': 'qwen3.5:4b'}
        config.save(data)
        self.assertEqual(config.runtime('agent')['provider'], 'ollama')
        self.assertEqual(config.runtime('web_search')['model'], 'qwen4-35b-a3b')

        data = config.public()
        data['connections'].append({'id': 'other', 'name': 'Other', 'provider': 'compatible', 'base_url': 'https://api.example.com/v1'})
        for module, connection in (('agent', 'other'), ('web_search', 'ollama')):
            candidate = json.loads(json.dumps(data))
            candidate['modules'][module]['connection'] = connection
            with self.subTest(module), self.assertRaises(HTTPException) as caught:
                config.save(candidate)
            self.assertEqual(caught.exception.status_code, 400)

    def test_settings_saved_before_the_web_search_module_get_its_default(self):
        config = Configuration(self.root)
        config.save(config.public())
        stored = json.loads(config.path.read_text(encoding='utf-8'))
        del stored['modules']['web_search']
        config.path.write_text(json.dumps(stored, ensure_ascii=False), encoding='utf-8')

        reloaded = Configuration(self.root)
        self.assertEqual(reloaded.public()['modules']['web_search'], {'connection': 'bailian', 'model': 'qwen4-35b-a3b'})
        self.assertEqual(reloaded.save(reloaded.public())['revision'], 2)


if __name__ == '__main__':
    unittest.main()
