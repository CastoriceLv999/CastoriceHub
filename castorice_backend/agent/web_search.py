"""Web search and page reading as function tools, one DashScope request each.

DashScope runs web search and page reading only inside its own model responses. A model that uses
the built-in tools sees what they found only during that response: in its next request a search is
just a list of links, so it can no longer check a fact it read a step earlier. These function tools
send the work to the DashScope model chosen as "联网搜索" in the settings ('web_search' module) and
return what it found as the tool's result, which stays in the conversation for the rest of the turn.
Each source in the result carries a citation id (`ToolContext.cite`) that the answer cites. Agents
use these tools on a local model and on a DashScope model alike.

- `web_search`: DashScope's own generation API with `enable_search`. DashScope writes a digest of the
  results whose sentences carry [n] markers for the numbered results; they become citation ids.
- `web_extract`: the Responses API with the built-in web_search and web_extractor tools (DashScope
  reads pages only with search switched on). Returns the text web_extractor took from each page.

Each request is billed to the DashScope account: the model's tokens plus the search fee
(agent/pricing.py). The tools report that cost to the turn with `context.charge()`, so it shows in
the turn's cost and counts toward the cost caps.

Like tools.py, this module does not import Pydantic AI.
"""
from __future__ import annotations

import logging
import re
from collections.abc import Callable, Mapping
from datetime import datetime
from decimal import Decimal
from typing import Any
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, Field, field_validator

from .pricing import TOOL_REQUEST_PRICES, chat_cost, price_for, search_cost
from .text import text
from .tools import CostEstimate, Rendered, Source, ToolContext, ToolError, ToolSpec, page_key, web_sources

logger = logging.getLogger(__name__)

SEARCH_TIMEOUT = 90.0
SEARCH_STRATEGY = 'turbo'
MAX_SOURCES = 8
MAX_DIGEST = 3000
MAX_OUTPUT_TOKENS = 1500
MAX_PAGES = 3
MAX_PAGE_TEXT = 6000
"""Characters of each page's text that go back to the model."""
# DashScope serves a model on one of its two generation APIs: current Qwen models (Qwen3.5 and later,
# qwen4-35b-a3b included) on the multimodal one, text-only models such as qwen-plus on the text one. The
# other one answers HTTP 400 "url error" without charging, so a search tries the multimodal API first.
MULTIMODAL_PATH = '/api/v1/services/aigc/multimodal-generation/generation'
TEXT_GENERATION_PATH = '/api/v1/services/aigc/text-generation/generation'
# For the estimate checked against the cost caps before a search; DashScope adds the pages it found
# to the search model's input.
ESTIMATED_INPUT_TOKENS = 12_000
ESTIMATED_OUTPUT_TOKENS = 800
ESTIMATED_PAGE_TOKENS = 8_000

_MARKER = re.compile(r'\[(\d{1,2}(?:\s*[,，]\s*\d{1,2})*)\]')
"""DashScope's citation marks ([3], sometimes [1, 3]) for the numbered search results."""
_REPEATED_ID = re.compile(r'(\[c\d+\])\1+')


class SearchWeb(BaseModel):
    query: str = Field(min_length=1, max_length=300,
                       description='What to look up, written as a search engine query.')


class ReadWebPages(BaseModel):
    urls: list[str] = Field(min_length=1, max_length=MAX_PAGES,
                            description='The full addresses (http or https) of the pages to read.')
    question: str = Field(default='', max_length=300,
                          description='What to find out from the pages. Leave it empty to get their main content.')

    @field_validator('urls')
    @classmethod
    def _web_addresses(cls, urls: list[str]) -> list[str]:
        for url in urls:
            parts = urlsplit(url.strip())
            if parts.scheme not in ('http', 'https') or not parts.netloc:
                raise ValueError(f'not an http or https address: {url}')
        return list(dict.fromkeys(url.strip() for url in urls))


def hybrid_web_search(route: Callable[[], Mapping[str, Any]], *,
                      transport: httpx.AsyncBaseTransport | None = None) -> ToolSpec:
    """The web search tool. `route()` returns the search model's settings route ({'base_url',
    'api_key', 'model'}); `transport` replaces the network in tests."""

    async def search(context: ToolContext, args: SearchWeb) -> dict[str, Any]:
        settings = _settings(route, context.lang, 'search')
        prompt = text(context.lang, 'search.prompt', query=args.query, date=datetime.now().astimezone().date().isoformat())
        parameters = {'result_format': 'message', 'enable_thinking': False, 'max_tokens': MAX_OUTPUT_TOKENS,
                      'enable_search': True,
                      'search_options': {'forced_search': True, 'enable_source': True, 'enable_citation': True,
                                         'citation_format': '[<number>]', 'search_strategy': SEARCH_STRATEGY}}
        try:
            body = {'model': settings['model'], 'input': {'messages': [{'role': 'user', 'content': [{'text': prompt}]}]},
                    'parameters': parameters}
            data = await _post(_generation_url(settings['base_url'], MULTIMODAL_PATH), body, settings, transport,
                               context.lang, 'search')
        except _WrongAPI:  # A text-only model.
            body = {'model': settings['model'], 'input': {'messages': [{'role': 'user', 'content': prompt}]},
                    'parameters': parameters}
            data = await _post(_generation_url(settings['base_url'], TEXT_GENERATION_PATH), body, settings, transport,
                               context.lang, 'search')
        output = data.get('output') if isinstance(data.get('output'), dict) else {}
        usage = data.get('usage') if isinstance(data.get('usage'), dict) else {}
        search_usage = (usage.get('plugins') or {}).get('search') if isinstance(usage.get('plugins'), dict) else None
        search_usage = search_usage if isinstance(search_usage, dict) else {}
        # forced_search searches once even when DashScope does not report it.
        context.charge(chat_cost(settings['model'], _int(usage.get('input_tokens')), _int(usage.get('output_tokens')),
                                 _int(search_usage.get('count')) or 1, search_usage.get('strategy')) or Decimal(0))
        results = (output.get('search_info') or {}).get('search_results') if isinstance(output.get('search_info'), dict) else None
        results = [result for result in (results if isinstance(results, list) else [])
                   if isinstance(result, dict) and isinstance(result.get('url'), str) and result['url'].startswith(('http://', 'https://'))]
        # Links to one page become one source (web_sources), so their numbers share its citation id.
        merged = web_sources([{'url': result['url'], 'title': result.get('title')} for result in results])[:MAX_SOURCES]
        if not merged:
            raise ToolError(text(context.lang, 'search.no_sources'))
        cited = {page_key(source.url): context.cite(source) for source in merged}
        ids = {result['index']: cited[page_key(result['url'])] for result in results
               if isinstance(result.get('index'), int) and page_key(result['url']) in cited}

        def citation(match: re.Match[str]) -> str:  # Numbers without a source go.
            return ''.join(f'[{ids[number]}]' for number in map(int, re.split(r'\s*[,，]\s*', match.group(1))) if number in ids)

        digest = _REPEATED_ID.sub(r'\1', _MARKER.sub(citation, _answer(output)))
        sources = [{'cite': cited[page_key(source.url)], 'title': source.title, 'url': source.url} for source in merged]
        return {'query': args.query, 'digest': _clip(digest, MAX_DIGEST), 'sources': sources}

    def estimate(args: SearchWeb) -> CostEstimate | None:
        price = price_for(route().get('model'))
        tokens = price.token_cost(ESTIMATED_INPUT_TOKENS, ESTIMATED_OUTPUT_TOKENS) if price is not None else Decimal(0)
        return CostEstimate(tokens + search_cost(1, SEARCH_STRATEGY))

    return ToolSpec(
        'web_search', {'zh-CN': '正在联网搜索', 'en-US': 'Searching the web'}, {'zh-CN': '联网搜索', 'en-US': 'Web search'},
        risk='low',
        description=('Search the web for current or factual information you do not have, such as news, prices, '
                     'versions, schedules or recent events. Returns a digest of what the pages say, with the id of '
                     'the source after each fact, and the list of sources. Search again with other words if it is '
                     'not enough; read a page with web_extract when you need its exact content.'),
        parameters=SearchWeb, handler=search, render=_render_search, estimate_cost=estimate, timeout=SEARCH_TIMEOUT,
        cites=True,
    )


def hybrid_web_extract(route: Callable[[], Mapping[str, Any]], *,
                       transport: httpx.AsyncBaseTransport | None = None) -> ToolSpec:
    """The page reading tool; `route` and `transport` as in `hybrid_web_search`."""

    async def extract(context: ToolContext, args: ReadWebPages) -> dict[str, Any]:
        settings = _settings(route, context.lang, 'extract')
        goal = text(context.lang, 'extract.goal', question=args.question) if args.question.strip() else ''
        prompt = text(context.lang, 'extract.prompt', urls='\n'.join(args.urls), goal=goal)
        # DashScope reads pages only in thinking mode: "Normal mode does not support web_extractor" (HTTP 400).
        body = {'model': settings['model'], 'input': prompt, 'tools': [{'type': 'web_search'}, {'type': 'web_extractor'}],
                'enable_thinking': True, 'max_output_tokens': MAX_OUTPUT_TOKENS, 'stream': False}
        data = await _post(settings['base_url'].rstrip('/') + '/responses', body, settings, transport, context.lang, 'extract')
        context.charge(_responses_cost(settings['model'], data))
        if data.get('error') or data.get('status') == 'failed':
            raise ToolError(text(context.lang, 'web.failed', service=text(context.lang, 'service.extract'),
                                 reason=_error_message(data.get('error'))))
        pages: list[dict[str, Any]] = []
        for item in data.get('output') or []:
            if not isinstance(item, dict) or item.get('type') != 'web_extractor_call' or item.get('status') == 'failed':
                continue
            content = _page_text(item.get('output'))
            if not content:
                continue
            urls = [url for url in item.get('urls') or [] if isinstance(url, str)] or args.urls
            url = next((url for url in urls if url in args.urls), urls[0])
            title = _page_title(content) or urlsplit(url).netloc
            citation_id = context.cite(Source('web', title=title, url=url))
            pages.append({'cite': citation_id, 'url': url, 'title': title, 'text': _clip(content, MAX_PAGE_TEXT)})
        if not pages:
            raise ToolError(text(context.lang, 'extract.not_read'))
        return {'pages': pages, 'notes': _clip(_responses_text(data), MAX_DIGEST)}

    def estimate(args: ReadWebPages) -> CostEstimate | None:
        price = price_for(route().get('model'))
        tokens = ESTIMATED_PAGE_TOKENS * len(args.urls)
        # The request offers web_search too, which DashScope bills when the model uses it. In thinking
        # mode the model may write up to its output limit.
        cost = price.token_cost(tokens, MAX_OUTPUT_TOKENS) if price is not None else Decimal(0)
        return CostEstimate(cost + TOOL_REQUEST_PRICES['web_search'])

    return ToolSpec(
        'web_extract', {'zh-CN': '正在读取网页', 'en-US': 'Reading web pages'}, {'zh-CN': '网页读取', 'en-US': 'Web page reading'},
        risk='low',
        description=('Read up to three web pages by their addresses and get their text, with a citation id for each '
                     'page. Use it for a page the user names, or a source from web_search whose exact content you need.'),
        parameters=ReadWebPages, handler=extract, render=_render_extract, estimate_cost=estimate, timeout=SEARCH_TIMEOUT,
        cites=True,
    )


# ---------------------------------------------------------------- requests
class _WrongAPI(ToolError):
    """DashScope's HTTP 400 "url error": the model is served on its other generation API."""


def _settings(route: Callable[[], Mapping[str, Any]], lang: str, service: str) -> Mapping[str, Any]:
    settings = route()
    if not settings.get('api_key'):
        raise ToolError(text(lang, 'web.no_key', service=text(lang, f'service.{service}')))
    return settings


def _generation_url(base_url: str, path: str) -> str:
    """A DashScope generation API on the host of the settings' compatible-mode address."""
    parts = urlsplit(base_url)
    return f'{parts.scheme}://{parts.netloc}{path}'


async def _post(url: str, body: Mapping[str, Any], settings: Mapping[str, Any], transport: httpx.AsyncBaseTransport | None,
                lang: str, service: str) -> dict[str, Any]:
    name = text(lang, f'service.{service}')
    try:
        async with httpx.AsyncClient(transport=transport, timeout=httpx.Timeout(SEARCH_TIMEOUT - 5, connect=10)) as client:
            response = await client.post(url, json=body, headers={'Authorization': f"Bearer {settings['api_key']}"})
    except httpx.HTTPError as exc:
        raise ToolError(text(lang, 'web.unreachable', service=name, reason=str(exc) or type(exc).__name__)) from exc
    if response.status_code >= 400:
        reason = _error_text(response)
        error = _WrongAPI if response.status_code == 400 and 'url error' in reason.lower() else ToolError
        raise error(text(lang, 'web.http', service=name, status=response.status_code, reason=reason))
    try:
        data = response.json()
    except ValueError as exc:
        raise ToolError(text(lang, 'web.bad_reply', service=name)) from exc
    if not isinstance(data, dict):
        raise ToolError(text(lang, 'web.bad_reply', service=name))
    return data


def _answer(output: Mapping[str, Any]) -> str:
    """The text of a generation API answer (result_format 'message')."""
    choices = output.get('choices') if isinstance(output.get('choices'), list) else []
    message = choices[0].get('message') if choices and isinstance(choices[0], dict) else None
    content = message.get('content') if isinstance(message, dict) else output.get('text')
    if isinstance(content, list):
        content = ''.join(part.get('text') or '' for part in content if isinstance(part, dict))
    return content.strip() if isinstance(content, str) else ''


def _responses_text(data: Mapping[str, Any]) -> str:
    parts = [content.get('text') or '' for item in data.get('output') or []
             if isinstance(item, dict) and item.get('type') == 'message'
             for content in item.get('content') or [] if isinstance(content, dict) and content.get('type') == 'output_text']
    return '\n\n'.join(part.strip() for part in parts if part.strip())


def _page_text(output: Any) -> str:
    """web_extractor_call `output`: the page as text, or a JSON string or list holding it."""
    if isinstance(output, list):
        return '\n\n'.join(filter(None, (_page_text(item) for item in output)))
    if isinstance(output, dict):
        return str(output.get('content') or output.get('text') or output.get('markdown') or '').strip()
    return output.strip() if isinstance(output, str) else ''


def _page_title(content: str) -> str:
    """The page's first Markdown heading, as its title."""
    for line in content.splitlines()[:30]:
        if line.startswith('#') and (title := line.lstrip('#').strip()):
            return title[:80]
    return ''


def _responses_cost(model: str, data: Mapping[str, Any]) -> Decimal:
    """What a Responses API request cost. Without the model's prices only the tool fees are known."""
    usage = data.get('usage') if isinstance(data.get('usage'), dict) else {}
    requests = {f'{name}_requests': info['num_requests'] for name, info in (data.get('tool_usage') or {}).items()
                if isinstance(info, dict) and isinstance(info.get('num_requests'), int)}
    fees = sum((TOOL_REQUEST_PRICES.get(key.removesuffix('_requests'), Decimal(0)) * count for key, count in requests.items()),
               Decimal(0))
    price = price_for(model)
    if price is None:
        logger.warning('No price for the web model %s; counting only the tool fees', model)
        return fees
    cached = (usage.get('input_tokens_details') or {}).get('cached_tokens') or 0
    return price.token_cost(_int(usage.get('input_tokens')), _int(usage.get('output_tokens')), _int(cached)) + fees


def _int(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def _clip(value: str, limit: int) -> str:
    return value if len(value) <= limit else value[: limit - 1] + '…'


def _error_message(error: Any) -> str:
    if isinstance(error, dict):
        return str(error.get('message') or error.get('code') or error)
    return str(error or '')


def _error_text(response: httpx.Response) -> str:
    """DashScope errors look like {"error": {"message": ..., "code": ...}} on the Responses API and
    {"code": ..., "message": ...} on the generation API."""
    try:
        body = response.json()
    except ValueError:
        return (response.text or response.reason_phrase)[:200]
    message = _error_message(body.get('error') or body.get('message') or body) if isinstance(body, dict) else str(body)
    return message[:200] or response.reason_phrase


# ---------------------------------------------------------------- the timeline
def _render_search(output: Any, arguments: Mapping[str, Any], lang: str) -> Rendered:
    count = len(output.get('sources') or []) if isinstance(output, dict) else 0
    return Rendered(text(lang, 'web_search.found', count=count) if count else text(lang, 'web_search.none'), output=output)


def _render_extract(output: Any, arguments: Mapping[str, Any], lang: str) -> Rendered:
    count = len(output.get('pages') or []) if isinstance(output, dict) else 0
    return Rendered(text(lang, 'web_extract.read', count=count), output=output)


__all__ = ('ReadWebPages', 'SearchWeb', 'hybrid_web_extract', 'hybrid_web_search')
