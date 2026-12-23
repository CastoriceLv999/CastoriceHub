"""Bounded, local-first planning. Model output describes work, never permissions or providers."""
from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from providers import modelbest

from .pricing import MODEL_PRICES
from .team import LIMIT, Roster
from .text import text

MAX_JOBS = 12
MAX_DEPTH = 4
MAX_REPORT = 2400
MAX_CONTEXT = 6000
_SENSITIVE_ACTION = re.compile(
    r'打开|启动|发送|删除|安装|下单|支付|运行脚本|写入|生成(?:图片|视频)|'
    r'\b(?:launch|open|send|delete|install|purchase|upload|publish|execute)\b', re.I)
_COMPLEX = re.compile(
    r'全面(?:地)?(?:审|评|检|分|核|了|调|研|梳|阅读)|系统(?:地|性)?(?:审|评|检|分|调|梳)|'
    r'交叉验证|多角度|多维度|分工|分别(?:分析|审查|计算|从|检查)|综合(?:分析|评估|审查)|'
    r'团队协作|多\s*agent|派(?:出)?子\s*agent|深度(?:调研|分析)|文献综述|'
    r'\b(?:comprehensive(?:ly)?|in.depth|multi.agent|independent(?:ly)? review|cross.check|'
    r'full (?:audit|review)|literature review|divide the work)\b', re.I)
_ACTION = re.compile(r'分析|评估|对比|检查|审查|比较|验证|核算|核查|核对|计算|总结|提出|设计|整理|梳理|检索|调研|统计|提取|查重|'
                     r'\b(?:review|analy[zs]e|assess|compare|check|verify|calculate|design|summari[sz]e)\b', re.I)
_NETWORK = re.compile(r'联网|上网|搜索|查找最新|在线检索|检索.{0,8}(?:文献|论文)|查网页|网站查|访问网址|实时新闻|'
                      r'\b(?:search (?:the )?(?:web|internet)|browse online|web search)\b', re.I)


def wants_web(prompt: str) -> bool:
    if re.search(r'(?:不|禁止|避免|无需|别)(?:要|用)?(?:联网|上网|搜索)|(?:no|without) (?:web|internet)', prompt, re.I):
        return False
    return bool(_NETWORK.search(prompt))


def candidate(question: str) -> bool:
    """The fast path avoids extra calls for greetings, lookups and commands. No line-count rule."""
    q = question.strip()
    if (len(q) < 6 or _SENSITIVE_ACTION.search(q)
            or re.search(r'不要(?:拆分|协作|分工|并发|并行)|独自完成|串行处理|按顺序执行|团队协作是什么|什么是多\s*agent|'
                         r'do not delegate|do not parallelize|one at a time|sequentially', q, re.I)):
        return False
    actions = _ACTION.findall(q)
    return bool(_COMPLEX.search(q) or len(actions) >= 2 or (actions and re.search(
                r'批量|逐份|所有(?:文件|发票|文档)|全部(?:文件|发票|文档)|并行|并发|\b(?:parallel|all files)\b', q, re.I)) or
                (actions and len(re.findall(r'[、,，;；]|以及|并且|\band\b', q, re.I)) >= 2))


def validate_local(route: Mapping[str, Any]) -> bool:
    try:
        parsed = urlsplit(route.get('base_url', ''))
        model = str(route.get('model', '')).strip().lower()
        return (route.get('provider') == 'ollama' and parsed.scheme in ('http', 'https')
                and parsed.hostname in ('127.0.0.1', '::1', 'localhost')
                and parsed.path in ('', '/') and not (parsed.username or parsed.password or parsed.query or parsed.fragment)
                and bool(model) and not re.search(r'(?:^|[:/-])cloud(?:$|[:/-])', model))
    except ValueError:
        return False


def cloud_inference(route: Mapping[str, Any]) -> bool:
    if route.get('provider') == 'openai_chat':
        return (route.get('mode')=='cloud' and not route.get('offline') and route.get('tools_verified') is True
                and str(route.get('base_url','')).startswith('https://') and bool(route.get('connection')))
    if route.get('provider') == 'modelbest':
        return route.get('mode') == 'cloud' and not route.get('offline') and modelbest.valid(route)
    return (route.get('mode') == 'cloud' and not route.get('offline') and route.get('provider') == 'dashscope'
            and isinstance(route.get('model'), str) and (route['model'] in MODEL_PRICES or route.get('catalog_verified') is True)
            and (route.get('base_url') or '').rstrip('/') == 'https://dashscope.aliyuncs.com/compatible-mode/v1')


def disclosure(route: Mapping[str, Any]) -> dict:
    """Only public destination names. Never include connection secrets or URL parameters."""
    if 'mode' not in route:
        return {}
    if route.get('hybrid'):
        detail = disclosure({k:v for k,v in route.items() if k != 'hybrid'})
        detail['execution'].update(mode='hybrid', **route['hybrid'])
        return detail
    if cloud_inference(route):
        return {'execution': {'mode': 'cloud', 'review': None, 'offline': False, 'external_tools': True,
                              'public_search': route['provider'] == 'modelbest' and bool(route.get('tools_verified')),
                              'destination': urlsplit(route['base_url']).hostname,
                              'tools_verified': bool(route.get('tools_verified', route['provider'] == 'dashscope')),
                              'local_results': 'preview_each'}}
    cloud = route.get('review') or {}
    review = None
    if route['mode'] == 'hybrid' and cloud.get('api_key'):
        review = {'model': cloud['model'], 'host': urlsplit(cloud['base_url']).netloc,
                  'approval': 'once', 'scope': 'previewed_text'}
    return {'execution': {'mode': route['mode'], 'review': review,
                          'offline': bool(route.get('offline')), 'external_tools': not route.get('offline'),
                          'public_search': route['mode'] == 'local' and not route.get('offline')}}


@dataclass(frozen=True)
class Coordination:
    roster: Roster
    review: Callable[[], Any] | None = None
    host: str = ''
    model: str = ''
    current: Callable[[], bool] = lambda: True
    cloud_lead: bool = False


@dataclass(frozen=True)
class Job:
    index: int
    task: str
    after: tuple[int, ...] = ()
    kind: str = 'read'
    paths: tuple[str, ...] = ()


def file_plan(question: str, inventory: list[dict], lang: str) -> list[Job]:
    """Partition a collection before inference. Only the approved listing can supply file paths."""
    if (not inventory or any(g.get('truncated') for g in inventory) or wants_web(question)
            or re.search(r'串行|按顺序|不要并行|不要并发|只(?:看|读|查|分析)这|仅(?:看|读|查|分析)这|'
                         r'先.{1,60}(?:再|然后)|\b(?:sequentially|one at a time|first.+then)\b', question, re.I)
            or not re.search(r'所有|全部|每(?:个|份|张|一)|逐(?:份|个|张|项)|批量|整个|全面(?:审查|核查|检查)|'
                             r'\b(?:all|every|each|entire|full audit|comprehensive review)\b', question, re.I)):
        return []
    paths = list(dict.fromkeys(p for g in inventory for p in g['paths']))
    if len(paths) < 4:
        return []
    # Preserve directory boundaries where possible. Merge small directories if they outnumber
    # the roster, then bisect large groups so a single directory can also run concurrently.
    directories: dict[Path, list[str]] = {}
    for path in paths:
        directories.setdefault(Path(path).parent, []).append(path)
    groups = list(directories.values())
    while len(groups) > LIMIT:
        groups.sort(key=len, reverse=True)
        smallest = groups.pop()
        groups[-1].extend(smallest)
    while len(groups) < LIMIT and (len(groups) == 1 or max(map(len, groups)) > 6):
        i = max(range(len(groups)), key=lambda n: len(groups[n]))
        group = groups[i]
        mid = len(group) // 2
        groups[i:i + 1] = [group[:mid], group[mid:]]
    jobs = []
    # Start different directories together when possible.
    groups.sort(key=lambda g: (len(g), str(Path(g[0]).parent)))
    ordered = []
    while groups:
        previous = Path(ordered[-1][0]).parent if ordered else None
        index = next((i for i, g in enumerate(groups) if Path(g[0]).parent != previous), 0)
        ordered.append(groups.pop(index))
    for i, group in enumerate(ordered, 1):
        parents = {Path(p).parent for p in group}
        label = next(iter(parents)).name[:60] if len(parents) == 1 else text(lang, 'files.mixed')
        title = text(lang, 'files.batch', index=i, name=label, count=len(group))
        jobs.append(Job(i, title, paths=tuple(group)))
    inputs = tuple(range(1, len(jobs) + 1))
    if re.search(r'核算|计算|合计|总额|金额|统计|占比|\b(?:sum|total|calculate|statistics)\b', question, re.I):
        jobs.append(Job(len(jobs) + 1, text(lang, 'files.totals'), inputs, 'compute'))
    jobs.append(Job(len(jobs) + 1, text(lang, 'files.check'), inputs, 'verify'))
    return jobs


def parse_plan(output: str) -> list[Job]:
    """Require backwards edges. Invalid or empty plans safely return to direct execution."""
    try:
        value = json.loads(output.strip().removeprefix('\x60\x60\x60json').removeprefix('\x60\x60\x60')
                           .removesuffix('\x60\x60\x60').strip())
        rows = value.get('tasks') if isinstance(value, dict) else None
        if not isinstance(rows, list) or not 2 <= len(rows) <= MAX_JOBS:
            return []
        jobs, seen, depth = [], set(), {0: 0}
        for index, row in enumerate(rows, 1):
            if not isinstance(row, dict):
                return []
            task, after, kind = row.get('task'), row.get('after', []), row.get('kind', 'read')
            if (not isinstance(task, str) or not 1 <= len(task.strip()) <= 400
                    or task.strip().casefold() in seen or _SENSITIVE_ACTION.search(task)
                    or kind not in ('read', 'compute', 'verify', 'research')
                    or not isinstance(after, list) or len(after) > LIMIT
                    or any(type(i) is not int or not 1 <= i < index for i in after)):
                return []
            depth[index] = 1 + max((depth[i] for i in after), default=0)
            if depth[index] > MAX_DEPTH:
                return []
            seen.add(task.strip().casefold())
            jobs.append(Job(index, task.strip(), tuple(dict.fromkeys(after)), kind))
        return jobs
    except (ValueError, RecursionError):
        return []


def repair(output: str, jobs: list[Job]) -> str | None:
    """A failed job may be narrowed, never change edges, repeat an existing job or acquire tools."""
    try:
        task = json.loads(output).get('task')
    except (ValueError, AttributeError, RecursionError):
        return None
    if (not isinstance(task, str) or not 1 <= len(task.strip()) <= 400 or _SENSITIVE_ACTION.search(task)
            or any(j.task.casefold() == task.strip().casefold() for j in jobs)):
        return None
    return task.strip()


def relevant(task: str, excerpts: list[dict], maximum: int = MAX_CONTEXT) -> list[dict]:
    """Choose short evidence windows and retain the leader's stable source IDs."""
    words = set(re.findall(r'(?=([\u4e00-\u9fff]{2}))', task))
    words.update(re.findall('[a-z0-9]{3,}', task.lower()))
    ranked = []
    for item in excerpts:
        body = item['text']
        windows = (body[i:i + 1800] for i in range(0, len(body), 1600))
        score, snippet = -1, ''
        for chunk in windows:
            lower = chunk.lower()
            weight = sum(w in lower for w in words)
            if weight > score:
                score, snippet = weight, chunk
        ranked.append((score, {'id': item['id'], 'text': snippet}))
    selected = []
    for score, item in sorted(ranked, key=lambda pair: -pair[0]):
        if maximum <= 0 or (selected and score == 0):
            break
        item['text'] = item['text'][:maximum]
        selected.append(item)
        maximum -= len(item['text'])
    return selected
