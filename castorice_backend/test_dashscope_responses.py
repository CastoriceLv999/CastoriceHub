"""Offline tests for the DashScope Responses model adapter.

A fake DashScope server (httpx.MockTransport) answers every request, so no network or API
quota is used. The events and item shapes follow what the live API sent in the 2026-12-16
spike; the contents are made up.
"""
import json
import unittest

import httpx
from pydantic_ai import Agent
from pydantic_ai.capabilities import NativeTool
from pydantic_ai.exceptions import ModelAPIError, ModelHTTPError
from pydantic_ai.messages import (
    BinaryContent,
    ModelRequest,
    ModelResponse,
    NativeToolCallPart,
    NativeToolReturnPart,
    PartStartEvent,
    TextPart,
    ThinkingPart,
    UserPromptPart,
)
from pydantic_ai.models import ModelRequestParameters

from providers.dashscope_responses import DashScopeBuiltinTool, DashScopeResponsesModel, _iter_sse

USAGE = {
    'input_tokens': 12,
    'output_tokens': 5,
    'total_tokens': 17,
    'input_tokens_details': {'cached_tokens': 2},
    'output_tokens_details': {'reasoning_tokens': 3},
}


def sse(*events, done=True):
    body = ''.join(f"event: {event['type']}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n" for event in events)
    return body + ('data: [DONE]\n\n' if done else '')


def created(response_id='resp_1'):
    return {'type': 'response.created', 'response': {'id': response_id, 'status': 'in_progress'}}


def completed(response_id='resp_1', usage=USAGE, status='completed', tool_usage=None):
    response = {'id': response_id, 'status': status, 'usage': usage, 'tool_usage': tool_usage or {}}
    return {'type': 'response.completed', 'response': response}


def builtin_events(started, finished):
    """A built-in tool call as DashScope streams it: the started item, then the finished one."""
    return [{'type': 'response.output_item.added', 'item': started},
            {'type': f"response.{started['type']}.in_progress", 'item_id': started['id']},
            {'type': 'response.output_item.done', 'item': finished}]


def text_events(item_id, *chunks):
    events = [{'type': 'response.output_item.added', 'item': {'id': item_id, 'type': 'message', 'role': 'assistant', 'content': []}}]
    events += [{'type': 'response.output_text.delta', 'item_id': item_id, 'content_index': 0, 'delta': chunk} for chunk in chunks]
    events.append({'type': 'response.output_item.done', 'item': {
        'id': item_id, 'type': 'message', 'role': 'assistant', 'status': 'completed',
        'content': [{'type': 'output_text', 'text': ''.join(chunks)}]}})
    return events


class FakeDashScope:
    """Answers each request with the next queued response and records the JSON bodies."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append({'url': str(request.url), 'headers': request.headers, 'body': json.loads(request.content)})
        status, payload = self.responses.pop(0)
        if isinstance(payload, str):
            return httpx.Response(status, headers={'content-type': 'text/event-stream'}, content=payload.encode())
        return httpx.Response(status, json=payload)

    def model(self, name='qwen4-35b-a3b', **kwargs):
        client = httpx.AsyncClient(transport=httpx.MockTransport(self))
        return DashScopeResponsesModel(name, api_key='offline-test-key', http_client=client, **kwargs)


async def run_events(agent, prompt, **kwargs):
    async with agent.run_stream_events(prompt, **kwargs) as run:
        events = [event async for event in run]
    return events, run.result


class StreamingTests(unittest.IsolatedAsyncioTestCase):
    async def test_streams_reasoning_and_text(self):
        fake = FakeDashScope((200, sse(
            created(),
            {'type': 'response.reasoning_text.delta', 'item_id': 'rs_1', 'delta': 'Checking '},
            {'type': 'response.reasoning_text.delta', 'item_id': 'rs_1', 'delta': 'the question.'},
            *text_events('msg_1', 'Hello, ', 'Trailblazer.'),
            completed(),
        )))
        agent = Agent(fake.model(), instructions='Answer briefly.')
        events, result = await run_events(agent, 'Hi', model_settings={'dashscope_enable_thinking': True})

        self.assertEqual(result.output, 'Hello, Trailblazer.')
        request = fake.requests[0]
        self.assertTrue(request['url'].endswith('/compatible-mode/v1/responses'))
        self.assertEqual(request['headers']['authorization'], 'Bearer offline-test-key')
        body = request['body']
        self.assertEqual(body['model'], 'qwen4-35b-a3b')
        self.assertTrue(body['stream'])
        self.assertTrue(body['enable_thinking'])
        self.assertEqual(body['instructions'], 'Answer briefly.')
        self.assertEqual(body['input'], [{'role': 'user', 'content': 'Hi'}])
        self.assertNotIn('tools', body)

        response = result.all_messages()[-1]
        self.assertIsInstance(response, ModelResponse)
        thinking = [part for part in response.parts if isinstance(part, ThinkingPart)]
        self.assertEqual(thinking[0].content, 'Checking the question.')
        self.assertEqual(response.provider_response_id, 'resp_1')
        self.assertEqual(response.finish_reason, 'stop')
        self.assertEqual((response.usage.input_tokens, response.usage.output_tokens), (12, 5))
        self.assertEqual(response.usage.cache_read_tokens, 2)

    async def test_function_tool_round_trip(self):
        call_item = {'id': 'fc_1', 'type': 'function_call', 'call_id': 'call_1', 'name': 'lookup_order', 'arguments': ''}
        fake = FakeDashScope(
            (200, sse(
                created('resp_1'),
                {'type': 'response.output_item.added', 'item': call_item},
                {'type': 'response.function_call_arguments.delta', 'item_id': 'fc_1', 'delta': '{"order_id": '},
                {'type': 'response.function_call_arguments.delta', 'item_id': 'fc_1', 'delta': '"A-7"}'},
                {'type': 'response.output_item.done', 'item': {**call_item, 'arguments': '{"order_id": "A-7"}', 'status': 'completed'}},
                completed('resp_1'),
            )),
            (200, sse(created('resp_2'), *text_events('msg_2', 'Order A-7 ships tomorrow.'), completed('resp_2'))),
        )
        calls = []

        def lookup_order(order_id: str) -> str:
            """Look up an order's delivery date."""
            calls.append(order_id)
            return 'Ships tomorrow'

        agent = Agent(fake.model(), tools=[lookup_order])
        _, result = await run_events(agent, 'Where is order A-7?')

        self.assertEqual(calls, ['A-7'])
        self.assertEqual(result.output, 'Order A-7 ships tomorrow.')
        first, second = (request['body'] for request in fake.requests)
        tool = first['tools'][0]
        self.assertEqual((tool['type'], tool['name']), ('function', 'lookup_order'))
        self.assertEqual(tool['description'], "Look up an order's delivery date.")
        self.assertIn('order_id', tool['parameters']['properties'])
        call, output = second['input'][1], second['input'][2]
        self.assertEqual(call['type'], 'function_call')
        self.assertEqual((call['call_id'], call['name']), ('call_1', 'lookup_order'))
        self.assertEqual(json.loads(call['arguments']), {'order_id': 'A-7'})
        self.assertEqual((output['type'], output['call_id']), ('function_call_output', 'call_1'))
        self.assertIn('Ships tomorrow', output['output'])

    async def test_builtin_tool_items_become_native_parts(self):
        arguments = json.dumps({'queries': ['blue butterfly']})
        started = {'id': 'msg_img', 'type': 'web_search_image_call', 'name': 'web_search_image',
                   'arguments': arguments, 'status': 'in_progress'}
        done_item = {**started, 'status': 'completed',
                     'output': json.dumps([{'title': 'Butterfly', 'url': 'https://example.com/b.png'}])}
        fake = FakeDashScope((200, sse(
            created(),
            *builtin_events(started, done_item),
            *text_events('msg_1', 'Here are some images.'),
            completed(tool_usage={'web_search_image': {'num_requests': 1}}),
        )))
        agent = Agent(fake.model(), capabilities=[NativeTool(DashScopeBuiltinTool(name='web_search_image'))])
        events, result = await run_events(agent, 'Find butterfly pictures')

        self.assertEqual(fake.requests[0]['body']['tools'], [{'type': 'web_search_image'}])
        starts = [event.part for event in events if isinstance(event, PartStartEvent)]
        self.assertEqual(starts[0].provider_details['status'], 'in_progress')
        self.assertEqual(starts[0].args, {'arguments': {'queries': ['blue butterfly']}})
        response = result.all_messages()[-1]
        call = next(part for part in response.parts if isinstance(part, NativeToolCallPart))
        returned = next(part for part in response.parts if isinstance(part, NativeToolReturnPart))
        self.assertEqual(call.tool_name, 'web_search_image')
        self.assertEqual(call.args, {'arguments': {'queries': ['blue butterfly']}})
        self.assertEqual(call.provider_details['raw_item'], done_item)
        self.assertEqual(returned.content, [{'title': 'Butterfly', 'url': 'https://example.com/b.png'}])
        self.assertEqual(response.usage.details['web_search_image_requests'], 1)
        self.assertEqual(result.output, 'Here are some images.')

        # A follow-up turn sends the earlier search back as an input item, unless that is turned off.
        fake.responses += [(200, sse(*text_events('msg_2', 'Sure.'), completed())),
                           (200, sse(*text_events('msg_3', 'Sure.'), completed()))]
        await run_events(agent, 'Thanks', message_history=result.all_messages())
        self.assertIn(done_item, fake.requests[1]['body']['input'])
        await run_events(agent, 'Thanks', message_history=result.all_messages(),
                         model_settings={'dashscope_replay_builtin_items': False})
        self.assertNotIn(done_item, fake.requests[2]['body']['input'])

    async def test_web_search_keeps_queries_and_returns_sources(self):
        started = {'id': 'ws_1', 'type': 'web_search_call', 'status': 'in_progress',
                   'action': {'type': 'search', 'queries': ['latest Python version']}}
        sources = [{'type': 'url', 'url': 'https://www.python.org/downloads/'}]
        finished = {'id': 'ws_1', 'type': 'web_search_call', 'status': 'completed', 'action': {'sources': sources}}
        fake = FakeDashScope((200, sse(
            created(), *builtin_events(started, finished), *text_events('msg_1', 'Python 3.15.'),
            completed(tool_usage={'web_search': {'num_requests': 1}}),
        )))
        agent = Agent(fake.model(), capabilities=[NativeTool(DashScopeBuiltinTool(name='web_search'))])
        _, result = await run_events(agent, 'Latest Python?')

        response = result.all_messages()[-1]
        call = next(part for part in response.parts if isinstance(part, NativeToolCallPart))
        returned = next(part for part in response.parts if isinstance(part, NativeToolReturnPart))
        self.assertEqual(call.args, {'action': {'type': 'search', 'queries': ['latest Python version']}})
        self.assertEqual(returned.content, sources)
        self.assertEqual(response.usage.details, {'web_search_requests': 1})

    async def test_code_interpreter_turns_thinking_on_and_returns_outputs(self):
        started = {'id': 'msg_code', 'type': 'code_interpreter_call', 'code': 'print(6*7)', 'container_id': '', 'status': 'in_progress'}
        outputs = [{'type': 'logs', 'logs': '42\n'}]
        finished = {**started, 'container_id': 'msg_code', 'status': 'completed', 'outputs': outputs}
        fake = FakeDashScope((200, sse(*builtin_events(started, finished), *text_events('msg_1', '42'), completed())))
        agent = Agent(fake.model(), capabilities=[NativeTool(DashScopeBuiltinTool(name='code_interpreter'))])
        _, result = await run_events(agent, 'Compute 6*7', model_settings={'dashscope_enable_thinking': False})

        self.assertTrue(fake.requests[0]['body']['enable_thinking'])
        response = result.all_messages()[-1]
        call = next(part for part in response.parts if isinstance(part, NativeToolCallPart))
        returned = next(part for part in response.parts if isinstance(part, NativeToolReturnPart))
        self.assertEqual(call.args, {'code': 'print(6*7)'})
        self.assertEqual(returned.content, outputs)

    async def test_image_attachment_is_sent_as_input_image(self):
        fake = FakeDashScope((200, sse(*text_events('msg_1', 'A butterfly.'), completed())))
        agent = Agent(fake.model())
        await run_events(agent, ['What is this?', BinaryContent(data=b'png-bytes', media_type='image/png')])
        content = fake.requests[0]['body']['input'][0]['content']
        self.assertEqual(content[0], {'type': 'input_text', 'text': 'What is this?'})
        self.assertEqual(content[1], {'type': 'input_image', 'image_url': 'data:image/png;base64,cG5nLWJ5dGVz'})

    async def test_http_error_raises_model_http_error(self):
        fake = FakeDashScope((401, {'error': {'code': 'InvalidApiKey', 'message': 'Invalid API-key provided.'}}))
        agent = Agent(fake.model())
        with self.assertRaises(ModelHTTPError) as caught:
            await run_events(agent, 'Hi')
        self.assertEqual(caught.exception.status_code, 401)

    async def test_failed_stream_raises_model_api_error(self):
        fake = FakeDashScope((200, sse(created(), {
            'type': 'response.failed',
            'response': {'id': 'resp_1', 'status': 'failed', 'error': {'code': 'InternalError', 'message': 'Upstream failure'}},
        })))
        agent = Agent(fake.model())
        with self.assertRaises(ModelAPIError) as caught:
            await run_events(agent, 'Hi')
        self.assertIn('Upstream failure', str(caught.exception))


class NonStreamingTests(unittest.IsolatedAsyncioTestCase):
    async def test_request_maps_output_and_usage(self):
        sources = [{'type': 'url', 'url': 'https://example.com/'}]
        fake = FakeDashScope((200, {
            'id': 'resp_9', 'status': 'completed', 'model': 'qwen4-35b-a3b', 'usage': USAGE,
            'tool_usage': {'web_search': {'num_requests': 1}},
            'output': [
                {'id': 'rs_1', 'type': 'reasoning', 'summary': [], 'content': [{'type': 'reasoning_text', 'text': 'Short.'}]},
                {'id': 'ws_1', 'type': 'web_search_call', 'status': 'completed', 'action': {'sources': sources}},
                {'id': 'msg_1', 'type': 'message', 'role': 'assistant', 'content': [{'type': 'output_text', 'text': 'Hi there.'}]},
            ],
        }))
        response = await fake.model().request(
            [ModelRequest(parts=[UserPromptPart('Hi')])], None, ModelRequestParameters()
        )
        self.assertFalse(fake.requests[0]['body']['stream'])
        self.assertEqual([type(part) for part in response.parts],
                         [ThinkingPart, NativeToolCallPart, NativeToolReturnPart, TextPart])
        self.assertEqual(response.parts[0].content, 'Short.')
        self.assertIsNone(response.parts[1].args)
        self.assertEqual(response.parts[2].content, sources)
        self.assertEqual(response.parts[3].content, 'Hi there.')
        self.assertEqual(response.finish_reason, 'stop')
        self.assertEqual(response.usage.output_tokens, 5)
        self.assertEqual(response.usage.details, {'web_search_requests': 1})


class EventStreamParserTests(unittest.IsolatedAsyncioTestCase):
    async def test_parses_comments_multiline_data_and_missing_done(self):
        response = httpx.Response(200, content=b': keep-alive\n\ndata: {"a": 1}\n\ndata: {"b":\ndata: 2}\n\n')
        events = [event async for event in _iter_sse(response, 'qwen4-35b-a3b')]
        self.assertEqual(events, [{'a': 1}, {'b': 2}])


if __name__ == '__main__':
    unittest.main()
