"""Offline tests for the agent engine (agent/): event protocol v1, tool registry, loop controls, API.

The model is the DashScope adapter talking to the fake server from test_dashscope_responses.py,
so no network or API quota is used. They cover the Phase 1 exit criteria: maximum steps,
cancellation, tool failure, approval denial and each tool with a mocked model.
"""
import asyncio
import json
import unittest
from datetime import date
from decimal import Decimal

from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel

from agent.api import agent_router
from agent.engine import ModelPrice, Turn, TurnLimits, citation_ids, strip_citations
from agent.events import EVENT_ADAPTER, EVENT_TYPES, encode_sse, event_schema
from agent import events as ev
from agent.tools import BUILTIN_TOOLS, CostEstimate, Rendered, Source, ToolRegistry, ToolSpec, default_registry
from providers.dashscope_responses import DEFAULT_BASE_URL
from test_dashscope_responses import FakeDashScope, builtin_events, completed, created, sse, text_events


def reply(*events, response_id='resp_1', **kwargs):
    return 200, sse(created(response_id), *events, completed(response_id, **kwargs))


def answer(content, response_id='resp_9'):
    return reply(*text_events(f'msg_{response_id}', content), response_id=response_id)


def call(call_id, arguments, name='lookup_order', response_id=None):
    item = {'id': f'fc_{call_id}', 'type': 'function_call', 'call_id': call_id, 'name': name, 'arguments': ''}
    done = {**item, 'arguments': json.dumps(arguments), 'status': 'completed'}
    return reply({'type': 'response.output_item.added', 'item': item},
                 {'type': 'response.output_item.done', 'item': done}, response_id=response_id or f'resp_{call_id}')


class OrderArgs(BaseModel):
    order_id: str


def order_tool(handler, **kwargs):
    return ToolSpec('lookup_order', {'zh-CN': '正在查询订单', 'en-US': 'Looking up the order'},
                    {'zh-CN': '订单查询', 'en-US': 'Order lookup'}, description='Look up an order.',
                    parameters=OrderArgs, handler=handler, **kwargs)


async def collect(turn, on_event=None):
    events = []
    async for event in turn.events():
        events.append(event)
        if on_event is not None:
            on_event(event)
    return events


def kinds(events):
    return [event.type for event in events]


def of(events, kind):
    return [event for event in events if event.type == kind]


def outputs(request):
    return [item for item in request['body']['input'] if item.get('type') == 'function_call_output']


class TextTurnTests(unittest.IsolatedAsyncioTestCase):
    async def test_streams_reasoning_text_usage_and_end(self):
        fake = FakeDashScope(reply({'type': 'response.reasoning_text.delta', 'item_id': 'rs_1', 'delta': 'Checking.'},
                                   *text_events('msg_1', 'Hello, ', 'Trailblazer.')))
        turn = Turn(fake.model(), 'Hi', instructions='Answer briefly.')
        events = await collect(turn)

        self.assertEqual(kinds(events), ['message.start', 'reasoning.delta', 'text.delta', 'text.delta', 'usage', 'message.end'])
        self.assertEqual(events[0].message_id, turn.message_id)
        self.assertEqual((events[-1].message_id, events[-1].status), (turn.message_id, 'completed'))
        usage = of(events, 'usage')[0]
        self.assertEqual((usage.input_tokens, usage.output_tokens, usage.requests, usage.cost), (12, 5, 1, None))
        body = fake.requests[0]['body']
        self.assertEqual(body['instructions'], 'Answer briefly.')
        self.assertTrue(body['enable_thinking'])
        self.assertNotIn('tools', body)

    async def test_reasoning_hidden_when_thinking_is_off(self):
        fake = FakeDashScope(reply({'type': 'response.reasoning_text.delta', 'item_id': 'rs_1', 'delta': 'Checking.'},
                                   *text_events('msg_1', 'Hello.')))
        events = await collect(Turn(fake.model(), 'Hi', thinking=False))
        self.assertNotIn('reasoning.delta', kinds(events))
        self.assertFalse(fake.requests[0]['body']['enable_thinking'])

    async def test_history_and_images_are_sent(self):
        fake = FakeDashScope(answer('A blue butterfly.'))
        history = [{'role': 'user', 'content': 'Hello'}, {'role': 'assistant', 'content': 'Hi there.'},
                   {'role': 'system', 'content': 'ignored'}, {'role': 'user', 'content': ''}]
        await collect(Turn(fake.model(), 'What is this?', images=[(b'png-bytes', 'image/png')], history=history))
        items = fake.requests[0]['body']['input']
        self.assertEqual([item.get('role') for item in items], ['user', 'assistant', 'user'])
        self.assertEqual(items[0]['content'], 'Hello')
        self.assertEqual(items[2]['content'][0], {'type': 'input_text', 'text': 'What is this?'})
        self.assertTrue(items[2]['content'][1]['image_url'].startswith('data:image/png;base64,'))

    async def test_history_ending_with_a_user_message(self):
        fake = FakeDashScope(answer('Done.'))
        events = await collect(Turn(fake.model(), 'Second try', history=[{'role': 'user', 'content': 'First try'}]))
        self.assertEqual(events[-1].status, 'completed')
        texts = json.dumps(fake.requests[0]['body']['input'], ensure_ascii=False)
        self.assertIn('First try', texts)
        self.assertIn('Second try', texts)

    async def test_rate_limit_is_a_retryable_error(self):
        fake = FakeDashScope((429, {'error': {'message': 'Too many requests'}}))
        events = await collect(Turn(fake.model(), 'Hi'))
        error = of(events, 'error')[0]
        self.assertEqual((error.code, error.message, error.retryable), ('rate_limited', 'Too many requests', True))
        self.assertEqual(kinds(events)[-2:], ['usage', 'message.end'])
        self.assertEqual(events[-1].status, 'failed')


class BuiltinToolTests(unittest.IsolatedAsyncioTestCase):
    async def test_web_search_step_with_citations(self):
        started = {'id': 'ws_1', 'type': 'web_search_call', 'status': 'in_progress',
                   'action': {'type': 'search', 'queries': ['beijing weather']}}
        sources = [{'type': 'url', 'url': 'https://a.example/x'}, {'type': 'url', 'url': 'https://b.example/y'},
                   {'type': 'url', 'url': 'https://a.example/x'}]
        finished = {**started, 'status': 'completed', 'action': {**started['action'], 'sources': sources}}
        fake = FakeDashScope(reply(*builtin_events(started, finished), *text_events('msg_1', 'Cloudy.'),
                                   tool_usage={'web_search': {'num_requests': 1}}))
        turn = Turn(fake.model(), 'Weather?', tools=default_registry().select(['web_search']))
        events = await collect(turn)

        self.assertEqual(kinds(events), ['message.start', 'step.start', 'citation', 'citation', 'step.end',
                                         'text.delta', 'usage', 'message.end'])
        start = events[1]
        self.assertEqual((start.step_id, start.tool, start.label), ('ws_1', 'web_search', '正在联网搜索'))
        self.assertEqual(start.input, {'action': {'type': 'search', 'queries': ['beijing weather']}})
        citations = of(events, 'citation')
        self.assertEqual([(c.id, c.title, c.url) for c in citations],
                         [('c1', 'a.example', 'https://a.example/x'), ('c2', 'b.example', 'https://b.example/y')])
        end = of(events, 'step.end')[0]
        self.assertEqual((end.status, end.summary, end.citations), ('completed', '找到 2 个来源', ['c1', 'c2']))
        self.assertEqual(of(events, 'usage')[0].tool_requests, {'web_search': 1})
        self.assertEqual(fake.requests[0]['body']['tools'], [{'type': 'web_search'}])

    async def test_web_extract_brings_web_search_and_cites_pages(self):
        started = {'id': 'we_1', 'type': 'web_extractor_call', 'status': 'in_progress',
                   'urls': ['https://www.python.org/downloads/'], 'goal': 'Find the newest version'}
        finished = {**started, 'status': 'completed', 'output': 'Python 3.15.3 is the newest release.'}
        fake = FakeDashScope(reply(*builtin_events(started, finished), *text_events('msg_1', '3.15.3.')))
        events = await collect(Turn(fake.model(), 'Newest Python?', lang='en-US',
                                    tools=default_registry().select(['web_extract'])))
        self.assertEqual(fake.requests[0]['body']['tools'], [{'type': 'web_search'}, {'type': 'web_extractor'}])
        self.assertEqual(of(events, 'step.start')[0].label, 'Reading web page')
        end = of(events, 'step.end')[0]
        self.assertEqual((end.summary, end.output), ('Web pages read: 1', 'Python 3.15.3 is the newest release.'))
        self.assertEqual(of(events, 'citation')[0].url, 'https://www.python.org/downloads/')

    async def test_run_code_reports_code_and_logs(self):
        started = {'id': 'ci_1', 'type': 'code_interpreter_call', 'status': 'in_progress', 'code': ''}
        finished = {**started, 'status': 'completed', 'code': 'print(2**100)',
                    'outputs': [{'type': 'logs', 'logs': '1267650600228229401496703205376'}]}
        fake = FakeDashScope(reply(*builtin_events(started, finished), *text_events('msg_1', '2**100 is ...')))
        events = await collect(Turn(fake.model(), '2**100?', thinking=False,
                                    tools=default_registry().select(['run_code'])))
        self.assertTrue(fake.requests[0]['body']['enable_thinking'])  # DashScope needs it for the interpreter
        end = of(events, 'step.end')[0]
        self.assertEqual((end.summary, end.input), ('代码已运行', {'code': 'print(2**100)'}))
        self.assertEqual(end.output, [{'type': 'logs', 'logs': '1267650600228229401496703205376'}])

    async def test_image_search_results_become_artifacts(self):
        images = [{'title': 'Blue morpho', 'url': 'https://img.example/1.jpg'},
                  {'title': 'Common blue', 'url': 'https://img.example/2.jpg'}]
        started = {'id': 'is_1', 'type': 'web_search_image_call', 'status': 'in_progress', 'name': 'web_search_image',
                   'arguments': '{"queries": ["blue butterfly"]}'}
        finished = {**started, 'status': 'completed', 'output': json.dumps(images)}
        fake = FakeDashScope(reply(*builtin_events(started, finished), *text_events('msg_1', 'Here they are.')))
        events = await collect(Turn(fake.model(), 'Blue butterflies', lang='en-US',
                                    tools=default_registry().select(['search_images'])))
        artifacts = of(events, 'artifact')
        self.assertEqual([(a.artifact_id, a.kind, a.uri, a.title) for a in artifacts],
                         [('a1', 'image', 'https://img.example/1.jpg', 'Blue morpho'),
                          ('a2', 'image', 'https://img.example/2.jpg', 'Common blue')])
        end = of(events, 'step.end')[0]
        self.assertEqual((end.summary, end.artifacts), ('Images found: 2', ['a1', 'a2']))
        self.assertEqual(of(events, 'step.start')[0].input, {'arguments': {'queries': ['blue butterfly']}})

    async def test_similar_image_search_needs_the_attached_image(self):
        finished = {'id': 'im_1', 'type': 'image_search_call', 'status': 'completed',
                    'output': json.dumps([{'title': 'Same', 'url': 'https://img.example/3.jpg'}])}
        fake = FakeDashScope(reply(*builtin_events({**finished, 'status': 'in_progress', 'output': ''}, finished),
                                   *text_events('msg_1', 'Found it.')))
        tools = default_registry().select(['find_similar_image'], has_image=True)
        events = await collect(Turn(fake.model(), 'Find this', images=[(b'png', 'image/png')], tools=tools))
        self.assertEqual(fake.requests[0]['body']['tools'], [{'type': 'image_search'}])
        self.assertEqual(of(events, 'step.start')[0].label, '正在以图搜图')
        self.assertEqual(of(events, 'artifact')[0].uri, 'https://img.example/3.jpg')

    async def test_one_failed_builtin_continues_and_two_end_the_turn(self):
        def failed(item_id):
            item = {'id': item_id, 'type': 'web_search_call', 'status': 'in_progress', 'action': {'queries': ['x']}}
            return builtin_events(item, {**item, 'status': 'failed'})
        fake = FakeDashScope(reply(*failed('ws_1'), *failed('ws_2'), *text_events('msg_1', 'never shown')))
        events = await collect(Turn(fake.model(), 'Search', tools=default_registry().select(['web_search'])))
        ends = of(events, 'step.end')
        self.assertEqual([(end.step_id, end.status) for end in ends], [('ws_1', 'failed'), ('ws_2', 'failed')])
        self.assertTrue(ends[0].summary.startswith('此步骤失败：'))
        error = of(events, 'error')[0]
        self.assertEqual(error.code, 'tool_failed')
        self.assertIn('联网搜索', error.message)
        self.assertNotIn('text.delta', kinds(events))
        self.assertEqual(events[-1].status, 'failed')


class FunctionToolTests(unittest.IsolatedAsyncioTestCase):
    async def test_step_progress_and_result(self):
        async def lookup(context, args):
            await context.progress(0.5, 'Checking the warehouse')
            return {'order_id': args.order_id, 'status': 'shipped'}
        fake = FakeDashScope(call('call_1', {'order_id': 'A-7'}), answer('A-7 has shipped.'))
        events = await collect(Turn(fake.model(), 'Where is A-7?', tools=[order_tool(lookup)]))

        self.assertEqual(kinds(events), ['message.start', 'step.start', 'step.progress', 'step.end', 'text.delta',
                                         'usage', 'message.end'])
        start, progress, end = events[1:4]
        self.assertEqual((start.step_id, start.tool, start.label, start.input),
                         ('call_1', 'lookup_order', '正在查询订单', {'order_id': 'A-7'}))
        self.assertEqual((progress.step_id, progress.progress, progress.detail), ('call_1', 0.5, 'Checking the warehouse'))
        self.assertEqual((end.status, end.summary, end.output), ('completed', '已完成', {'order_id': 'A-7', 'status': 'shipped'}))
        self.assertEqual(of(events, 'usage')[0].requests, 2)
        tool = fake.requests[0]['body']['tools'][0]
        self.assertEqual((tool['type'], tool['name']), ('function', 'lookup_order'))
        self.assertEqual(tool['parameters']['required'], ['order_id'])
        self.assertIn('shipped', outputs(fake.requests[1])[0]['output'])

    async def test_renderer_citations_are_shared_between_steps(self):
        def render(output, arguments, lang):
            return Rendered('Found the record', sources=(Source('document', title='orders.pdf', file_id='f1', page=3),),
                            output=output)
        async def lookup(context, args):
            return 'ok'
        fake = FakeDashScope(call('call_1', {'order_id': 'A-7'}), call('call_2', {'order_id': 'A-8'}), answer('Both.'))
        events = await collect(Turn(fake.model(), 'Two orders', tools=[order_tool(lookup, render=render)]))
        self.assertEqual(len(of(events, 'citation')), 1)
        self.assertEqual([end.citations for end in of(events, 'step.end')], [['c1'], ['c1']])
        self.assertEqual(of(events, 'citation')[0].page, 3)

    async def test_a_tool_cites_sources_while_it_runs(self):
        news = Source('web', title='News', url='https://news.example/a')
        report = Source('document', title='report.pdf', file_id='f1', page=2, quote='Revenue grew 12%.')

        async def lookup(context, args):
            first = context.cite(news)
            if args.order_id == 'A-7':
                raise RuntimeError('the archive is offline')
            return {'sources': [first, context.cite(report), context.cite(news)]}

        # The first call cites the news and fails; the second cites it again and a report page.
        fake = FakeDashScope(call('call_1', {'order_id': 'A-7'}), call('call_2', {'order_id': 'A-8'}),
                             answer('A-8 shipped [c1][c2].'))
        events = await collect(Turn(fake.model(), 'Two orders', tools=[order_tool(lookup, cites=True)]))

        self.assertEqual(kinds(events), ['message.start', 'step.start', 'step.end', 'step.start', 'citation', 'citation',
                                         'step.end', 'text.delta', 'usage', 'message.end'])
        failed, done = of(events, 'step.end')
        self.assertEqual((failed.status, failed.citations), ('failed', []))  # The model never got what it cited.
        self.assertEqual((done.status, done.citations), ('completed', ['c1', 'c2']))
        self.assertEqual([(item.id, item.source_type, item.url, item.page, item.quote) for item in of(events, 'citation')],
                         [('c1', 'web', 'https://news.example/a', None, None), ('c2', 'document', None, 2, 'Revenue grew 12%.')])
        # The model's copy of the result ends with how to cite its sources; the step shows the result as returned.
        self.assertEqual(json.loads(outputs(fake.requests[2])[-1]['output']),
                         {'sources': ['c1', 'c2', 'c1'], 'citation': '回答中用到本结果内容的句子，在句末写上所用来源的编号：[c1] [c2]。'})
        self.assertEqual(done.output, {'sources': ['c1', 'c2', 'c1']})
        # The model is told how to cite, once, because a tool on offer cites its sources.
        self.assertEqual(fake.requests[0]['body']['instructions'].count('[c1][c3]'), 1)

        fake = FakeDashScope(answer('Hi.'))
        await collect(Turn(fake.model(), 'Hi', tools=[order_tool(lookup)], instructions='Be brief.'))
        self.assertEqual(fake.requests[0]['body']['instructions'], 'Be brief.')

    async def test_earlier_answers_lose_their_citation_ids(self):
        fake = FakeDashScope(answer('Costs fell.'))
        history = [{'role': 'user', 'content': 'How did revenue change?'},
                   {'role': 'assistant', 'content': 'Revenue grew 12% [c1][c2]; costs fell[ c3 ], says [the report](c4).'}]
        await collect(Turn(fake.model(), 'And costs?', history=history))
        sent = json.dumps(fake.requests[0]['body']['input'], ensure_ascii=False)
        # Each turn numbers its sources from c1, so an old id would name a source of the new turn.
        self.assertIn('Revenue grew 12%; costs fell, says the report.', sent)
        self.assertNotIn('c1', sent)

    def test_citation_ids_in_the_forms_small_models_write(self):
        self.assertEqual(citation_ids('Grew [c1][c12], fell [ c3 ]; see [report.pdf](c4) and [the site](https://a.example).'),
                         ['c1', 'c12', 'c3', 'c4'])
        # Square brackets that hold something else stay text.
        self.assertEqual(citation_ids('Cell [C1], note [1], list [c], [c-1]'), [])
        self.assertEqual(strip_citations('Cell [C1] grew [c2] (see [notes](c3)).'), 'Cell [C1] grew (see notes).')

    async def test_tool_error_goes_back_to_the_model(self):
        async def lookup(context, args):
            raise RuntimeError('database offline')
        fake = FakeDashScope(call('call_1', {'order_id': 'A-7'}), answer('The order system is offline.'))
        events = await collect(Turn(fake.model(), 'Where is A-7?', tools=[order_tool(lookup)]))
        end = of(events, 'step.end')[0]
        self.assertEqual((end.status, end.summary), ('failed', '此步骤失败：database offline'))
        self.assertIn('database offline', outputs(fake.requests[1])[0]['output'])
        self.assertEqual(events[-1].status, 'completed')

    async def test_second_consecutive_failure_ends_the_turn(self):
        async def lookup(context, args):
            raise RuntimeError('database offline')
        fake = FakeDashScope(call('call_1', {'order_id': 'A-7'}), call('call_2', {'order_id': 'A-7'}), answer('unused'))
        events = await collect(Turn(fake.model(), 'Where is A-7?', tools=[order_tool(lookup)]))
        self.assertEqual(len(fake.requests), 2)
        ends = of(events, 'step.end')
        self.assertEqual([(end.step_id, end.status) for end in ends], [('call_1', 'failed'), ('call_2', 'failed')])
        self.assertEqual(ends[1].summary, '此步骤失败：database offline')
        error = of(events, 'error')[0]
        self.assertEqual(error.code, 'tool_failed')
        self.assertEqual(error.message, '“订单查询”连续两次失败，本轮已停止。原因：database offline')
        self.assertEqual(kinds(events)[-3:], ['error', 'usage', 'message.end'])
        self.assertEqual(events[-1].status, 'failed')

    async def test_a_success_resets_the_failure_count(self):
        results = iter([RuntimeError('busy'), 'found', RuntimeError('busy')])
        async def lookup(context, args):
            result = next(results)
            if isinstance(result, Exception):
                raise result
            return result
        fake = FakeDashScope(call('call_1', {'order_id': 'A-7'}), call('call_2', {'order_id': 'A-7'}),
                             call('call_3', {'order_id': 'A-8'}), answer('Partly done.'))
        events = await collect(Turn(fake.model(), 'Orders', tools=[order_tool(lookup)]))
        self.assertEqual([end.status for end in of(events, 'step.end')], ['failed', 'completed', 'failed'])
        self.assertEqual(events[-1].status, 'completed')

    async def test_timeout_is_a_failure(self):
        async def lookup(context, args):
            await asyncio.sleep(5)
        fake = FakeDashScope(call('call_1', {'order_id': 'A-7'}), answer('It timed out.'))
        events = await collect(Turn(fake.model(), 'Where is A-7?', lang='en-US', tools=[order_tool(lookup, timeout=0.05)]))
        end = of(events, 'step.end')[0]
        self.assertEqual((end.status, end.summary), ('failed', 'Step failed: did not finish within 0.05 s'))
        self.assertEqual(events[-1].status, 'completed')

    async def test_invalid_arguments_twice_end_the_turn(self):
        async def lookup(context, args):
            return 'unreachable'
        fake = FakeDashScope(call('call_1', {'id': 1}), call('call_2', {'id': 2}), answer('unused'))
        events = await collect(Turn(fake.model(), 'Where?', tools=[order_tool(lookup)]))
        self.assertEqual(len(fake.requests), 2)
        self.assertEqual([end.status for end in of(events, 'step.end')], ['failed', 'failed'])
        error = of(events, 'error')[0]
        self.assertEqual(error.code, 'tool_failed')
        self.assertIn('订单查询', error.message)


class LoopControlTests(unittest.IsolatedAsyncioTestCase):
    async def test_last_step_has_no_tools_and_asks_for_an_answer(self):
        async def lookup(context, args):
            return 'shipped'
        fake = FakeDashScope(call('call_1', {'order_id': 'A-7'}), answer('Shipped.'))
        tools = [*default_registry().select(['web_search']), order_tool(lookup)]
        turn = Turn(fake.model(), 'Where?', tools=tools, instructions='Be brief.', limits=TurnLimits(max_steps=2))
        late = []
        events = await collect(turn, lambda event: late.append(turn.steer('late')) if event.type == 'text.delta' else None)
        self.assertEqual(late, [False])  # No request can follow the last step.
        first, last = (request['body'] for request in fake.requests)
        self.assertEqual(len(first['tools']), 2)
        self.assertNotIn('tools', last)
        self.assertIn('Be brief.', last['instructions'])
        self.assertIn('不要再调用工具', last['instructions'])
        self.assertEqual(events[-1].status, 'completed')

    async def test_step_limit_is_a_hard_stop(self):
        async def lookup(context, args):
            return 'shipped'
        # The model calls a tool even though the last request offered none.
        fake = FakeDashScope(call('call_1', {'order_id': 'A-7'}), answer('unused'))
        events = await collect(Turn(fake.model(), 'Where?', tools=[order_tool(lookup)], limits=TurnLimits(max_steps=1)))
        self.assertEqual(len(fake.requests), 1)
        error = of(events, 'error')[0]
        self.assertEqual((error.code, error.message), ('max_steps', '已达到本轮最多 1 步的上限。'))
        self.assertEqual(events[-1].status, 'incomplete')

    async def test_cancel_stops_a_running_tool(self):
        seen = []
        async def lookup(context, args):
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                seen.append('cancelled')
                raise
        fake = FakeDashScope(call('call_1', {'order_id': 'A-7'}), answer('unused'))
        turn = Turn(fake.model(), 'Where?', tools=[order_tool(lookup)])
        events = await asyncio.wait_for(
            collect(turn, lambda event: turn.cancel() if event.type == 'step.start' else None), 5)
        self.assertEqual(seen, ['cancelled'])
        self.assertEqual(len(fake.requests), 1)
        self.assertEqual(kinds(events)[-3:], ['step.end', 'usage', 'message.end'])
        self.assertEqual((events[-3].step_id, events[-3].status), ('call_1', 'cancelled'))
        self.assertEqual(events[-1].status, 'cancelled')
        self.assertNotIn('error', kinds(events))
        self.assertFalse(turn.steer('too late'))

    async def test_cancel_before_start(self):
        fake = FakeDashScope(answer('unused'))
        turn = Turn(fake.model(), 'Hi')
        turn.cancel()
        events = await collect(turn)
        self.assertEqual(kinds(events), ['message.start', 'usage', 'message.end'])
        self.assertEqual(events[-1].status, 'cancelled')
        self.assertEqual(fake.requests, [])

    async def test_steering_reaches_the_next_request(self):
        turn = None
        async def lookup(context, args):
            self.assertTrue(turn.steer('Also give the delivery date.'))
            return 'shipped'
        fake = FakeDashScope(call('call_1', {'order_id': 'A-7'}), answer('Shipped; arrives Friday.'))
        turn = Turn(fake.model(), 'Where is A-7?', tools=[order_tool(lookup)])
        events = await collect(turn)
        items = fake.requests[1]['body']['input']
        self.assertEqual(items[-1], {'role': 'user', 'content': 'Also give the delivery date.'})
        self.assertEqual(items[-2]['type'], 'function_call_output')
        self.assertEqual(events[-1].status, 'completed')

    async def test_steering_during_the_answer_starts_another_request(self):
        fake = FakeDashScope(answer('A long answer.', 'resp_1'), answer('Short answer.', 'resp_2'))
        turn = Turn(fake.model(), 'Explain')
        sent = []
        def steer(event):
            if event.type == 'text.delta' and not sent:
                sent.append(turn.steer('Shorter, please.'))
        events = await collect(turn, steer)
        self.assertEqual(sent, [True])
        self.assertEqual(len(fake.requests), 2)
        self.assertFalse(turn.steer('after the end'))
        items = fake.requests[1]['body']['input']
        self.assertEqual(items[-2], {'role': 'assistant', 'content': 'A long answer.'})
        self.assertEqual(items[-1], {'role': 'user', 'content': 'Shorter, please.'})
        self.assertEqual(''.join(event.text for event in of(events, 'text.delta')), 'A long answer.Short answer.')

    async def test_budget_stops_before_the_next_request(self):
        async def lookup(context, args):
            return 'shipped'
        price = ModelPrice(input=Decimal('1000'), output=Decimal('1000'), tool_request={'web_search': Decimal('0.004')})
        fake = FakeDashScope(call('call_1', {'order_id': 'A-7'}), answer('unused'))
        events = await collect(Turn(fake.model(), 'Where?', tools=[order_tool(lookup)], price=price,
                                    limits=TurnLimits(turn_cost_cap=Decimal('0.01'))))
        self.assertEqual(len(fake.requests), 1)
        error = of(events, 'error')[0]
        self.assertEqual((error.code, error.message), ('budget_exceeded', '本轮费用已达到上限（0.01 CNY）。'))
        usage = of(events, 'usage')[0]
        self.assertEqual((usage.cost, usage.currency), (0.017, 'CNY'))
        self.assertEqual(events[-1].status, 'incomplete')

    def test_price_counts_cached_tokens_and_tool_requests(self):
        from pydantic_ai.usage import RequestUsage
        price = ModelPrice(input=Decimal('2'), output=Decimal('8'), cached_input=Decimal('0.5'),
                           tool_request={'web_search': Decimal('0.004')})
        usage = RequestUsage(input_tokens=1_000_000, output_tokens=500_000, cache_read_tokens=200_000,
                             details={'web_search_requests': 3})
        self.assertEqual(price.cost(usage), Decimal('1.6') + Decimal('0.1') + Decimal('4') + Decimal('0.012'))


class ApprovalTests(unittest.IsolatedAsyncioTestCase):
    async def test_approved_step_runs(self):
        ran = []
        async def lookup(context, args):
            ran.append(args.order_id)
            return 'shipped'
        fake = FakeDashScope(call('call_1', {'order_id': 'A-7'}), answer('Shipped.'))
        tool = order_tool(lookup, approval='always', risk='paid',
                          estimate_cost=lambda args: CostEstimate(Decimal('0.50')))
        turn = Turn(fake.model(), 'Where?', tools=[tool])
        decisions = []

        def on_event(event):
            if event.type == 'approval.required':
                with self.assertRaises(ValueError):  # A plain approval offers no scope.
                    turn.decide(event.approval_id, True, 'session')
                decisions.append(turn.decide(event.approval_id, True))

        events = await asyncio.wait_for(collect(turn, on_event), 5)
        self.assertEqual(kinds(events)[1:4], ['step.start', 'approval.required', 'step.end'])
        approval = events[2]
        self.assertEqual((approval.step_id, approval.tool, approval.choices), ('call_1', 'lookup_order', None))
        self.assertIn('A-7', approval.arguments_summary)
        self.assertEqual(approval.cost_estimate, ev.CostEstimate(amount=0.5, currency='CNY'))
        self.assertEqual(decisions, ['once'])
        self.assertEqual(ran, ['A-7'])
        self.assertEqual(events[3].status, 'completed')

    async def test_declined_step_tells_the_model(self):
        ran = []
        async def lookup(context, args):
            ran.append(args.order_id)
        fake = FakeDashScope(call('call_1', {'order_id': 'A-7'}), answer('Understood, I did not look it up.'))
        turn = Turn(fake.model(), 'Where?', tools=[order_tool(lookup, approval='always')])
        events = await asyncio.wait_for(collect(
            turn, lambda event: turn.decide(event.approval_id, False) if event.type == 'approval.required' else None), 5)
        end = of(events, 'step.end')[0]
        self.assertEqual((end.status, end.summary), ('declined', '已拒绝执行此步骤'))
        self.assertEqual(ran, [])
        self.assertIn('用户拒绝了此操作。', outputs(fake.requests[1])[0]['output'])
        self.assertEqual(events[-1].status, 'completed')
        self.assertIsNone(turn.decide('apr_unknown', True))

    async def test_once_policy_asks_only_the_first_time(self):
        async def lookup(context, args):
            return 'shipped'
        approved = set()
        fake = FakeDashScope(call('call_1', {'order_id': 'A-7'}), call('call_2', {'order_id': 'A-8'}), answer('Both shipped.'))
        turn = Turn(fake.model(), 'Two orders', tools=[order_tool(lookup, approval='once')], approved_tools=approved)
        events = await asyncio.wait_for(collect(
            turn, lambda event: turn.decide(event.approval_id, True) if event.type == 'approval.required' else None), 5)
        self.assertEqual(len(of(events, 'approval.required')), 1)
        self.assertEqual(approved, {'lookup_order'})

    async def test_unanswered_approval_times_out_as_declined(self):
        async def lookup(context, args):
            return 'shipped'
        fake = FakeDashScope(call('call_1', {'order_id': 'A-7'}), answer('Not looked up.'))
        events = await collect(Turn(fake.model(), 'Where?', tools=[order_tool(lookup, approval='always')],
                                    limits=TurnLimits(approval_timeout=0.05)))
        self.assertEqual(of(events, 'step.end')[0].status, 'declined')

    async def test_a_running_tool_can_ask_and_its_timeout_waits_for_the_answer(self):
        async def lookup(context, args):
            await asyncio.sleep(0.05)
            await context.approve(f'Open the archive for {args.order_id}?')
            await asyncio.sleep(0.05)
            return 'archived'
        fake = FakeDashScope(call('call_1', {'order_id': 'A-7'}), answer('It was archived.'))
        turn = Turn(fake.model(), 'Where?', tools=[order_tool(lookup, timeout=0.3)])

        def on_event(event):
            if event.type == 'approval.required':  # The user takes longer than the tool's timeout.
                asyncio.get_running_loop().call_later(0.5, turn.decide, event.approval_id, True)

        events = await asyncio.wait_for(collect(turn, on_event), 5)
        self.assertEqual(kinds(events)[1:4], ['step.start', 'approval.required', 'step.end'])
        approval = events[2]
        self.assertEqual((approval.step_id, approval.tool, approval.arguments_summary, approval.cost_estimate),
                         ('call_1', 'lookup_order', 'Open the archive for A-7?', None))
        self.assertEqual(events[3].status, 'completed')
        self.assertEqual(events[-1].status, 'completed')

    async def test_the_timeout_runs_on_after_the_answer(self):
        async def lookup(context, args):
            await context.approve('Go on?')
            await asyncio.sleep(2)
        fake = FakeDashScope(call('call_1', {'order_id': 'A-7'}), answer('It took too long.'))
        turn = Turn(fake.model(), 'Where?', tools=[order_tool(lookup, timeout=0.2)])
        events = await asyncio.wait_for(collect(
            turn, lambda event: turn.decide(event.approval_id, True) if event.type == 'approval.required' else None), 5)
        end = of(events, 'step.end')[0]
        self.assertEqual(end.status, 'failed')
        self.assertIn('0.2', end.summary)

    async def test_declined_while_running_is_not_a_failure(self):
        states = []
        async def lookup(context, args):
            states.append(context.turn_state)
            context.turn_state[args.order_id] = True
            await context.approve(f'Open {args.order_id}?')
            return 'opened'
        fake = FakeDashScope(call('call_1', {'order_id': 'A-7'}), call('call_2', {'order_id': 'A-8'}),
                             call('call_3', {'order_id': 'A-9'}), answer('Not opened.'))
        turn = Turn(fake.model(), 'Where?', tools=[order_tool(lookup)])
        events = await asyncio.wait_for(collect(
            turn, lambda event: turn.decide(event.approval_id, False) if event.type == 'approval.required' else None), 5)
        self.assertEqual([(end.status, end.summary) for end in of(events, 'step.end')], [('declined', '已拒绝执行此步骤')] * 3)
        self.assertIn('用户拒绝了此操作。', outputs(fake.requests[1])[0]['output'])
        self.assertEqual(events[-1].status, 'completed')  # Three in a row, and the turn still ends normally.
        self.assertTrue(states[0] is states[1] is states[2])  # One state for the whole turn.
        self.assertEqual(states[0], {'A-7': True, 'A-8': True, 'A-9': True})

    async def test_a_running_tool_can_offer_always_and_this_session(self):
        saved = []

        async def lookup(context, args):
            def save():
                saved.append(args.order_id)
                if args.order_id == 'A-9':
                    raise OSError('The disk is full.')
                return args.order_id != 'A-8'

            decision = await context.approve(f'Open {args.order_id}?', choices=('session', 'always', 'forever'), always=save)
            context.session_state.setdefault('opened', []).append((args.order_id, decision))
            return decision

        session = {}
        fake = FakeDashScope(*(call(f'call_{index}', {'order_id': f'A-{index}'}) for index in (7, 8, 9, 10)), answer('Opened.'))
        turn = Turn(fake.model(), 'Open them', tools=[order_tool(lookup)], session_state=session)
        scopes, decisions = ['always', 'always', 'always', None], []

        def on_event(event):
            if event.type == 'approval.required':
                decisions.append(turn.decide(event.approval_id, True, scopes.pop(0)))

        with self.assertLogs('agent.engine', 'ERROR') as logged:
            events = await asyncio.wait_for(collect(turn, on_event), 5)
        self.assertEqual([item.choices for item in of(events, 'approval.required')], [['always', 'session']] * 4)
        # Saving A-8 returned False and saving A-9 raised: both count for this session. No scope means this session.
        self.assertEqual(decisions, ['always', 'session', 'session', 'session'])
        self.assertEqual(saved, ['A-7', 'A-8', 'A-9'])
        self.assertIn('The disk is full.', logged.output[0])
        self.assertEqual(session['opened'], list(zip(['A-7', 'A-8', 'A-9', 'A-10'], decisions)))
        self.assertEqual([end.status for end in of(events, 'step.end')], ['completed'] * 4)
        # The next turn of the conversation keeps the state.
        seen = []

        async def peek(context, args):
            seen.append(context.session_state)

        fake = FakeDashScope(call('call_1', {'order_id': 'A-7'}), answer('Seen.'))
        await collect(Turn(fake.model(), 'Again', tools=[order_tool(peek)], session_state=session))
        self.assertIs(seen[0], session)

    async def test_an_answer_the_card_does_not_offer_is_refused(self):
        async def lookup(context, args):
            with self.assertRaises(ValueError):  # Without "session" there is nothing to fall back on.
                await context.approve('Always?', choices=('always',))
            return await context.approve('Go on?', choices=('session',))

        fake = FakeDashScope(call('call_1', {'order_id': 'A-7'}), answer('Done.'))
        turn = Turn(fake.model(), 'Where?', tools=[order_tool(lookup)])
        decisions = []

        def on_event(event):
            if event.type == 'approval.required':
                with self.assertRaises(ValueError):
                    turn.decide(event.approval_id, True, 'always')
                decisions.append(turn.decide(event.approval_id, True, 'session'))
                decisions.append(turn.decide(event.approval_id, False))  # Already answered.

        events = await asyncio.wait_for(collect(turn, on_event), 5)
        self.assertEqual([(item.arguments_summary, item.choices) for item in of(events, 'approval.required')],
                         [('Go on?', ['session'])])
        self.assertEqual(decisions, ['session', None])
        self.assertEqual(of(events, 'step.end')[0].status, 'completed')

    async def test_tool_notes_join_the_instructions_once(self):
        async def lookup(context, args):
            return 'shipped'
        def note(lang):
            return 'Orders are private.' if lang == 'en-US' else '订单是私密的。'
        tools = [order_tool(lookup, instructions=note),
                 ToolSpec('cancel_order', {'en-US': 'Cancelling'}, parameters=OrderArgs, handler=lookup, instructions=note),
                 ToolSpec('quiet', {'en-US': 'Quiet'}, parameters=OrderArgs, handler=lookup, instructions=lambda lang: None)]
        fake = FakeDashScope(answer('OK.'), answer('OK.'))
        await collect(Turn(fake.model(), 'Hi', tools=tools, instructions='Be brief.', lang='en-US'))
        self.assertEqual(fake.requests[0]['body']['instructions'], 'Be brief.\n\nOrders are private.')
        await collect(Turn(fake.model(), 'Hi', tools=tools))
        self.assertEqual(fake.requests[1]['body']['instructions'], '订单是私密的。')


class ProtocolTests(unittest.TestCase):
    def test_every_event_type_encodes_and_validates(self):
        samples = [
            ev.MessageStart(message_id='msg_1'), ev.MessageEnd(message_id='msg_1', status='completed'),
            ev.TextDelta(text='遐蝶'), ev.ReasoningDelta(text='…'),
            ev.StepStart(step_id='s1', tool='web_search', label='正在联网搜索', input={'q': 1}),
            ev.StepProgress(step_id='s1', progress=0.5, detail='half'),
            ev.StepEnd(step_id='s1', status='completed', summary='Done', citations=['c1'], artifacts=['a1'], output=[1]),
            ev.ApprovalRequired(approval_id='apr_1', step_id='s1', tool='generate_video', arguments_summary='{}',
                                cost_estimate=ev.CostEstimate(amount=1.5)),
            ev.Citation(id='c1', source_type='web', title='a', url='https://a.example'),
            ev.Artifact(artifact_id='a1', kind='image', uri='https://img.example/1.jpg'),
            ev.Usage(input_tokens=1, output_tokens=2), ev.Error(code='internal', message='x'),
        ]
        self.assertEqual(sorted(event.type for event in samples), sorted(EVENT_TYPES))
        for event in samples:
            frame = encode_sse(event)
            name_line, data_line, *_ = frame.split('\n')
            self.assertEqual(name_line, f'event: {event.type}')
            self.assertTrue(frame.endswith('\n\n'))
            self.assertEqual(EVENT_ADAPTER.validate_json(data_line.removeprefix('data: ')), event)
        self.assertIn('遐蝶', encode_sse(samples[2]))
        folder = ev.ApprovalRequired(approval_id='apr_2', step_id='s2', tool='read_file', arguments_summary='读取 D:\\资料',
                                     choices=['always', 'session'])
        self.assertEqual(EVENT_ADAPTER.validate_json(encode_sse(folder).split('\n')[1].removeprefix('data: ')), folder)
        with self.assertRaises(ValueError):
            ev.ApprovalRequired(approval_id='apr_3', step_id='s3', tool='read_file', arguments_summary='', choices=['forever'])
        self.assertEqual(set(event_schema()['discriminator']['mapping']), set(EVENT_TYPES))

    def test_unknown_fields_are_rejected(self):
        with self.assertRaises(ValueError):
            EVENT_ADAPTER.validate_python({'type': 'text.delta', 'text': 'x', 'extra': 1})


class RegistryTests(unittest.TestCase):
    def test_default_selection_and_requirements(self):
        registry = default_registry()
        self.assertEqual([tool.name for tool in registry.select(None)],
                         ['web_search', 'web_extract', 'run_code', 'search_images'])
        self.assertEqual([tool.name for tool in registry.select(None, has_image=True)][-1], 'find_similar_image')
        self.assertEqual([tool.name for tool in registry.select(['web_extract'])], ['web_search', 'web_extract'])
        self.assertEqual(registry.select([]), [])
        with self.assertRaises(KeyError):
            registry.select(['generate_video'])
        with self.assertRaises(ValueError):
            registry.select(['find_similar_image'])

    def test_every_builtin_tool_has_labels_and_a_renderer(self):
        for tool in BUILTIN_TOOLS:
            self.assertTrue(tool.native and tool.render, tool.name)
            for lang in ('zh-CN', 'en-US'):
                self.assertNotEqual(tool.label(lang), tool.name)
                self.assertNotEqual(tool.title(lang), tool.name)

    def test_specs_are_checked(self):
        async def handler(context, args):
            return None
        with self.assertRaises(ValueError):
            ToolSpec('both', {}, native='web_search', handler=handler, parameters=OrderArgs)
        with self.assertRaises(ValueError):
            ToolSpec('no_schema', {}, handler=handler)
        registry = ToolRegistry()
        with self.assertRaises(ValueError):
            registry.add(BUILTIN_TOOLS[1])  # web_extract needs web_search first


def parse_sse(body):
    return [EVENT_ADAPTER.validate_json(line.removeprefix('data: '))
            for line in body.splitlines() if line.startswith('data: ')]


class ApiTests(unittest.TestCase):
    def make_client(self, fake, api_key='offline-test-key', file_store=None):
        def runtime(module):
            self.assertEqual(module, 'agent')
            return {'api_key': api_key, 'model': 'qwen4-35b-a3b', 'base_url': DEFAULT_BASE_URL}
        app = FastAPI()
        app.include_router(agent_router(runtime, file_store or {}, instructions='Be brief.',
                                        model_factory=lambda route: fake.model(route['model'])))
        return TestClient(app)

    def test_turn_streams_protocol_events(self):
        fake = FakeDashScope(answer('Hello.'))
        with self.make_client(fake) as client:
            with client.stream('POST', '/api/v1/agent', json={
                    'messages': [{'role': 'user', 'content': 'Hi'}], 'tools': [], 'thinking': False}) as response:
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.headers['content-type'].startswith('text/event-stream'))
                events = parse_sse(''.join(response.iter_text()))
        self.assertEqual(kinds(events), ['message.start', 'text.delta', 'usage', 'message.end'])
        body = fake.requests[0]['body']
        self.assertEqual((body['model'], body['instructions']), ('qwen4-35b-a3b', f'Be brief.\n\n今天是 {date.today().isoformat()}。'))
        self.assertNotIn('tools', body)

    def test_bad_requests(self):
        fake = FakeDashScope()
        with self.make_client(fake) as client:
            user = [{'role': 'user', 'content': 'Hi'}]
            self.assertEqual(client.post('/api/v1/agent', json={'messages': user, 'tools': ['nope']}).status_code, 400)
            self.assertEqual(client.post('/api/v1/agent', json={'messages': [{'role': 'assistant', 'content': 'Hi'}]}).status_code, 400)
            self.assertEqual(client.post('/api/v1/agent', json={'messages': user, 'files': ['missing']}).status_code, 404)
            self.assertEqual(client.post('/api/v1/agent', json={'messages': user, 'tools': ['find_similar_image']}).status_code, 400)
            self.assertEqual(client.post('/api/v1/agent/msg_unknown/cancel').status_code, 404)
            self.assertEqual(client.post('/api/v1/agent/msg_unknown/steer', json={'text': 'x'}).status_code, 404)
            self.assertEqual(client.post('/api/v1/agent/msg_unknown/approvals/apr_1', json={'approved': True}).status_code, 404)
        with self.make_client(fake, api_key='') as client:
            self.assertEqual(client.post('/api/v1/agent', json={'messages': [{'role': 'user', 'content': 'Hi'}]}).status_code, 400)
        self.assertEqual(fake.requests, [])

    def test_protocol_lists_events_and_tools(self):
        with self.make_client(FakeDashScope()) as client:
            protocol = client.get('/api/v1/agent/protocol', params={'lang': 'en-US'}).json()
        self.assertEqual(protocol['version'], 1)
        self.assertEqual(protocol['events'], list(EVENT_TYPES))
        self.assertEqual([tool['name'] for tool in protocol['tools']],
                         ['web_search', 'web_extract', 'run_code', 'search_images', 'find_similar_image'])
        self.assertEqual(protocol['tools'][0]['label'], 'Searching the web')


if __name__ == '__main__':
    unittest.main()
