"""Explicit-only local Streamable HTTP integrations. No executable, prompt or credential import."""
from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import re
from contextlib import asynccontextmanager
from functools import lru_cache

from pydantic import BaseModel, ConfigDict, model_validator

from .mcp_bridge import ADDONS, MAX_TEXT
from .mcp_tools import MCPTool
from .text import text
from .tools import Rendered, ToolDeclined, ToolError

ALIAS = re.compile(r'[a-z][a-z0-9-]{0,15}')
NAME = re.compile(r'[a-zA-Z][a-zA-Z0-9_-]{0,39}')
TYPES = {'string', 'integer', 'number', 'boolean'}
MAX_ARGS = 1400
MAX_METHODS = 12


def endpoint(raw):
    if isinstance(raw, str) and raw.startswith('managed:') and raw[8:] in ADDONS:
        return raw
    match = isinstance(raw, str) and re.fullmatch(r'http://(?:127\.0\.0\.1|localhost):([1-9]\d{3,4})(/mcp/?)', raw, re.ASCII)
    if not match or not 1024 <= int(match[1]) <= 65535:
        raise ValueError('endpoint')
    return 'http://127.0.0.1:' + match[1] + match[2]


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def _field(data, *, array=True):
    if not isinstance(data, dict):
        raise ValueError('field')
    # Never accept executable patterns, reference resolution, unbounded recursion or forwarded headers.
    field = {k: v for k, v in data.items() if k not in ('title', 'description', 'default', 'examples')}
    if set(field) == {'anyOf'} and isinstance(field['anyOf'], list) and len(field['anyOf']) == 2:
        variants = [v for v in field['anyOf'] if v != {'type': 'null'}]
        if len(variants) == 1:
            return {'anyOf': [_field(variants[0], array=array), {'type': 'null'}]}
    kind = field.get('type')
    if array and kind == 'array' and set(field) <= {'type', 'items', 'minItems', 'maxItems'}:
        field['items'] = _field(field.get('items'), array=False)
        return field
    if not isinstance(kind, str) or kind not in TYPES:
        raise ValueError('type')
    if set(field) - {'type', 'enum', 'minimum', 'maximum', 'exclusiveMinimum', 'exclusiveMaximum',
                     'minLength', 'maxLength'}:
        raise ValueError('keyword')
    if 'enum' in field:
        values = field['enum']
        if (not isinstance(values, list) or not 1 <= len(values) <= 32
                or any(type(v) not in (str, int, float, bool) or len(str(v)) > 64 for v in values)):
            raise ValueError('enum')
    return field


def schema(data):
    """A small closed input contract. Descriptions from servers are shown only in the discovery UI."""
    from jsonschema import Draft202012Validator
    from jsonschema.exceptions import SchemaError

    if (not isinstance(data, dict) or data.get('type') != 'object' or len(_json(data)) > 16000
            or set(data) - {'type', 'properties', 'required', 'additionalProperties', 'title', 'description', '$schema'}
            or data.get('additionalProperties', False) is not False):
        raise ValueError('object')
    fields = data.get('properties', {})
    required = data.get('required', [])
    if (not isinstance(fields, dict) or len(fields) > 16 or not all(NAME.fullmatch(k) for k in fields)
            or not isinstance(required, list) or not all(isinstance(k, str) and k in fields for k in required)):
        raise ValueError('properties')
    result = {'type': 'object', 'properties': {k: _field(v) for k, v in fields.items()},
              'required': sorted(required), 'additionalProperties': False}
    if len(_json(result)) > 4096:
        raise ValueError('size')
    try:
        Draft202012Validator.check_schema(result)
    except SchemaError:
        raise ValueError('schema') from None
    return result


def profiles(value):
    """Validate both disk state and incoming settings. A stale profile is never silently widened."""
    if not isinstance(value, list) or len(value) > 8:
        raise ValueError('profiles')
    result = []
    aliases = set()
    for profile in value:
        if not isinstance(profile, dict) or set(profile) != {'id', 'url', 'enabled', 'tools'}:
            raise ValueError('profile')
        slug, methods = profile['id'], profile['tools']
        if (not isinstance(slug, str) or not ALIAS.fullmatch(slug) or slug in aliases
                or type(profile['enabled']) is not bool or not isinstance(methods, list)
                or not 1 <= len(methods) <= MAX_METHODS):
            raise ValueError('profile')
        aliases.add(slug)
        selected = {}
        for method in methods:
            if not isinstance(method, dict) or set(method) != {'name', 'schema', 'hint', 'signature'}:
                raise ValueError('method')
            name, hint = method['name'], method['hint']
            if (not isinstance(name, str) or not NAME.fullmatch(name) or name in selected
                    or not isinstance(hint, str) or not hint.isprintable() or len(hint) > 120
                    or not isinstance(method['signature'], str) or not re.fullmatch('[a-f0-9]{64}', method['signature'])):
                raise ValueError('method')
            selected[name] = {**method, 'schema': schema(method['schema']), 'hint': hint.strip()}
        url = endpoint(profile['url'])
        if url.startswith('managed:') and not set(selected) <= set(ADDONS[url[8:]]['methods']):
            raise ValueError('unknown operation')
        result.append({**profile, 'url': url, 'tools': list(selected.values())})
    return result


@lru_cache(maxsize=128)
def parameters(contract):
    from jsonschema import Draft202012Validator

    definition = json.loads(contract)
    validator = Draft202012Validator(definition)

    class Arguments(BaseModel):
        model_config = ConfigDict(extra='allow')

        @classmethod
        def model_json_schema(cls, **kwargs):
            return copy.deepcopy(definition)

        @model_validator(mode='before')
        @classmethod
        def validate_arguments(cls, obj):
            if len(_json(obj)) > MAX_ARGS or not validator.is_valid(obj):
                raise ValueError('Invalid or oversized arguments')
            return obj
    return Arguments


@asynccontextmanager
async def session_for(url):
    import httpx2
    from mcp.client.session import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    url = endpoint(url)
    if url.startswith('managed:'):
        raise ValueError('managed service requires a local launcher')

    class LimitedStream(httpx2.AsyncByteStream):
        def __init__(self, stream):
            self.stream = stream

        async def __aiter__(self):
            total = 0
            async for chunk in self.stream:
                total += len(chunk)
                if total > 1_048_576:
                    raise ValueError('response')
                yield chunk

        async def aclose(self):
            await self.stream.aclose()

    async def check_request(request):
        if str(request.url) != url or request.method not in ('GET', 'POST', 'DELETE'):
            raise ValueError('destination')
        request.headers.pop('cookie', None)
        request.headers['Accept-Encoding'] = 'identity'

    async def check_response(response):
        if (300 <= response.status_code < 400 or response.headers.get('content-encoding', 'identity') != 'identity'
                or int(response.headers.get('content-length', 0)) > 1_048_576):
            raise ValueError('response')
        response.stream = LimitedStream(response.stream)

    async with httpx2.AsyncClient(trust_env=False, follow_redirects=False, timeout=12,
                                  event_hooks={'request': [check_request], 'response': [check_response]}) as client:
        async with streamable_http_client(url, http_client=client, max_sse_event_size=1_048_576) as streams:
            async with ClientSession(*streams, validate_tool_results=False) as session:
                await session.initialize()
                yield session


async def inventory(session):
    from mcp.types import PaginatedRequestParams

    methods = {}
    params = None
    for _ in range(6):
        listing = await session.list_tools(params=params)
        for method in listing.tools:
            name = method.name
            if name in methods or len(methods) >= 128:
                raise ValueError('inventory')
            try:
                contract = schema(method.input_schema) if NAME.fullmatch(name) else None
            except (ValueError, TypeError, RecursionError):
                contract = None
            # Include defaults and descriptions in change detection even though they never enter the model prompt.
            metadata = _json([name, method.description, method.input_schema])
            methods[name] = {'name': name[:100], 'description': (method.description or '')[:240], 'schema': contract,
                             'signature': hashlib.sha256(metadata.encode()).hexdigest()}
        if not listing.next_cursor:
            return methods
        params = PaginatedRequestParams(cursor=listing.next_cursor)
    raise ValueError('pagination')


class CustomServices:
    def __init__(self, config, connect=session_for, installer=None):
        self.config = config
        self.connect = connect
        self.installer = installer
        self.pending = {}

    async def close(self):
        tasks = list(self.pending)
        for task in tasks:
            if not task.cancelling():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def available(self, profile=None):
        with self.config.lock:
            current = self.config.value
            return (not current['coordination']['offline']
                    and (profile is None or (profile['enabled'] and profile in current['mcp_custom'])))

    def revoke(self):
        for task, allowed in list(self.pending.items()):
            if not allowed():
                task.cancel()

    async def _request(self, url, profile=None, method=None, args=None):
        if not self.available(profile) or len(self.pending) >= 4:
            raise ValueError('disabled')

        async def run():
            addon = url[8:] if url.startswith('managed:') else ''
            if addon and not self.installer:
                raise ValueError('missing')
            connection = self.installer.connect(addon) if addon else self.connect(url)
            async with asyncio.timeout(40 if addon else 25), connection as session:
                methods = await inventory(session)
                if addon:
                    methods = {name: methods[name] for name in ADDONS[addon]['methods']}
                if not self.available(profile):
                    raise ValueError('disabled')
                if not profile:
                    return list(methods.values())
                name = method['name']
                if (method not in profile['tools'] or url != profile['url']
                        or methods.get(name, {}).get('schema') != method['schema']
                        or methods[name]['signature'] != method['signature']):
                    raise ValueError('changed')
                result = await session.call_tool(name, args)
                if result.is_error or not self.available(profile):
                    raise ValueError('operation')
                output = '\n'.join(item.text for item in result.content if item.type == 'text')
                if not output.strip() and result.structured_content is not None:
                    output = _json(result.structured_content)
                if not output.strip():
                    raise ValueError('empty')
                return {'text': output[:MAX_TEXT], 'possibly_truncated': len(output) > MAX_TEXT}

        task = asyncio.create_task(run())
        self.pending[task] = lambda: self.available(profile)
        try:
            return await task
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
            raise ValueError('disabled') from None
        finally:
            self.pending.pop(task, None)

    async def discover(self, url):
        return await self._request(endpoint(url))

    async def for_turn(self, key, names, current):
        """Temporary, explicitly approved catalog methods. Never accept a user-supplied HTTP destination."""
        if key not in ADDONS or not current():
            raise ValueError('disabled')
        url = 'managed:' + key
        methods = [dict(name=m['name'], schema=m['schema'], signature=m['signature'], hint='')
                   for m in await self.discover(url) if 'managed_' + m['name'] in names]
        if len(methods) != len(names) or not current():
            raise ValueError('changed')
        profile, = profiles([dict(id=key, url=url, enabled=True, tools=methods)])
        scoped = _TurnServices(self, profile, current)
        return tuple(scoped._tool(profile, method) for method in profile['tools'])

    def managed_status(self):
        """Project reviewed add-ons only. HTTP profiles never enter the Auto catalog."""
        if not self.installer or not self.available():
            return {}
        with self.config.lock:
            profiles = self.config.value['mcp_custom']
        result = {'installing': self.installer.hub.installing}
        for key, meta in ADDONS.items():
            installed = self.installer.addons[key].installed()
            result[key] = {}
            for method in meta['methods']:
                matches = [p for p in profiles if p['url'] == 'managed:' + key
                           and any(t['name'] == method for t in p['tools'])]
                active = next((p for p in matches if p['enabled']), None)
                status = ('missing' if not installed else 'manual' if active else 'disabled' if matches else 'configure')
                result[key][method] = (status, '/mcp ' + active['id'] if active else '')
        return result

    def tools(self):
        with self.config.lock:
            services = self.config.value['mcp_custom']
        return tuple(self._tool(profile, method) for profile in services for method in profile['tools'])

    def _tool(self, profile, method):
        slug, url, name = profile['id'], profile['url'], method['name']
        title = f'{slug} / {name}'
        labels = {'zh-CN': title, 'en-US': title}
        def ready():
            return not url.startswith('managed:') or bool(self.installer and self.installer.addons[url[8:]].installed())

        async def call(ctx, params):
            if ctx.turn_state.get('mcp.declined'):
                raise ToolDeclined()
            if not self.available(profile):
                raise ToolError(text(ctx.lang, 'mcp.disabled'))
            args = params.model_dump(mode='json')
            preview = _json(args)
            if not preview.isprintable() or len(preview) > MAX_ARGS:
                raise ToolError(text(ctx.lang, 'mcp.arguments'))
            review = '\n'.join([title, url, text(ctx.lang, 'mcp.custom_review'), preview])
            try:
                await ctx.approve(review, choices=('once',))
            except ToolDeclined:
                ctx.turn_state['mcp.declined'] = True
                raise
            try:
                return await self._request(url, profile, method, args)
            except Exception:
                # A lost reply can follow a successful side effect. No automatic retries.
                ctx.turn_state['mcp.declined'] = True
                raise ToolError(text(ctx.lang, 'mcp.custom_error')) from None

        # An app's grant pins the destination and contract. Reusing a display alias grants nothing.
        binding = hashlib.sha256(_json([slug, url, method]).encode()).hexdigest()[:24]
        return MCPTool(f'ext_{slug}__{name}', labels, labels, server='custom:' + slug, default=False, risk='local', ready=ready,
                       paired_name=f'ext_{slug}_{binding}',
                       enabled=lambda: self.available(profile), parameters=parameters(_json(method['schema'])),
                       description=method['hint'] or f'Call {name} on the explicitly selected {slug} service.',
                       instructions=lambda lang: text(lang, 'mcp.custom_note'), handler=call, timeout=50,
                       render=lambda data, args, lang: Rendered(
                           text(lang, 'mcp.truncated' if data['possibly_truncated'] else 'mcp.done', tool=title), output=data))


class _TurnServices(CustomServices):
    def __init__(self, parent, profile, current):
        super().__init__(parent.config, installer=parent.installer)
        self.pending = parent.pending
        self.profile = profile
        self.current = current

    def available(self, profile=None):
        return profile is self.profile and self.current() and super().available()
