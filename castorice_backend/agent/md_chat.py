"""Text-only Chat Completions facade. Studio's external Agent mode uses the richer turns API."""
from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator
from typing import Any, Literal

from fastapi import HTTPException
from pydantic import BaseModel, Field, ValidationError

from .md_protocol import MDRequest
from .capabilities import CHAT_TOOLS

MODELS = ('castorice-agent', 'castorice-chat')


class ChatMessage(BaseModel):
    role: Literal['user', 'assistant', 'system', 'developer']
    content: str = Field(min_length=1, max_length=64_000)


class ChatRequest(BaseModel):
    model: Literal['castorice-agent', 'castorice-chat']
    messages: list[ChatMessage] = Field(min_length=1, max_length=100)
    stream: bool = False
    n: Literal[1] = 1
    tool_choice: Literal['auto', 'none'] | None = None
    # A standard client may advertise its own functions. They are never registered.
    tools: list[dict[str, Any]] | None = None

    def as_turn(self, request_id: str, route_id: str, allowed: set[str]) -> MDRequest:
        messages, context = [], []
        for msg in self.messages:
            if msg.role in ('system', 'developer'):
                context.append({'id': f'client{len(context)}', 'title': 'Client context', 'text': msg.content})
            else:
                messages.append(msg.model_dump())
        if self.messages[-1].role != 'user':
            raise HTTPException(422, '最后一条消息应为用户问题')
        tools = allowed & CHAT_TOOLS if self.model == 'castorice-agent' and self.tool_choice != 'none' else set()
        try:
            return MDRequest.model_validate(dict(request_id=request_id, route_id=route_id, space_id='compat',
                                                 session_id=request_id, messages=messages, context=context,
                                                 tools=sorted(tools)))
        except ValidationError:
            raise HTTPException(422, '请检查消息长度及请求标识') from None


def packet(value: dict[str, Any]) -> str:
    return 'data: ' + json.dumps(value, ensure_ascii=False, separators=(',', ':')) + '\n\n'


class ChatResult:
    def __init__(self, model: str, message_id: str) -> None:
        self.base = {'id': 'chatcmpl-' + message_id, 'created': int(time.time()), 'model': model}
        self.parts: list[str] = []
        self.usage: dict[str, int] = {}
        self.error: dict[str, str] | None = None
        self.status = 'failed'
        self.links: dict[str, str] = {}

    def chunk(self, delta: dict[str, str], finish: str | None = None) -> str:
        return packet({**self.base, 'object': 'chat.completion.chunk',
                       'choices': [{'index': 0, 'delta': delta, 'finish_reason': finish}]})

    async def collect(self, events: AsyncIterator[Any]) -> AsyncIterator[str]:
        yield self.chunk({'role': 'assistant'})
        async for event in events:
            if event.type == 'text.delta':
                self.parts.append(event.text)
                yield self.chunk({'content': event.text})
            elif event.type == 'citation' and event.url and event.url.startswith(('https://', 'http://')):
                self.links[event.id] = event.url
            elif event.type == 'usage':
                self.usage = {'prompt_tokens': event.input_tokens, 'completion_tokens': event.output_tokens,
                              'total_tokens': event.input_tokens + event.output_tokens}
            elif event.type == 'error':
                self.error = {'code': event.code, 'message': event.message}
            elif event.type == 'message.end':
                self.status = event.status
        if self.status != 'completed':
            self.error = self.error or {'code': self.status, 'message': 'Agent 未完成此次请求'}
            yield packet({'error': self.error})
        else:
            self.error = None
            if self.links:
                links = '\n\n' + '\n'.join(f'[{key}] {url}' for key, url in self.links.items())
                self.parts.append(links)
                yield self.chunk({'content': links})
            yield self.chunk({}, 'stop')
        yield 'data: [DONE]\n\n'

    def response(self) -> dict[str, Any]:
        if self.error:
            return {'error': self.error}
        return {**self.base, 'object': 'chat.completion', 'usage': self.usage, 'choices': [
            {'index': 0, 'message': {'role': 'assistant', 'content': ''.join(self.parts)}, 'finish_reason': 'stop'}]}
