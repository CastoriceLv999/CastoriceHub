"""One bounded local classification pass over a pre-authorized capability snapshot."""
from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Callable
from dataclasses import dataclass, replace

import httpx
from pydantic import BaseModel, ConfigDict, Field

from .mcp_tools import MCPTool
from .mcp_paths import applicable
from .intent_rank import DESCRIPTIONS, Ranker
from .tool_catalog import Intent, live_clock_required, native_alternative, requirements
from .planning import validate_local
from .skills import MAX_SKILLS, Selection
from .text import text
from .tools import ToolSpec

MAX_TOOLS = 6
MAX_PROMPT = 2400
MAX_REPLY = 16384


class Decision(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    tools: list[str] = Field(min_length=1, max_length=MAX_TOOLS)
    skills: list[str] = Field(max_length=MAX_SKILLS)


@dataclass(frozen=True)
class Result:
    mode: str
    tools: tuple[ToolSpec, ...]
    skills: Selection
    prompt_tokens: int = 0
    completion_tokens: int = 0
    needs: tuple[dict, ...] = ()
    ranking: str = 'none'
    resumable: bool = False


@dataclass(frozen=True)
class Router:
    base_url: str
    model: str
    prompt: str
    tools: tuple[ToolSpec, ...]
    selection: Selection
    attachments: tuple[str, ...] = ()
    optional: tuple[MCPTool, ...] = ()
    current: Callable[[], bool] = lambda: True
    transport: httpx.AsyncBaseTransport | None = None
    timeout: float = 15
    recommendations: tuple[Intent, ...] = ()
    ranker: Ranker | None = None
    refresh: Callable[[], tuple[Intent, ...]] | None = None
    setup: Callable | None = None
    browser_only: bool = False

    def candidates(self) -> dict[str, ToolSpec]:
        # No model-selected host execution, arbitrary program exits or cloud-only commands.
        valid = {t.name: t for t in self.tools if t.default and not t.native and not isinstance(t, MCPTool)
                 and t.name not in ('run_host_code', 'close_app', 'run_code')}
        for tool in self.optional:
            if tool.name == 'mcp_browser':
                # Only the deterministic branch can select the profile with saved logins.
                continue
            if tool.server.startswith('custom:'):
                continue
            if not applicable(tool.server, self.prompt):
                continue
            if tool.server == 'playwright' and 'https://' not in self.prompt.lower():
                continue
            try:
                if tool.enabled() and (not tool.ready or tool.ready()):
                    valid[tool.name] = tool
            except OSError:
                # A missing optional runtime must not break unrelated tool selection.
                continue
        return valid

    def catalog(self, candidates):
        skills = self.selection.library.inventory(candidates, self.selection.lang, self.selection.disabled)
        return {s['name']: s for s in skills if s['available'] and s['enabled'] and s['tools'] and not s['team']}

    def request(self, candidates, skills, ranked=()):
        lang = self.selection.lang
        # Do not serialize tool schemas, file names, message history or service configuration.
        brief = {
            'tools': {name: spec.title(lang) for name, spec in candidates.items()},
            'skills': {name: [s['title'], sorted(set(s['tools']).intersection(candidates))]
                       for name, s in skills.items()},
            'attachments': list(self.attachments), 'task': self.prompt,
        }
        if ranked:
            brief['skills'] = list(skills)
            brief['extensions'] = {item.name: DESCRIPTIONS.get(item.name, item.title).split(' | ')[
                0 if lang == 'zh-CN' else -1] for item in ranked}
            brief['tools'] = {name: title for name, title in brief['tools'].items() if name not in brief['extensions']}
        schema = Decision.model_json_schema()
        instructions = text(lang, 'routing.prompt')
        if ranked:
            instructions = text(lang, 'intent.prompt')
            schema['properties'] = {'intent': {'type': 'string', 'enum': ['answer', 'action', 'unsure']},
                                    **schema['properties']}
            schema['required'].insert(0, 'intent')
        else:
            for name in ('mcp_file_tail', 'mcp_office', 'mcp_git_log'):
                if name in candidates:
                    instructions += '\n' + text(lang, 'routing.' + name)
        names = list(dict.fromkeys([*brief['tools'], *brief.get('extensions', {})]))
        for key, choices in [('tools', [*names, 'answer', 'unsure']), ('skills', skills)]:
            field = schema['properties'][key]
            if choices:
                field['items']['enum'] = list(choices)
            else:
                field['maxItems'] = 0
        return {'model': self.model, 'stream': False, 'think': False, 'format': schema,
                'options': {'temperature': 0, 'num_predict': 192},
                'messages': [{'role': 'system', 'content': instructions},
                             {'role': 'user', 'content': json.dumps(brief, ensure_ascii=False, separators=(',', ':'))}]}

    def resolve(self, decision: Decision, candidates, skills, ranked=()) -> Result:
        requested = set(decision.tools)
        suggested = set(decision.skills)
        direct = Result('answer', (), Selection(self.selection.library, self.selection.disabled, self.selection.lang, ()))
        if decision.tools == ['unsure']:
            return Result('unsure', self.tools, self.selection)
        if decision.tools == ['answer']:
            return direct
        catalog = {item.name: item for item in ranked}
        if (len(requested) != len(decision.tools) or len(suggested) != len(decision.skills)
                or not requested.issubset(candidates.keys() | catalog.keys()) or not suggested.issubset(skills)):
            raise ValueError('Invalid selection')
        if live_clock_required(self.prompt, requested, ranked):
            requested = {'managed_get_time_ago'}
        if requested.intersection(catalog):
            if re.match(r'^(?:请问|告诉我|教我|请教我)?(?:怎么|如何|怎样|如何才能|how (?:to|do|can)\b)', self.prompt.strip(), re.I):
                return direct
            requested = native_alternative(self.prompt, requested, candidates)
            pending = [item for item in ranked if item.name in requested and item.name not in candidates]
            if pending:
                # Catalog labels can only produce advice, never an executable tool or approval.
                return replace(direct, mode='needs_tool', needs=requirements(pending, self.prompt),
                               resumable=requested == {item.name for item in pending})
            if requested & {'mcp_click', 'mcp_refresh'} and 'mcp_read' in candidates:
                requested.add('mcp_read')
        # A document can match both the ordinary reader and a dedicated extractor.
        if 'mcp_office' in requested and requested <= {'mcp_office', 'list_folder', 'read_file', 'search_documents'}:
            requested = {'mcp_office'}
        # A single browser request can be classified with overlapping browser strategies.
        # Keep the applicable subset of its choices and never combine MCP with native tools.
        browser = {'mcp_read', 'mcp_refresh', 'mcp_click'}
        if requested <= browser | {'open_url', 'web_search', 'web_extract'} and 'https://' in self.prompt.lower():
            if 'web_extract' in requested and not re.search(r'打开|\bopen\b', self.prompt, re.I):
                requested.discard('open_url')
            if 'mcp_read' in requested and 'mcp_click' in requested and re.search(
                    r'点击|点开|点一下|点\s+\w|单击|\bclick\b', self.prompt, re.I):
                requested = {'mcp_read', 'mcp_click'}
            elif 'open_url' in requested and re.search(r'打开|\bopen\b', self.prompt, re.I) and not re.search(
                    r'读取|总结|分析|点击|提取|\b(read|summarize|click)\b', self.prompt, re.I):
                requested = {'open_url'}
            elif 'mcp_read' in requested:
                requested &= browser
        if requested.intersection({'launch_app', 'open_folder', 'open_url', 'mcp_switch', 'mcp_click'}) and re.match(
                r'^(?:请问|告诉我)?(?:怎么|如何|怎样|how (?:to|do|can))', self.prompt.strip(), re.I):
            return direct
        pending = list(requested)
        while pending:
            name = pending.pop()
            for dep in candidates[name].requires:
                if dep not in candidates:
                    raise ValueError('Missing dependency')
                if dep not in requested:
                    requested.add(dep)
                    pending.append(dep)
        selected = tuple(tool for name, tool in candidates.items() if name in requested)
        servers = {t.server if isinstance(t, MCPTool) else None for t in selected}
        if len(servers) > 1 or len(selected) > MAX_TOOLS:
            raise ValueError('Incompatible selection')
        if 'mcp_click' in requested or 'mcp_refresh' in requested:
            if 'mcp_read' not in requested:
                raise ValueError('Missing browser navigation')
        matched = self.selection.library.select(self.prompt, selected, self.selection.lang, self.selection.disabled,
                                                semantic=suggested)
        return Result('tools', selected, matched)

    async def classify(self) -> Result:
        if self.browser_only:
            selected = next((item for item in self.recommendations if item.name == 'mcp_browser'), None)
            available = next((item for item in self.optional if item.name == 'mcp_browser'), None)
            if selected and selected.state == 'available' and available and available.enabled() and available.ready():
                return Result('tools', (available,), self.selection)
            return Result('needs_tool', (), self.selection, needs=requirements([selected], self.prompt)
                          if selected else (), resumable=True)
        candidates = self.candidates()
        if (not candidates and not self.recommendations) or not validate_local(
                {'provider': 'ollama', 'base_url': self.base_url, 'model': self.model}):
            return Result('fallback', self.tools, self.selection)
        skills = self.catalog(candidates)
        counts = (0, 0)
        ranked, ranking = (), 'none'
        try:
            async with asyncio.timeout(self.timeout), httpx.AsyncClient(
                    timeout=self.timeout, trust_env=False, follow_redirects=False, transport=self.transport) as client:
                if self.recommendations and not self.attachments:
                    ranked, ranking = await (self.ranker or Ranker()).rank(
                        client, self.base_url.rstrip('/'), self.recommendations, self.prompt)
                async with client.stream('POST', self.base_url.rstrip('/') + '/api/chat',
                                         json=self.request(candidates, skills, ranked)) as response:
                    response.raise_for_status()
                    data = bytearray()
                    async for chunk in response.aiter_bytes():
                        if len(data) + len(chunk) > MAX_REPLY:
                            raise ValueError('Long response')
                        data.extend(chunk)
            result = json.loads(data)
            if (not isinstance(result, dict) or result.get('done') is not True
                    or result.get('done_reason') not in (None, 'stop') or not isinstance(result.get('message'), dict)):
                raise ValueError('Incomplete response')
            counts = tuple(n if type(n) is int and 0 <= n <= 10_000_000 else 0
                           for n in (result.get('prompt_eval_count'), result.get('eval_count')))
            raw = result['message']['content']
            parsed = json.loads(raw)
            if ranked and isinstance(parsed, dict):
                intent = parsed.pop('intent', 'action')
                if intent in ('answer', 'unsure'):
                    parsed = {'tools': [intent], 'skills': []}
                elif intent != 'action':
                    raise ValueError('Invalid intent')
            decision = self.resolve(Decision.model_validate(parsed), candidates, skills, ranked)
            return replace(decision, prompt_tokens=counts[0], completion_tokens=counts[1], ranking=ranking)
        except (ValueError, KeyError, TypeError, OSError, TimeoutError, httpx.HTTPError, httpx.InvalidURL, RecursionError):
            return Result('fallback', self.tools, self.selection, *counts)
