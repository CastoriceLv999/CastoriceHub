"""Trusted, non-executable descriptions for local intent classification."""
from __future__ import annotations

import re
from dataclasses import dataclass

from .mcp_bridge import ADDONS, PROFILES, TITLES, VERSIONS
from .mcp_paths import applicable, supplied_path
from .mcp_tools import MCPTool, has_public_url
from .text import text


@dataclass(frozen=True)
class Intent:
    name: str
    title: str
    server: str
    state: str
    command: str = ''

    def public(self):
        return dict(name=self.name, title=self.title, server=self.server, state=self.state,
                    version=VERSIONS[self.server], command=self.command)

    def needs_input(self, prompt):
        if self.server == 'playwright' and self.name != 'mcp_browser' and not has_public_url(prompt):
            return 'url'
        if self.server == 'office' and not applicable('office', prompt):
            return 'path'
        if self.server in ('git', 'filesystem', 'office') and not supplied_path(prompt):
            return 'path'
        return ''


def catalog(snapshot, lang, *, auto_mcp=False, managed=None):
    """Only reviewed IDs and labels. Never return a callable, remote schema, URL or user-provided hint."""
    managed = managed or {}
    busy = managed.get('installing')
    result = []
    for cap in snapshot.entries.values():
        tool = cap.spec
        if (not isinstance(tool, MCPTool) or tool.server not in PROFILES
                or cap.reason not in ('', 'disabled', 'runtime_missing')):
            continue
        if tool.server == busy:
            state = 'installing'
        elif cap.reason == 'runtime_missing':
            state = 'missing'
        elif cap.reason == 'disabled':
            # The capability registry intentionally checks policy before probing the runtime.
            try:
                state = 'disabled' if not tool.ready or tool.ready() else 'missing_disabled'
            except OSError:
                state = 'missing_disabled'
        else:
            state = 'available' if auto_mcp else 'manual'
        result.append(Intent(tool.name, tool.title(lang), tool.server, state, '/' + tool.server))

    for key, addon in ADDONS.items():
        if key not in managed:
            continue
        for method in addon['methods']:
            state, command = managed[key][method]
            result.append(Intent('managed_' + method, text(lang, 'intent.' + method), key,
                                 'installing' if key == busy else state, command))
    return tuple(result)


def requirements(entries, prompt):
    """One actionable status per profile. A managed service may authorize different method subsets."""
    groups = {}
    for item in entries:
        key = (item.server, item.state, item.command)
        row = groups.setdefault(key, {
            'server': item.server, 'title': TITLES.get(item.server) or ADDONS[item.server]['title'],
            'version': VERSIONS[item.server], 'state': item.state, 'command': item.command,
            'input': item.needs_input(prompt), 'tools': [], 'labels': [],
        })
        row['tools'].append(item.name)
        row['labels'].append(item.title)
    return tuple(groups.values())


def advice(rows, lang):
    lines = []
    for row in rows:
        command = row['command']
        labels = ('、' if lang == 'zh-CN' else ', ').join(row['labels'])
        lines.append(text(lang, 'intent.' + row['state'], tool=labels, service=row['title'], command=command))
        if row['input']:
            lines.append(text(lang, 'intent.' + row['input']))
    return '\n\n'.join(dict.fromkeys(lines)) + '\n\n' + text(lang, 'intent.stopped')


def live_clock_required(prompt, selected, ranked):
    """Relative wall-clock queries need a live local clock. Fixed-reference arithmetic can stay in Python."""
    if selected != {'run_python'} or not any(t.name == 'managed_get_time_ago' for t in ranked[:4]):
        return False
    if re.search(r'python|代码|脚本|公式|假设|假如|如果|(?:\d{1,2}[:：]\d{2})|'
                 r'[零一二三四五六七八九十两\d]+[点时](?!间)|\b(?:assume|given|code|script|formula)\b', prompt, re.I):
        return False
    return bool(re.search(r'(?:分钟|小时|天|秒钟?)(?:之|以)?前|往前推|倒退|'
                          r'\b(?:seconds?|minutes?|hours?|days?) ago\b', prompt, re.I)
                and re.search(r'几点|当地时间|什么时间|时区|钟表|\bwhat time\b|\blocal time\b', prompt, re.I))


def native_alternative(prompt, selected, candidates):
    """Avoid recommending extensions when an authorized built-in already covers the requested action."""
    if selected <= {'mcp_office', 'list_folder', 'read_file', 'search_documents'} and 'mcp_office' in selected:
        path = supplied_path(prompt)
        if (path and path.lower().endswith(('.docx', '.xlsx')) and 'read_file' in candidates
                and not re.search(r'markdown|markitdown|转为?\s*md\b', prompt, re.I)):
            return {'read_file'}
    browser = {'mcp_read', 'mcp_refresh', 'mcp_click'}
    if selected & browser and selected <= browser | {'web_search', 'web_extract', 'open_url'}:
        if not re.search(r'playwright|点击|点开|点一下|点\s+\w|单击|快照|渲染|动态网页|交互|'
                         r'\b(?:click|snapshot|render|interact|dynamic|refresh)\b', prompt, re.I):
            if 'https://' not in prompt.lower() and 'web_search' in candidates:
                return {'web_search'}
            if ('open_url' in candidates and re.search(r'打开|\bopen\b', prompt, re.I)
                    and not re.search(r'读取|总结|提取|分析|read|summarize|extract', prompt, re.I)):
                return {'open_url'}
            if 'web_extract' in candidates:
                return {'web_extract'}
    return selected
