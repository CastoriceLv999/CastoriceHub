"""Pydantic AI model for the DashScope Responses API (OpenAI-compatible mode).

DashScope's Responses API uses OpenAI's wire format and adds built-in tools of its own
(`web_extractor`, `web_search_image`, `image_search`). Pydantic AI's stock adapters reject
those tools and drop their result items, so this adapter speaks the wire format itself:

- Function tools (our Python tools) go out as `function` tools. Their calls come back as
  `ToolCallPart`s, and Pydantic AI runs them.
- DashScope built-in tools go out as `{"type": <name>}`. DashScope runs them during the
  response, and each result item comes back as a `NativeToolCallPart` plus a
  `NativeToolReturnPart`. The raw item is kept in `provider_details['raw_item']`.

Checked against the live API on 2026-12-16 with qwen4-35b-a3b:
function tools and built-in tools work in the same request, a finished built-in item is accepted
when it is sent back as input, and `previous_response_id` keeps conversation state.

Version note: written against pydantic-ai-slim 2.81.0, which requirements.txt pins. It uses
`resolve_tool_choice` from a private Pydantic AI module, so check this file when upgrading.
"""

from __future__ import annotations

import base64
import json
import warnings
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Iterable, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, ClassVar, Literal

import httpx
from pydantic_ai.exceptions import ModelAPIError, ModelHTTPError, UnexpectedModelBehavior, UserError
from pydantic_ai.messages import (
    BinaryContent,
    CachePoint,
    CompactionPart,
    FilePart,
    FinishReason,
    ImageUrl,
    InstructionPart,
    ModelMessage,
    ModelRequest,
    ModelResponse,
    ModelResponsePart,
    ModelResponseStreamEvent,
    NativeToolCallPart,
    NativeToolReturnPart,
    SystemPromptPart,
    TextContent,
    TextPart,
    ThinkingPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models import (
    Model,
    ModelRequestParameters,
    StreamedResponse,
    check_allow_model_requests,
    sendable_request_parts,
)
from pydantic_ai.models._tool_choice import resolve_tool_choice
from pydantic_ai.native_tools import AbstractNativeTool
from pydantic_ai.profiles import ModelProfile
from pydantic_ai.profiles.qwen import qwen_model_profile
from pydantic_ai.settings import ModelSettings
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.usage import RequestUsage

__all__ = (
    'BUILTIN_TOOL_NAMES',
    'DEFAULT_BASE_URL',
    'DashScopeBuiltinTool',
    'DashScopeResponsesModel',
    'DashScopeResponsesSettings',
    'DashScopeStreamedResponse',
)

DEFAULT_BASE_URL = 'https://dashscope.aliyuncs.com/compatible-mode/v1'
PROVIDER_NAME = 'dashscope'
DEFAULT_TIMEOUT = 120.0

BuiltinToolName = Literal['web_search', 'web_extractor', 'code_interpreter', 'web_search_image', 'image_search']
BUILTIN_TOOL_NAMES: tuple[str, ...] = (
    'web_search',
    'web_extractor',
    'code_interpreter',
    'web_search_image',
    'image_search',
)

# Fields of a built-in call item that describe what the tool was asked to do, as opposed to its
# result. They become the `args` of the `NativeToolCallPart`. Seen in live DashScope streams
# (2026-12-16): web_search_call `action.queries`, web_extractor_call `urls` and `goal`,
# code_interpreter_call `code`, web_search_image_call `arguments` (a JSON string).
_CALL_ARG_FIELDS = ('action', 'arguments', 'code', 'goal', 'input', 'queries', 'query', 'url', 'urls')
# Fields that hold a built-in call's result: web_extractor_call and web_search_image_call send
# `output` (text, or a JSON string), code_interpreter_call sends `outputs`. A finished
# web_search_call has no output field; it lists what it read in `action.sources`.
_CALL_OUTPUT_FIELDS = ('output', 'outputs', 'results')
_EMPTY = (None, '', [], {})


@dataclass(kw_only=True)
class DashScopeBuiltinTool(AbstractNativeTool):
    """A DashScope built-in tool, which DashScope itself runs during a response.

    Register it on an agent with `capabilities=[NativeTool(DashScopeBuiltinTool(name='web_search'))]`.
    """

    name: BuiltinToolName
    """The DashScope tool type, sent as `{"type": name}`."""

    kind: str = 'dashscope_builtin'
    """The kind of tool."""

    @property
    def unique_id(self) -> str:
        return f'{self.kind}:{self.name}'

    @property
    def label(self) -> str:
        return f'DashScope {self.name}'


class DashScopeResponsesSettings(ModelSettings, total=False):
    """Settings for `DashScopeResponsesModel`, on top of the generic `ModelSettings`."""

    dashscope_enable_thinking: bool
    """Send DashScope's `enable_thinking`. If unset, the generic `thinking` setting decides.

    A request that includes the `code_interpreter` tool always enables thinking: DashScope runs the
    code interpreter only in thinking mode (the current agent forces this as well).
    """

    dashscope_replay_builtin_items: bool
    """Send earlier built-in tool items (searches, extractions, code runs) back as input items.

    Default `True`, so later steps of a run still see the search results. DashScope accepted these
    items in the 2026-12-16 spike; turn this off if a model rejects them.
    """


class DashScopeResponsesModel(Model):
    """A Pydantic AI model that calls the DashScope Responses API directly over HTTP."""

    service_name: ClassVar[str] = 'DashScope'
    """Names the service in error messages."""

    unsupported_settings: ClassVar[frozenset[Any]] = frozenset(
        {
            'top_k',
            'seed',
            'presence_penalty',
            'frequency_penalty',
            'logit_bias',
            'stop_sequences',
            'max_retries',
            'service_tier',
            'citations',
        }
    )

    def __init__(
        self,
        model_name: str,
        *,
        api_key: str,
        base_url: str = DEFAULT_BASE_URL,
        http_client: httpx.AsyncClient | None = None,
        settings: ModelSettings | None = None,
        profile: ModelProfile | None = None,
    ) -> None:
        """Create the model.

        Args:
            model_name: The DashScope model, for example `qwen4-35b-a3b`.
            api_key: The DashScope API key. It is sent only in the `Authorization` header.
            base_url: The OpenAI-compatible base URL. Requests go to `{base_url}/responses`.
            http_client: A client to reuse. When omitted, each request opens and closes its own.
            settings: Default settings for every request.
            profile: Overrides for the Qwen profile Pydantic AI ships.
        """
        if not api_key:
            raise UserError('A DashScope API key is required.')
        self._model_name = model_name
        self._api_key = api_key
        self._base_url = base_url.rstrip('/')
        self._http_client = http_client
        base_profile = ModelProfile(**(qwen_model_profile(model_name) or {}))
        # Pydantic AI intersects the profile's native tools with the model's. The default profile
        # list was frozen before `DashScopeBuiltinTool` existed, so name it explicitly.
        base_profile['supported_native_tools'] = frozenset({DashScopeBuiltinTool})
        super().__init__(settings=settings, profile={**base_profile, **(profile or {})})

    @property
    def model_name(self) -> str:
        return self._model_name

    @property
    def system(self) -> str:
        return PROVIDER_NAME

    @property
    def base_url(self) -> str:
        return self._base_url

    @classmethod
    def supported_native_tools(cls) -> frozenset[type[AbstractNativeTool]]:
        return frozenset({DashScopeBuiltinTool})

    # ------------------------------------------------------------------ requests

    async def request(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
    ) -> ModelResponse:
        check_allow_model_requests()
        model_settings, model_request_parameters = self.prepare_request(model_settings, model_request_parameters)
        settings: DashScopeResponsesSettings = model_settings or {}  # type: ignore[assignment]
        body = self._build_body(messages, settings, model_request_parameters, stream=False)
        async with self._client() as client:
            try:
                response = await client.post(
                    self._url, json=body, headers=self._headers(settings), timeout=self._timeout(settings)
                )
            except httpx.HTTPError as exc:
                raise ModelAPIError(self._model_name, f'{self.service_name} request failed: {exc}') from exc
            if response.status_code >= 400:
                raise ModelHTTPError(response.status_code, self._model_name, _error_body(response.content))
            try:
                data = response.json()
            except ValueError as exc:
                raise UnexpectedModelBehavior(f'{self.service_name} returned a response that is not JSON.') from exc
        return self._process_response(data)

    @asynccontextmanager
    async def request_stream(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
        run_context: Any = None,
    ) -> AsyncGenerator[StreamedResponse]:
        check_allow_model_requests()
        model_settings, model_request_parameters = self.prepare_request(model_settings, model_request_parameters)
        settings: DashScopeResponsesSettings = model_settings or {}  # type: ignore[assignment]
        body = self._build_body(messages, settings, model_request_parameters, stream=True)
        async with self._client() as client:
            request = client.build_request(
                'POST',
                self._url,
                json=body,
                headers={**self._headers(settings), 'Accept': 'text/event-stream'},
                timeout=self._timeout(settings),
            )
            try:
                response = await client.send(request, stream=True)
            except httpx.HTTPError as exc:
                raise ModelAPIError(self._model_name, f'{self.service_name} request failed: {exc}') from exc
            try:
                if response.status_code >= 400:
                    raise ModelHTTPError(response.status_code, self._model_name, _error_body(await response.aread()))
                yield DashScopeStreamedResponse(
                    model_request_parameters=model_request_parameters,
                    _model_name=self._model_name,
                    _provider_url=self._base_url,
                    _events=_iter_sse(response, self._model_name, self.service_name),
                    _close=response.aclose,
                )
            finally:
                await response.aclose()

    @property
    def _url(self) -> str:
        return f'{self._base_url}/responses'

    @asynccontextmanager
    async def _client(self) -> AsyncIterator[httpx.AsyncClient]:
        if self._http_client is not None:
            yield self._http_client
            return
        async with httpx.AsyncClient() as client:
            yield client

    def _headers(self, settings: DashScopeResponsesSettings) -> dict[str, str]:
        headers = {'Authorization': f'Bearer {self._api_key}', 'Content-Type': 'application/json'}
        headers.update(settings.get('extra_headers') or {})
        return headers

    @staticmethod
    def _timeout(settings: DashScopeResponsesSettings) -> Any:
        return settings.get('timeout', DEFAULT_TIMEOUT)

    # ------------------------------------------------------------------ request body

    def _build_body(
        self,
        messages: list[ModelMessage],
        settings: DashScopeResponsesSettings,
        params: ModelRequestParameters,
        *,
        stream: bool,
    ) -> dict[str, Any]:
        if params.output_mode == 'native':
            raise UserError('DashScopeResponsesModel does not support native structured output yet.')
        body: dict[str, Any] = {
            'model': self._model_name,
            'input': self._map_messages(messages, settings),
            'stream': stream,
        }
        if instructions := self._instructions(messages, params):
            body['instructions'] = instructions

        tools, tool_choice = self._tools(settings, params)
        builtin_names = [tool.name for tool in self._builtin_tools(params)]
        tools.extend({'type': name} for name in builtin_names)
        if tools:
            body['tools'] = tools
            if tool_choice is not None:
                body['tool_choice'] = tool_choice
            if 'parallel_tool_calls' in settings:
                body['parallel_tool_calls'] = settings['parallel_tool_calls']

        thinking = settings.get('dashscope_enable_thinking')
        if thinking is None and params.thinking is not None:
            thinking = params.thinking is not False
        if 'code_interpreter' in builtin_names:
            thinking = True
        if thinking is not None:
            body['enable_thinking'] = bool(thinking)

        if 'max_tokens' in settings:
            body['max_output_tokens'] = settings['max_tokens']
        for key in ('temperature', 'top_p'):
            if key in settings:
                body[key] = settings[key]  # type: ignore[literal-required]
        body.update(settings.get('extra_body') or {})  # type: ignore[arg-type]
        return body

    def _instructions(self, messages: list[ModelMessage], params: ModelRequestParameters) -> str | None:
        parts = self._get_instruction_parts(messages, params)
        return InstructionPart.join(parts) if parts else None

    @staticmethod
    def _builtin_tools(params: ModelRequestParameters) -> list[DashScopeBuiltinTool]:
        tools: list[DashScopeBuiltinTool] = []
        for tool in params.native_tools:
            if not isinstance(tool, DashScopeBuiltinTool):
                raise UserError(f'DashScopeResponsesModel cannot send the native tool {type(tool).__name__}.')
            if tool.name not in BUILTIN_TOOL_NAMES:
                raise UserError(f'Unknown DashScope built-in tool {tool.name!r}.')
            tools.append(tool)
        return tools

    def _tools(
        self, settings: DashScopeResponsesSettings, params: ModelRequestParameters
    ) -> tuple[list[dict[str, Any]], str | None]:
        tool_defs = params.tool_defs
        if not tool_defs:
            return [], None
        resolved = resolve_tool_choice(settings, params)
        if isinstance(resolved, tuple):
            # DashScope can't target a function by name, so send only the allowed ones.
            mode, names = resolved
            tool_defs = {name: tool_def for name, tool_def in tool_defs.items() if name in names}
        else:
            mode = resolved
        tool_choice = {'auto': None, 'none': 'none', 'required': 'required'}[mode]
        return [_map_tool_definition(tool_def) for tool_def in tool_defs.values()], tool_choice

    # ------------------------------------------------------------------ history

    def _map_messages(self, messages: list[ModelMessage], settings: DashScopeResponsesSettings) -> list[dict[str, Any]]:
        replay_builtin = settings.get('dashscope_replay_builtin_items', True)
        items: list[dict[str, Any]] = []
        for message in messages:
            if isinstance(message, ModelRequest):
                items.extend(self._map_request(message))
            elif isinstance(message, ModelResponse):
                items.extend(self._map_response(message, replay_builtin=replay_builtin))
            else:  # pragma: no cover
                raise UserError(f'Unexpected message type {type(message).__name__}.')
        return items

    def _map_request(self, message: ModelRequest) -> Iterator[dict[str, Any]]:
        for part in sendable_request_parts(message.parts):
            if isinstance(part, SystemPromptPart):
                yield {'role': 'system', 'content': part.content}
            elif isinstance(part, UserPromptPart):
                yield {'role': 'user', 'content': _map_user_content(part.content)}
            elif isinstance(part, ToolReturnPart):
                text, extra_content = part.model_response_str_and_user_content()
                yield {'type': 'function_call_output', 'call_id': part.tool_call_id, 'output': text}
                if extra_content:
                    # Files a tool returned (for example an image) follow as a user message.
                    yield {'role': 'user', 'content': _map_user_content(extra_content)}
            else:
                raise UserError(f'DashScopeResponsesModel cannot send a {type(part).__name__} in a request.')

    def _map_response(self, message: ModelResponse, *, replay_builtin: bool) -> Iterator[dict[str, Any]]:
        texts: list[str] = []

        def flush_text() -> Iterator[dict[str, Any]]:
            if texts:
                yield {'role': 'assistant', 'content': '\n\n'.join(texts)}
                texts.clear()

        for part in message.parts:
            if isinstance(part, TextPart):
                if part.content:
                    texts.append(part.content)
            elif isinstance(part, ThinkingPart):
                continue  # Reasoning is not sent back.
            elif isinstance(part, ToolCallPart):
                yield from flush_text()
                yield {
                    'type': 'function_call',
                    'call_id': part.tool_call_id,
                    'name': part.tool_name,
                    'arguments': part.args_as_json_str(),
                }
            elif isinstance(part, NativeToolCallPart):
                yield from flush_text()
                raw_item = (part.provider_details or {}).get('raw_item')
                if replay_builtin and part.provider_name == PROVIDER_NAME and isinstance(raw_item, dict):
                    yield raw_item
            elif isinstance(part, (NativeToolReturnPart, FilePart, CompactionPart)):
                continue  # The raw call item above already carries the result; files have no input form.
            else:
                raise UserError(f'DashScopeResponsesModel cannot send a {type(part).__name__} in the history.')
        yield from flush_text()

    # ------------------------------------------------------------------ responses

    def _process_response(self, data: dict[str, Any]) -> ModelResponse:
        if data.get('error'):
            raise ModelAPIError(self._model_name, _error_message(data['error']))
        parts: list[ModelResponsePart] = []
        for item in data.get('output') or []:
            parts.extend(_map_output_item(item))
        finish_reason, details = _map_finish(data, parts)
        return ModelResponse(
            parts=parts,
            usage=_map_usage(data.get('usage'), data.get('tool_usage')),
            model_name=data.get('model') or self._model_name,
            provider_name=PROVIDER_NAME,
            provider_url=self._base_url,
            provider_response_id=data.get('id'),
            finish_reason=finish_reason,
            provider_details=details,
        )


@dataclass
class DashScopeStreamedResponse(StreamedResponse):
    """A streamed DashScope Responses API reply, mapped to Pydantic AI stream events."""

    _model_name: str
    _provider_url: str
    _events: AsyncIterator[dict[str, Any]]
    _close: Callable[[], Awaitable[None]]
    _timestamp: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    _usage_received: bool | None = field(default=False, init=False)
    _streamed_items: set[str] = field(default_factory=set, init=False)
    _function_calls: set[str] = field(default_factory=set, init=False)
    _started_builtin_items: dict[str, dict[str, Any]] = field(default_factory=dict, init=False)

    async def close_stream(self) -> None:
        await self._close()

    async def _get_event_iterator(self) -> AsyncIterator[ModelResponseStreamEvent]:
        async for event in self._events:
            for part_event in self._map_event(event):
                yield part_event

    def _map_event(self, event: dict[str, Any]) -> Iterator[ModelResponseStreamEvent]:
        kind = event.get('type') or ''
        if kind in ('response.created', 'response.in_progress'):
            response = event.get('response') or {}
            if response.get('id'):
                self.provider_response_id = response['id']
        elif kind == 'response.output_item.added':
            yield from self._item_added(event.get('item') or {})
        elif kind == 'response.output_text.delta':
            item_id = event.get('item_id') or 'text'
            self._streamed_items.add(item_id)
            if delta := event.get('delta'):
                yield from self._parts_manager.handle_text_delta(
                    vendor_part_id=(item_id, event.get('content_index', 0)), content=delta, id=item_id
                )
        elif kind in ('response.reasoning_text.delta', 'response.reasoning_summary_text.delta'):
            item_id = event.get('item_id') or 'reasoning'
            self._streamed_items.add(item_id)
            if delta := event.get('delta'):
                yield from self._parts_manager.handle_thinking_delta(
                    vendor_part_id=(item_id, 'reasoning'), content=delta, id=item_id
                )
        elif kind == 'response.function_call_arguments.delta':
            item_id = event.get('item_id') or ''
            self._streamed_items.add(item_id)
            if delta := event.get('delta'):
                part_event = self._parts_manager.handle_tool_call_delta(vendor_part_id=item_id, args=delta)
                if part_event is not None:
                    yield part_event
        elif kind == 'response.output_item.done':
            yield from self._item_done(event.get('item') or {})
        elif kind in ('response.completed', 'response.incomplete'):
            response = event.get('response') or {}
            if response.get('id'):
                self.provider_response_id = response['id']
            parts = self._parts_manager.get_parts()
            self.finish_reason, self.provider_details = _map_finish(response, parts)
            if response.get('usage'):
                self._add_usage(_map_usage(response['usage'], response.get('tool_usage')), reported=True)
        elif kind in ('response.failed', 'error'):
            response = event.get('response') or {}
            error = event.get('error') or response.get('error') or event
            raise ModelAPIError(self._model_name, _error_message(error))
        # Other events (content_part.*, output_text.done, *_call.searching, ...) carry nothing new.

    def _item_added(self, item: dict[str, Any]) -> Iterator[ModelResponseStreamEvent]:
        item_type = item.get('type') or ''
        item_id = item.get('id') or ''
        if item_type == 'function_call':
            self._function_calls.add(item_id)
            part_event = self._parts_manager.handle_tool_call_delta(
                vendor_part_id=item_id,
                tool_name=item.get('name'),
                tool_call_id=item.get('call_id') or item_id,
                args=item.get('arguments') or None,
            )
            if item.get('arguments'):
                self._streamed_items.add(item_id)
            if part_event is not None:
                yield part_event
        elif _is_builtin_item(item_type):
            # Show the tool as started, with what it was asked (such as the search queries).
            # The finished item replaces this part.
            self._started_builtin_items[item_id] = item
            yield self._parts_manager.handle_part(
                vendor_part_id=item_id,
                part=NativeToolCallPart(
                    tool_name=item_type.removesuffix('_call'),
                    args=_builtin_call_args(item) or None,
                    tool_call_id=item_id,
                    provider_name=PROVIDER_NAME,
                    provider_details={'status': item.get('status') or 'in_progress'},
                ),
            )

    def _item_done(self, item: dict[str, Any]) -> Iterator[ModelResponseStreamEvent]:
        item_type = item.get('type') or ''
        item_id = item.get('id') or ''
        if item_type == 'function_call':
            if item_id not in self._streamed_items:
                # No argument deltas arrived: take the whole call from the finished item.
                part_event = self._parts_manager.handle_tool_call_delta(
                    vendor_part_id=item_id,
                    tool_name=None if item_id in self._function_calls else item.get('name'),
                    tool_call_id=item.get('call_id') or item_id,
                    args=item.get('arguments') or '{}',
                )
                if part_event is not None:
                    yield part_event
        elif _is_builtin_item(item_type):
            call, result = _map_builtin_item(item, started=self._started_builtin_items.pop(item_id, None))
            yield self._parts_manager.handle_part(vendor_part_id=item_id, part=call)
            yield self._parts_manager.handle_part(vendor_part_id=(item_id, 'result'), part=result)
        elif item_type in ('message', 'reasoning') and item_id not in self._streamed_items:
            # Some replies carry their text only in the finished item.
            for part in _map_output_item(item):
                if isinstance(part, TextPart) and part.content:
                    yield from self._parts_manager.handle_text_delta(
                        vendor_part_id=(item_id, 0), content=part.content, id=item_id
                    )
                elif isinstance(part, ThinkingPart) and part.content:
                    yield from self._parts_manager.handle_thinking_delta(
                        vendor_part_id=(item_id, 'reasoning'), content=part.content, id=item_id
                    )

    @property
    def model_name(self) -> str:
        return self._model_name

    @property
    def provider_name(self) -> str:
        return PROVIDER_NAME

    @property
    def provider_url(self) -> str:
        return self._provider_url

    @property
    def timestamp(self) -> datetime:
        return self._timestamp


# ---------------------------------------------------------------------- helpers


def _map_tool_definition(tool_def: ToolDefinition) -> dict[str, Any]:
    return {
        'type': 'function',
        'name': tool_def.name,
        'description': tool_def.description or '',
        'parameters': tool_def.parameters_json_schema,
    }


def _map_user_content(content: str | Iterable[Any]) -> str | list[dict[str, Any]]:
    if isinstance(content, str):
        return content
    mapped: list[dict[str, Any]] = []
    for item in content:
        if isinstance(item, str):
            mapped.append({'type': 'input_text', 'text': item})
        elif isinstance(item, TextContent):
            mapped.append({'type': 'input_text', 'text': item.content})
        elif isinstance(item, ImageUrl):
            mapped.append({'type': 'input_image', 'image_url': item.url})
        elif isinstance(item, BinaryContent) and item.media_type.startswith('image/'):
            encoded = base64.b64encode(item.data).decode('ascii')
            mapped.append({'type': 'input_image', 'image_url': f'data:{item.media_type};base64,{encoded}'})
        elif isinstance(item, CachePoint):
            continue
        else:
            raise UserError(f'DashScopeResponsesModel cannot send {type(item).__name__} content yet.')
    return mapped


def _is_builtin_item(item_type: str) -> bool:
    return item_type.endswith('_call') and item_type != 'function_call'


def _map_output_item(item: dict[str, Any]) -> list[ModelResponsePart]:
    """Map one item of a response's `output` list. The stream uses the same mapping for finished items."""
    item_type = item.get('type') or ''
    item_id = item.get('id')
    if item_type == 'message':
        text = ''.join(
            content.get('text') or ''
            for content in item.get('content') or []
            if content.get('type') == 'output_text'
        )
        return [TextPart(text, id=item_id)] if text else []
    if item_type == 'reasoning':
        text = ''.join(summary.get('text') or '' for summary in item.get('summary') or [])
        if not text:
            text = ''.join(content.get('text') or '' for content in item.get('content') or [])
        return [ThinkingPart(text, id=item_id)] if text else []
    if item_type == 'function_call':
        return [
            ToolCallPart(
                tool_name=item.get('name') or '',
                args=item.get('arguments') or '{}',
                tool_call_id=item.get('call_id') or item_id or '',
                id=item_id,
            )
        ]
    if _is_builtin_item(item_type):
        return list(_map_builtin_item(item))
    warnings.warn(f'DashScope returned an output item of unknown type {item_type!r}; it was skipped.', stacklevel=2)
    return []


def _builtin_call_args(item: dict[str, Any], started: dict[str, Any] | None = None) -> dict[str, Any]:
    """What a built-in call was asked to do. The started item has the request side (search queries);
    the finished item may replace those fields with results, so the started item wins."""
    args: dict[str, Any] = {}
    for key in _CALL_ARG_FIELDS:
        value = (started or {}).get(key)
        if value in _EMPTY:
            value = item.get(key)
        if value in _EMPTY:
            continue
        if key == 'arguments':
            value = _maybe_json(value)
        if key == 'action' and isinstance(value, dict) and 'sources' in value:
            value = {name: entry for name, entry in value.items() if name != 'sources'}
            if not value:
                continue
        args[key] = value
    return args


def _map_builtin_item(
    item: dict[str, Any], started: dict[str, Any] | None = None
) -> tuple[NativeToolCallPart, NativeToolReturnPart]:
    tool_name = (item.get('type') or '').removesuffix('_call')
    call_id = item.get('id') or ''
    status = item.get('status')
    output = next((item[key] for key in _CALL_OUTPUT_FIELDS if item.get(key) not in _EMPTY), None)
    action = item.get('action')
    if output is None and isinstance(action, dict) and action.get('sources'):
        output = action['sources']
    call = NativeToolCallPart(
        tool_name=tool_name,
        args=_builtin_call_args(item, started) or None,
        tool_call_id=call_id,
        provider_name=PROVIDER_NAME,
        # The finished item, exactly as DashScope sent it, goes back as input on later requests.
        provider_details={'status': status, 'raw_item': item},
    )
    result = NativeToolReturnPart(
        tool_name=tool_name,
        content=_maybe_json(output),
        tool_call_id=call_id,
        provider_name=PROVIDER_NAME,
        provider_details={'status': status},
        outcome='failed' if status == 'failed' else 'success',
    )
    return call, result


def _maybe_json(value: Any) -> Any:
    """DashScope sends some fields as JSON strings; decode those, keep everything else as is."""
    if isinstance(value, str):
        stripped = value.strip()
        if stripped[:1] in ('[', '{'):
            try:
                return json.loads(stripped)
            except ValueError:
                return value
    return value


def _map_finish(response: dict[str, Any], parts: Iterable[ModelResponsePart]) -> tuple[FinishReason | None, dict[str, Any] | None]:
    status = response.get('status')
    details: dict[str, Any] = {}
    if status:
        details['status'] = status
    if status == 'incomplete':
        reason = (response.get('incomplete_details') or {}).get('reason')
        details['incomplete_reason'] = reason
        mapped: FinishReason | None = {'max_output_tokens': 'length', 'content_filter': 'content_filter'}.get(reason or '')  # type: ignore[assignment]
        return mapped, details
    if status == 'failed':
        return 'error', details
    if status == 'completed':
        return ('tool_call' if any(isinstance(part, ToolCallPart) for part in parts) else 'stop'), details
    return None, details or None


def _map_usage(usage: dict[str, Any] | None, tool_usage: dict[str, Any] | None = None) -> RequestUsage:
    """Map token usage, plus DashScope's per-tool request counts, which it reports next to `usage`
    as `tool_usage`, for example {"web_search": {"num_requests": 1}}. Built-in tools are billed per
    request, so the counts go into `details` as `<tool>_requests`."""
    details: dict[str, int] = {}
    for tool_name, info in (tool_usage or {}).items():
        if isinstance(info, dict) and isinstance(info.get('num_requests'), int):
            details[f'{tool_name}_requests'] = info['num_requests']
    if not usage:
        return RequestUsage(details=details)
    input_details = usage.get('input_tokens_details') or {}
    output_details = usage.get('output_tokens_details') or {}
    return RequestUsage(
        input_tokens=int(usage.get('input_tokens') or 0),
        output_tokens=int(usage.get('output_tokens') or 0),
        cache_read_tokens=int(input_details.get('cached_tokens') or 0),
        cache_write_tokens=int(input_details.get('cache_write_tokens') or 0),
        output_reasoning_tokens=int(output_details.get('reasoning_tokens') or 0),
        details=details,
    )


def _error_message(error: Any) -> str:
    if isinstance(error, dict):
        message = error.get('message') or error.get('reason')
        code = error.get('code')
        if message and code:
            return f'{code}: {message}'
        if message:
            return str(message)
        return json.dumps(error, ensure_ascii=False)
    return str(error)


def _error_body(content: bytes) -> Any:
    try:
        return json.loads(content)
    except ValueError:
        return content.decode('utf-8', errors='replace')


async def _iter_sse(response: httpx.Response, model_name: str, service: str = 'DashScope') -> AsyncIterator[dict[str, Any]]:
    """Parse a Server-Sent Events body into JSON payloads, stopping at `[DONE]`."""
    data_lines: list[str] = []

    def decode(payload: str) -> dict[str, Any]:
        try:
            event = json.loads(payload)
        except ValueError as exc:
            raise UnexpectedModelBehavior(f'{service} sent an event that is not JSON: {payload[:200]!r}') from exc
        if not isinstance(event, dict):
            raise UnexpectedModelBehavior(f'{service} sent an unexpected event: {payload[:200]!r}')
        return event

    try:
        async for line in response.aiter_lines():
            if not line:
                if data_lines:
                    payload = '\n'.join(data_lines)
                    data_lines = []
                    if payload.strip() == '[DONE]':
                        return
                    yield decode(payload)
                continue
            if line.startswith(':'):
                continue
            name, _, value = line.partition(':')
            if name == 'data':
                data_lines.append(value[1:] if value.startswith(' ') else value)
        if data_lines and (payload := '\n'.join(data_lines)).strip() != '[DONE]':
            yield decode(payload)
    except httpx.HTTPError as exc:
        raise ModelAPIError(model_name, f'{service} stream failed: {exc}') from exc
