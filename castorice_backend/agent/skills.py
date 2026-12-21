"""Discover project-owned Agent Skills and select bounded guidance for an already authorized turn.

No uploaded paths, scripts, network resources or skill-supplied authorization are supported.
The only inputs to selection are the task, scoped tool names and explicit user preferences.
"""
from __future__ import annotations

import re
import stat
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

import yaml

from .local_code import HostTool, requested_language
from .text import text
from .tools import ToolSpec

ROOT = Path(__file__).resolve().parents[1] / 'skills'
NAME = re.compile(r'[a-z0-9]+(?:-[a-z0-9]+)*')
MAX_SKILLS = 3
MAX_CONTEXT = 3600
MAX_FILE = 16_384
MAX_HEADER = 4096


def _regular(path: Path, directory=False):
    info = path.lstat()
    if (getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or not (stat.S_ISDIR if directory else stat.S_ISREG)(info.st_mode)):
        raise ValueError('unexpected path type')


def _read(path: Path) -> str:
    _regular(path.parent, True)
    _regular(path)
    with path.open('rb') as stream:
        data = stream.read(MAX_FILE + 1)
    if len(data) > MAX_FILE or b'\x00' in data:
        raise ValueError('invalid size or encoding')
    return data.decode('utf-8-sig').replace('\r\n', '\n')


def _normalized(value: str) -> str:
    return unicodedata.normalize('NFKC', value).casefold().strip()


def _header(raw: str) -> dict:
    # Only a flat string map and one nested metadata map. No object construction,
    # tags, anchors, aliases or duplicate keys.
    if len(raw) > MAX_HEADER or any(isinstance(t, (yaml.tokens.AliasToken, yaml.tokens.AnchorToken,
                                                 yaml.tokens.TagToken)) for t in yaml.scan(raw)):
        raise ValueError('unsupported frontmatter')
    def mapping(node, depth=0):
        if depth > 1 or not isinstance(node, yaml.MappingNode):
            raise ValueError('expected mapping')
        result = {}
        for key, value in node.value:
            if not isinstance(key, yaml.ScalarNode) or key.value in result:
                raise ValueError('invalid key')
            if key.value == 'metadata' and not depth:
                result[key.value] = mapping(value, 1)
            elif isinstance(value, yaml.ScalarNode):
                result[key.value] = value.value.strip()
            else:
                raise ValueError('expected string')
        return result
    return mapping(yaml.compose(raw, Loader=yaml.BaseLoader))


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    metadata: dict[str, str]
    tools: frozenset[str]
    terms: tuple[str, ...]
    exclude: tuple[str, ...]
    body: str
    folder: Path

    @classmethod
    def load(cls, folder: Path):
        name = folder.name
        if len(name) > 64 or not NAME.fullmatch(name):
            raise ValueError('invalid skill name')
        raw = _read(folder / 'SKILL.md')
        header, sep, body = raw[4:].partition('\n---\n')
        if not raw.startswith('---\n') or not sep or not body.strip():
            raise ValueError('incomplete skill')
        info = _header(header)
        if info.get('name') != name or not 1 <= len(info.get('description', '')) <= 1024:
            raise ValueError('invalid metadata')
        meta = info.get('metadata', {})
        tools = frozenset(meta.get('tools', '').split())
        if any(not re.fullmatch(r'[a-z][a-z0-9_]{0,63}', n) for n in tools):
            raise ValueError('invalid tool binding')
        def phrases(key):
            values = tuple(_normalized(s) for s in meta.get(key, '').split('|') if s.strip())
            if len(values) > 64 or any(len(s) > 80 for s in values):
                raise ValueError('invalid terms')
            return values
        # allowed-tools is never interpreted as a grant, even for a trusted bundled skill.
        return cls(name, info['description'], meta, tools, phrases('terms'), phrases('exclude'),
                   body.strip(), folder)

    def title(self, lang):
        return self.metadata.get('title-zh' if lang == 'zh-CN' else 'title') or self.name

    def guidance(self, lang, language):
        _regular(self.folder, True)
        body = self.body
        refs = self.folder / 'references'
        if lang == 'zh-CN' and self.metadata.get('localized') == 'true':
            body = _read(refs / 'zh-CN.md').strip()
        if (language and NAME.fullmatch(language)
                and language in self.metadata.get('languages', '').split()):
            suffix = '-zh-CN' if lang == 'zh-CN' else ''
            body += '\n' + _read(refs / f'{language}{suffix}.md').strip()
        if not body or len(body) > MAX_CONTEXT:
            raise ValueError('invalid body')
        return body


@dataclass(frozen=True)
class Match:
    name: str
    title: str
    body: str
    reason: str
    tools: frozenset[str]

    def public(self) -> dict:
        return dict(name=self.name, title=self.title, reason=self.reason)


@dataclass(frozen=True)
class Selection:
    library: SkillLibrary
    disabled: frozenset[str]
    lang: str
    matches: tuple[Match, ...]

    def public(self) -> list[dict]:
        return [match.public() for match in self.matches]

    def instructions(self, tools) -> str:
        # Tools may have been cleared for a tool-free synthesis since the original selection.
        return '\n\n'.join(f'[{item.name}]\n{item.body}' for item in self.matches
                           if not item.tools or item.tools.intersection(tools))

    def worker(self, task, tools):
        return self.library.select(task, tools, self.lang, self.disabled, worker=True,
                                   inherited={m.name for m in self.matches
                                              if self.library.skills[m.name].metadata.get('inherit') == 'true'})


class SkillLibrary:
    def __init__(self, root: Path = ROOT):
        self.skills: dict[str, Skill] = {}
        self.invalid = 0
        try:
            _regular(root, True)
            folders = sorted(root.iterdir())
        except (OSError, ValueError):
            self.invalid = 1
            return
        for folder in folders:
            if folder.name.startswith('.'):
                continue
            try:
                item = Skill.load(folder)
                self.skills[item.name] = item
            except (ValueError, OSError, yaml.YAMLError, RecursionError):
                self.invalid += 1

    def invocation(self, prompt: str) -> tuple[str, str]:
        match = re.fullmatch(r'\s*\$([a-z0-9][a-z0-9-]{0,63})(?:\s+(.*))?', prompt, re.S)
        if match and match[1] in self.skills:
            return match[1], (match[2] or '').strip()
        return '', prompt

    def answer(self, prompt: str, available, lang: str, disabled) -> str:
        if prompt.strip().lower().rstrip('？?。') not in (
                '/skills', '技能清单', '你有什么技能', '你有哪些技能', '你现在有哪些技能', '列出技能', 'list skills'):
            return ''
        lines = [text(lang, 'skills.intro')]
        for s in self.inventory(available, lang, disabled):
            status = '' if s['enabled'] and s['available'] else text(
                lang, 'skills.disabled' if not s['enabled'] else 'skills.unavailable')
            lines.append(f"- **{s['title']}** · " + chr(96) + '$' + s['name'] + chr(96) + ' ' + status)
        return '\n'.join(lines)

    def inventory(self, available: Iterable[str], lang: str, disabled=()) -> list[dict]:
        available = set(available)
        return [dict(name=s.name, title=s.title(lang), description=(
                    s.metadata.get('description-zh') if lang == 'zh-CN' else None) or s.description,
                     tools=sorted(s.tools), enabled=s.name not in disabled,
                     available=not s.tools or bool(s.tools & available),
                     team=s.metadata.get('team') == 'true')
                for s in self.skills.values()]

    def select(self, task: str, tools: Iterable[ToolSpec], lang: str, disabled=(), *,
               explicit='', team=False, worker=False, inherited=(), semantic=()) -> Selection:
        available = {tool.name: tool for tool in tools}
        disabled = frozenset(disabled)
        prompt = _normalized(task[:4000])
        host = available.get('run_host_code')
        language = (host.auto_language or requested_language(task)) if isinstance(host, HostTool) else None
        options = []
        for s in self.skills.values():
            if s.name in disabled or (s.tools and not s.tools.intersection(available)):
                continue
            if s.metadata.get('team') == 'true':
                if not team or worker:
                    continue
                priority, reason = 90, 'team'
            elif s.name == explicit and not worker:
                priority, reason = 100, 'explicit'
            elif any(term in prompt for term in s.exclude):
                continue
            elif s.name in semantic and s.metadata.get('require-terms') != 'true':
                priority, reason = 80, 'semantic'
            elif (not worker and available and s.tools and s.tools.issuperset(available)
                  and s.metadata.get('scoped') == 'true'):
                priority, reason = 70, 'tool'
            elif s.name in inherited:
                priority, reason = 50, 'inherited'
            elif any(term in prompt for term in s.terms):
                priority, reason = 60, 'task'
            else:
                continue
            options.append((-priority, s.name, reason, s))
        selected = []
        remaining = MAX_CONTEXT
        for _, _, reason, s in sorted(options):
            if len(selected) >= MAX_SKILLS:
                break
            try:
                body = s.guidance(lang, language)
            except (ValueError, OSError):
                continue
            size = len(body) + len(s.name) + 5
            if size <= remaining:
                remaining -= size
                selected.append(Match(s.name, s.title(lang), body, reason, s.tools))
        return Selection(self, disabled, lang, tuple(selected))
