"""Resolve the tools a Castorice client may use from one policy and runtime snapshot.

ToolRegistry owns the implementations. This module owns availability, audience, dependencies
and approval metadata. Public rows are constructed explicitly, never by serializing a route.
"""
from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from typing import Any, Literal, get_args

from .local_code import HostTool, capability_answer
from .text import text
from .host_languages import Language
from .mcp_tools import MCPTool
from .planning import cloud_inference, validate_local
from .public_web import public_tools
from .tools import ToolRegistry, ToolSpec

Audience = Literal['native', 'md', 'paired', 'compat', 'team']
# New tools must opt in to restricted modes and to each non-native client.
OFFLINE = frozenset({'run_python', 'create_chart', 'search_documents', 'ocr_image', 'list_folder', 'read_file',
                     'search_apps', 'launch_app', 'open_folder', 'close_app'})
PUBLIC = frozenset({'web_search', 'web_extract', 'open_url', 'open_in_app_browser'})
ON_DEVICE = OFFLINE | PUBLIC | {'run_host_code'}
EXTERNAL_TOOLS = frozenset({'web_search', 'web_extract', 'create_chart', 'run_code', 'search_images',
                            'list_folder', 'read_file', 'generate_image', 'generate_video', 'run_python'})
CHAT_TOOLS = frozenset({'web_search', 'web_extract'})
APP_ACTIONS = frozenset({'search_apps', 'launch_app', 'close_app', 'open_folder', 'open_url', 'run_host_code'})
SETUP_GRANT = 'allow_mcp_setup'


def hub_review(name: str) -> bool:
    return name in {'code_project_read', 'code_project_patch', 'code_project_undo'} or name in APP_ACTIONS or name in ('app_permission','cloud_export', 'cloud_inference') or name.startswith(('mcp_', 'ext_'))

TEAM_TOOLS = frozenset({'run_python', 'list_folder', 'read_file'})
CLOUD_ONLY = frozenset({'run_code', 'search_images', 'find_similar_image'})
REVIEW_EACH = frozenset({'web_search', 'web_extract', 'generate_image', 'generate_video'})
_TARGET = frozenset({'list_folder', 'read_file', 'launch_app', 'open_folder'})
_EVERY = frozenset({'close_app', 'open_url', 'open_in_app_browser'})
_MODULES = {'web_search': 'web_search', 'web_extract': 'web_search',
            'generate_image': 'image', 'generate_video': 'video'}


def review_policy(spec: ToolSpec, mode: str | None, compatibility: bool = False) -> ToolSpec:
    if mode and not compatibility and spec.name in REVIEW_EACH:
        return replace(spec, approval='always', approval_preview=spec.approval_preview or
                       (lambda args, lang: args.model_dump_json(indent=2)))
    return spec


@dataclass(frozen=True)
class Capability:
    spec: ToolSpec
    local: bool
    implementation: str
    reason: str = ''
    explicit: bool = False

    @property
    def confirmation(self) -> str:
        if isinstance(self.spec, MCPTool) or self.spec.approval == 'always' or self.spec.name in _EVERY or self.explicit:
            return 'each'
        if self.spec.name in _TARGET:
            return 'target'
        return 'session' if self.spec.approval == 'once' else 'none'

    @property
    def state(self) -> str:
        if self.reason in ('runtime_missing', 'not_configured'):
            return 'missing'
        if self.reason:
            return 'blocked'
        return 'approval_required' if self.confirmation != 'none' else 'available'

    def title(self, lang: str) -> str:
        return text(lang, 'cap.cloud_code') if self.spec.name == 'run_code' else self.spec.title(lang)

    def public(self, lang: str) -> dict:
        tool = self.spec
        row = dict(name=tool.name, title=self.title(lang), label=tool.label(lang),
                   risk=tool.risk, approval=tool.approval, confirmation=self.confirmation,
                   explicit_only=self.explicit,
                   default=tool.default and not self.explicit,
                   needs_image=tool.needs_image, needs_document=tool.needs_document,
                   requires=list(tool.requires), local=self.local, available=not self.reason,
                   state=self.state, reason=self.reason or None, implementation=self.implementation)
        if isinstance(tool, HostTool):
            row['languages'] = list(tool.languages)
        if isinstance(tool, MCPTool):
            row.update(server=tool.server, explicit_only=True)
        if tool.name == 'open_in_app_browser':
            row['requires_window'] = 'vscode'
        return row


@dataclass(frozen=True)
class Snapshot:
    entries: dict[str, Capability]
    registry: ToolRegistry

    @property
    def available(self) -> list[str]:
        return [name for name, cap in self.entries.items() if not cap.reason]

    def public(self, lang: str) -> list[dict]:
        return [item.public(lang) for item in self.entries.values()]

    def browser_selection(self, names: list[str] | None) -> list[str] | None:
        """The native browser presets include optional search helpers. Keep direct URLs usable."""
        if not names or not set(names).intersection({'open_url', 'open_in_app_browser'}):
            return names
        return [name for name in names if name not in CHAT_TOOLS or
                (name in self.entries and not self.entries[name].reason)]

    def answer(self, prompt: str, lang: str) -> str:
        """Only the native client may request the machine inventory in a chat response."""
        host = self.entries.get('run_host_code')
        if host and isinstance(host.spec, HostTool):
            sandbox = self.entries.get('run_python')
            reply = capability_answer(prompt, host.spec.languages, lang,
                                      offline=host.reason == 'offline',
                                      sandbox=bool(sandbox and not sandbox.reason))
            if reply:
                return reply
        question = prompt.strip().casefold().rstrip('？?。!！')
        if not re.fullmatch(r'(?:你|遐蝶|agent)?(?:现在|当前|目前)?(?:能做什么|会做什么|'
                            r'(?:有|支持|可以使用|能使用|能用|能调用)(?:哪些|什么)(?:工具|能力|功能))|'
                            r'能力清单|工具清单|what can you do|what tools (?:are available|can you use)', question):
            return ''
        lines = [text(lang, 'cap.overview')]
        for key in ('available', 'approval_required', 'blocked', 'missing'):
            titles = [cap.title(lang) for cap in self.entries.values() if cap.state == key]
            if titles:
                lines.append('**' + text(lang, 'cap.' + key) + '**  ' + ('、' if lang == 'zh-CN' else ', ').join(titles))
        return '\n\n'.join(lines)

    def languages(self) -> list[dict]:
        cap = self.entries.get('run_host_code')
        if not cap or not isinstance(cap.spec, HostTool):
            return []
        return [dict(name=name, installed=name in cap.spec.languages,
                     state=cap.state if name in cap.spec.languages else 'missing',
                     reason=cap.reason if name in cap.spec.languages else 'runtime_missing')
                for name in get_args(Language)]


class CapabilityRegistry:
    def __init__(self, registry: ToolRegistry, local_registry: ToolRegistry,
                 offline_documents: ToolSpec | None = None,
                 configured: Callable[[str], bool] | None = None,
                 custom_tools: Callable[[], tuple[MCPTool, ...]] | None = None):
        self.custom_tools = custom_tools
        self.catalog = registry
        self.local = local_registry
        self.documents = offline_documents
        self.configured = configured
        self.public = {t.name: t for t in public_tools()}
        self.md_catalog = {t.name: t for t in registry if t.name in EXTERNAL_TOOLS
                           and not (t.needs_image or t.needs_document)}

    def resolve(self, route: Mapping[str, Any], audience: Audience = 'native', *,
                grants: set[str] | None = None,
                bilibili: bool = False) -> Snapshot:
        if audience not in ('native', 'md', 'paired', 'compat', 'team'):
            raise ValueError('Unknown client')
        offline = bool(route.get('offline'))
        mode = 'local' if offline else route.get('mode')
        on_device = mode == 'local'
        local = route.get('provider') == 'ollama'
        mb = route.get('provider') in ('modelbest','openai_chat')
        visible = self.local if local or mb else self.catalog
        paired = audience == 'paired'
        external = audience in ('md', 'compat', 'paired')
        if external and grants is None:
            grants = set()
        entries: dict[str, Capability] = {}
        resolved = ToolRegistry()
        modules = {}
        extras = self.custom_tools() if self.custom_tools and audience in ('native', 'paired') else ()
        for base in (*self.catalog, *extras):
            if paired and isinstance(base, MCPTool) and base.server.startswith('custom:'):
                if not base.paired_name:
                    continue
                base = replace(base, name=base.paired_name)
            name = base.name
            if audience not in ('native', 'paired') and isinstance(base, MCPTool):
                continue
            extra_app = paired and (name in APP_ACTIONS or isinstance(base, MCPTool))
            if external and not extra_app and (name not in self.md_catalog or (audience == 'compat' and name not in CHAT_TOOLS)):
                continue
            if audience == 'team' and name not in TEAM_TOOLS:
                continue
            custom = isinstance(base, MCPTool) and base.server.startswith('custom:')
            local_spec = base if custom else self.local.get(name)
            spec = base if custom else visible.get(name)
            reason = ''
            explicit = audience == 'native' and mode == 'hybrid' and name in CLOUD_ONLY
            if grants is not None and name not in grants:
                reason = 'not_granted'
            elif (route.get('hybrid', {}).get('inference') == 'unavailable'
                  or (local and route.get('hybrid') and not route['hybrid']['local_tools'])):
                reason = 'model'
            elif mb and (not cloud_inference(route) or not route.get('tools_verified')
                         or name in CLOUD_ONLY | {'generate_image', 'generate_video', 'open_in_app_browser'}
                         or (name == 'search_documents' and not self.documents)):
                reason = 'model'
            elif extra_app and not (validate_local(route) or cloud_inference(route)):
                reason = 'model'
            elif offline and name not in OFFLINE:
                reason = 'offline'
            elif (on_device or cloud_inference(route)) and audience == 'compat':
                reason = 'client'
            elif isinstance(base, MCPTool) and not (validate_local(route) or cloud_inference(route)):
                reason = 'model'
            elif isinstance(base, MCPTool) and not base.enabled():
                reason = 'disabled'
            elif on_device and name not in ON_DEVICE and not isinstance(base, MCPTool):
                reason = 'mode'
            elif audience == 'team' and name != 'run_python' and not validate_local(route):
                reason = 'model'
            elif explicit:
                spec = base
                if not (route.get('review') or {}).get('api_key'):
                    reason = 'not_configured'
            elif (on_device or mb) and name in self.public and local_spec:
                spec = self.public[name]
            elif mode and audience != 'compat' and name == 'search_documents':
                spec = self.documents if on_device else self.documents or spec
            elif on_device and spec and spec.native:
                reason = 'mode'
            if not spec:
                reason = reason or 'model'
                spec = base
            spec = review_policy(spec, mode, audience == 'compat')
            if (paired and name == 'search_apps') or (
                    cloud_inference(route) and not spec.native and not isinstance(spec, MCPTool)
                    and not spec.approval_preview and name not in {'launch_app', 'open_folder'} | _EVERY):
                spec = replace(spec, approval='always', approval_preview=lambda args, lang: args.model_dump_json())
            implementation = 'cloud' if spec.native or name in _MODULES else 'local'
            if isinstance(spec, MCPTool):
                implementation = 'mcp'
            if (on_device or mb) and name in self.public:
                implementation = 'public'
            if bilibili and name == 'web_search' and not reason:
                implementation = 'public'
            if not reason and self.configured and implementation == 'cloud' and name in _MODULES:
                module = _MODULES[name]
                if module not in modules:
                    modules[module] = self.configured(module)
                if not modules[module]:
                    reason = 'not_configured'
            if isinstance(spec, HostTool):
                spec = spec.live()
                if not reason and not spec.languages:
                    reason = 'runtime_missing'
            if not reason and spec.ready:
                try:
                    if not spec.ready():
                        reason = 'runtime_missing'
                except OSError:
                    reason = 'runtime_missing'
            if not reason and audience == 'compat' and spec.approval != 'auto':
                reason = 'client'
            if not reason and any(not resolved.get(dep) for dep in spec.requires):
                reason = 'dependency'
            if name == 'run_code' and self.catalog.get('run_python'):
                spec = replace(spec, default=False)
            entries[name] = Capability(spec, bool(local_spec), implementation, reason, explicit)
            # Hybrid cloud-only tools are advertised for explicit choice only. The actual
            # turn builds a second snapshot against the approved cloud route.
            if not reason and not explicit:
                resolved.add(spec)
        return Snapshot(entries, resolved)

    def application_tools(self):
        """Catalog used only in the hub's application settings and grant validation."""
        result = {**self.md_catalog, **{t.name: t for t in self.catalog
                                      if t.name in APP_ACTIONS or isinstance(t, MCPTool)}}
        if self.custom_tools:
            for tool in self.custom_tools():
                if tool.paired_name:
                    result[tool.paired_name] = replace(tool, name=tool.paired_name)
        return result
