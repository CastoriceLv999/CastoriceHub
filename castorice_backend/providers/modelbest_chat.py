"""OpenAI Chat Completions for MiniCPM. Only completed, structured function calls can run."""
from __future__ import annotations

import json
from contextlib import asynccontextmanager

import httpx
from pydantic_ai.exceptions import ModelAPIError, ModelHTTPError, UnexpectedModelBehavior, UserError
from pydantic_ai.messages import ModelRequest, ThinkingPart
from pydantic_ai.models import check_allow_model_requests

from .dashscope_responses import DashScopeResponsesModel, DashScopeStreamedResponse
from .modelbest import BASE, MODELS, VISION, detail


def content(value):
    if isinstance(value, str):
        return value
    return [dict(type='text', text=p['text']) if p['type'] == 'input_text' else
            dict(type='image_url', image_url={'url': p['image_url']}) for p in value]


class MiniStream(DashScopeStreamedResponse):
    @property
    def provider_name(self):
        return 'modelbest'


class ModelBestChatModel(DashScopeResponsesModel):
    service_name = 'ModelBest'
    stream_type = MiniStream

    def __init__(self, model_name, *, api_key, verified=False, http_client=None, catalog=False):
        if not catalog and model_name not in MODELS:
            raise ValueError('Unknown ModelBest model')
        self.verified = verified
        super().__init__(model_name, api_key=api_key, base_url=BASE, http_client=http_client,
                         profile={'supported_native_tools': frozenset()})

    @property
    def system(self):
        return 'modelbest'

    @classmethod
    def supported_native_tools(cls):
        return frozenset()

    @asynccontextmanager
    async def _client(self):
        if self._http_client is not None:
            yield self._http_client
            return
        async with httpx.AsyncClient(trust_env=False, follow_redirects=False) as client:
            yield client

    def _messages(self, messages, instructions):
        result = [dict(role='system', content=instructions)] if instructions else []
        pending = []
        for message in messages:
            if isinstance(message, ModelRequest):
                items = list(self._map_request(message))
                replies = {i['call_id']: i['output'] for i in items if i.get('type') == 'function_call_output'}
                if set(pending) != replies.keys() or len(pending) != len(replies):
                    raise UserError('Mismatched ModelBest tool results')
                result.extend(dict(role='tool', tool_call_id=key, content=replies[key]) for key in pending)
                pending = []
                for item in items:
                    if 'role' in item:
                        data = content(item['content'])
                        if self.model_name not in VISION and isinstance(data, list) and any(
                                p['type'] == 'image_url' for p in data):
                            raise UserError('Select a ModelBest vision model for images')
                        result.append(dict(role=item['role'], content=data))
            else:
                items = list(self._map_response(message, replay_builtin=False))
                assistant = dict(role='assistant', content='\n'.join(i['content'] for i in items if 'content' in i))
                calls = [dict(id=i['call_id'], type='function', function=dict(name=i['name'], arguments=i['arguments']))
                         for i in items if i.get('type') == 'function_call']
                if calls:
                    pending = [c['id'] for c in calls]
                    assistant['tool_calls'] = calls
                    reasoning = ''.join(p.content for p in message.parts if isinstance(p, ThinkingPart))
                    if reasoning:
                        assistant['reasoning_content'] = reasoning
                result.append(assistant)
        if pending:
            raise UserError('Missing ModelBest tool results')
        return result

    def _body(self, messages, settings, params):
        tools, _ = self._tools(settings, params)
        if self._builtin_tools(params) or (tools and not self.verified):
            raise UserError('ModelBest function calling has not been verified')
        body = dict(model=self.model_name, stream=True,
                    messages=self._messages(messages, self._instructions(messages, params)))
        if tools:
            body['tools'] = [dict(type='function', function={k:t[k] for k in ('name','parameters','description')})
                             for t in tools]
        if settings.get('max_tokens'):
            body['max_tokens'] = settings['max_tokens']
        return body

    @asynccontextmanager
    async def request_stream(self, messages, model_settings, model_request_parameters, run_context=None):
        check_allow_model_requests()
        settings, params = self.prepare_request(model_settings, model_request_parameters)
        body = self._body(messages, settings or {}, params)
        async with self._client() as client:
            async with client.stream('POST', self.base_url + '/chat/completions', json=body,
                                     headers=self._headers(settings or {}), timeout=180) as response:
                if response.status_code != 200:
                    raise ModelHTTPError(response.status_code, self.model_name, detail(response.status_code) if self.system=='modelbest' else '自定义平台请求失败')
                yield self.stream_type(model_request_parameters=params, _model_name=self.model_name, _provider_url=self.base_url,
                                 _events=events(response, {t['function']['name'] for t in body.get('tools', [])}),
                                 _close=response.aclose)

    async def request(self, messages, model_settings, model_request_parameters):
        async with self.request_stream(messages, model_settings, model_request_parameters) as stream:
            async for _ in stream:
                pass
            return stream.get()


async def events(response, allowed):
    calls, usage, finish = {}, {}, None
    done = False
    async for line in response.aiter_lines():
        if not line.startswith('data:'):
            continue
        payload = line[5:].strip()
        if payload == '[DONE]':
            done = True
            break
        data = json.loads(payload)
        if data.get('error'):
            raise ModelAPIError('ModelBest', 'ModelBest stream error')
        if data.get('usage'):
            reported = data['usage']
            usage = dict(input_tokens=reported.get('prompt_tokens', 0), output_tokens=reported.get('completion_tokens', 0))
        for choice in data.get('choices') or ():
            if finish or choice.get('index', 0) != 0:
                raise UnexpectedModelBehavior('Unexpected ModelBest choice')
            delta = choice.get('delta') or {}
            for key, kind in [('reasoning_content','reasoning_summary_text'), ('content','output_text')]:
                if delta.get(key):
                    yield dict(type='response.' + kind + '.delta', delta=delta[key], item_id=key)
            for item in delta.get('tool_calls') or ():
                index = item['index']
                if type(index) is not int or not 0 <= index < 32 or item.get('type', 'function') != 'function':
                    raise UnexpectedModelBehavior('Invalid tool call index')
                call = calls.setdefault(index, dict(id='', name='', arguments=''))
                fn = item.get('function') or {}
                if item.get('id'):
                    if call['id'] and call['id'] != item['id']:
                        raise UnexpectedModelBehavior('Changed tool call id')
                    call['id'] = item['id']
                call['name'] += fn.get('name') or ''
                call['arguments'] += fn.get('arguments') or ''
                if len(call['arguments']) > 128000:
                    raise UnexpectedModelBehavior('Tool arguments too long')
            finish = choice.get('finish_reason')
    if not done or finish not in ('stop', 'tool_calls', 'length') or bool(calls) != (finish == 'tool_calls'):
        raise UnexpectedModelBehavior('Incomplete ModelBest response')
    ordered = [calls[i] for i in sorted(calls)]
    if set(calls) != set(range(len(calls))) or len({c['id'] for c in ordered}) != len(ordered):
        raise UnexpectedModelBehavior('Invalid ModelBest tool list')
    for call in ordered:
        if not call['id'] or call['name'] not in allowed or not isinstance(json.loads(call['arguments']), dict):
            raise UnexpectedModelBehavior('Invalid ModelBest function call')
    for call in ordered:
        yield dict(type='response.output_item.added', item=dict(type='function_call', call_id=call['id'], **call))
    yield dict(type='response.incomplete' if finish == 'length' else 'response.completed',
               response=dict(status='incomplete' if finish == 'length' else 'completed', usage=usage))


class CompatibleStream(MiniStream):
    @property
    def provider_name(self):
        return 'openai_chat'


class CompatibleChat(ModelBestChatModel):
    service_name = 'OpenAI compatible'
    stream_type = CompatibleStream

    def __init__(self, model_name, *, api_key, base_url):
        from agent.platform_catalog import normalize
        self.verified = True
        DashScopeResponsesModel.__init__(self, model_name, api_key=api_key, base_url=normalize(base_url),
                                         profile={'supported_native_tools': frozenset()})

    @property
    def system(self):
        return 'openai_chat'

    @asynccontextmanager
    async def _client(self):
        from agent.platform_catalog import client
        async with client() as http:
            yield http

    def _body(self, messages, settings, params):
        data = super()._body(messages, settings, params)
        for msg in data['messages']:
            msg.pop('reasoning_content',None)
        return data
