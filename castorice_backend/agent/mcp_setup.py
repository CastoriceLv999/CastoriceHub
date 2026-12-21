"""A pre-model, turn-local MCP installation and activation. No installer is offered to a model."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Callable

from .custom_mcp import CustomServices
from .mcp_bridge import ADDONS, MODULES, TITLES, VERSIONS, BridgeError
from .mcp_install import CATALOG, prerequisite
from .mcp_tools import Empty, MCPTool, mcp_tools
from .text import text
from .tools import Rendered, ToolError, ToolSpec


@dataclass
class Setup:
    services: CustomServices
    key: str
    names: tuple[str, ...]
    labels: tuple[str, ...]
    version: str
    activation: bool
    current: Callable[[], bool]
    generation: str = ''
    tools: tuple[MCPTool, ...] = ()
    expired: bool = False
    activate_only: bool = False

    @property
    def installer(self):
        return self.services.installer

    @property
    def title(self):
        return TITLES.get(self.key) or ADDONS[self.key]['title']

    def valid(self):
        manager = self.installer
        return (not self.expired and not manager.closed and manager.online() and self.current()
                and manager.hub.installing != self.key and VERSIONS[self.key] == self.version
                and manager.generations.get(self.key, '') == self.generation)

    def spec(self, stage):
        labels = {lang: text(lang, 'setup.' + stage) for lang in ('zh-CN', 'en-US')}
        async def handle(context, args):
            if not self.valid():
                raise ToolError(text(context.lang, 'routing.changed'))
            details = dict(service=self.title, version=self.version, operations=', '.join(self.labels),
                           source='PyPI (uv)' if self.key in MODULES else 'npm')
            if stage == 'install' and (missing := prerequisite(self.key)):
                raise ToolError(text(context.lang, 'setup.prerequisite', reason=missing))
            summary = text(context.lang, 'setup.review_' + stage, **details)
            if stage == 'install' and self.activation:
                summary += '\n' + text(context.lang, 'setup.separate')
            await context.approve(summary, choices=('once',))
            if not self.valid():
                raise ToolError(text(context.lang, 'routing.changed'))
            if stage == 'install':
                await self._install(context)
            if stage == 'activate' or not self.activation:
                await self._load(context)
            return dict(server=self.key, version=self.version, operations=list(self.names),
                        loaded=[t.name for t in self.tools])

        return ToolSpec('mcp_' + stage, labels, labels, default=False, risk='local',
                        parameters=Empty, handler=handle, timeout=2100 if stage == 'install' else 60,
                        render=lambda data, args, lang: Rendered(
                            text(lang, 'setup.' + ('loaded' if data['loaded'] else 'installed'), service=self.title),
                            output=data))

    async def _install(self, context):
        manager = self.installer
        server = (manager.addons if self.key in ADDONS else manager.hub.servers)[self.key]
        # Another request may have finished setup while the user was reading the card.
        if server.installed():
            raise ToolError(text(context.lang, 'routing.changed'))
        try:
            job = manager.start(self.key)
        except BridgeError as exc:
            raise ToolError(text(context.lang, 'mcp.' + str(exc))) from None
        task = manager.task
        previous = ''
        try:
            while not task.done():
                if not self.current() or not manager.online():
                    raise ToolError(text(context.lang, 'routing.changed'))
                if job['detail'] != previous:
                    previous = job['detail']
                    await context.progress(detail=previous)
                await asyncio.wait([task], timeout=.35)
            # Allow the installer's completion callback to release the shared slot.
            await asyncio.sleep(0)
        finally:
            if not task.done() and manager.task is task and job['state'] == 'running':
                manager.cancel(self.key, job['token'])
            if not task.done():
                await asyncio.gather(task, return_exceptions=True)
        if task.cancelled() or job['state'] != 'completed':
            raise ToolError(text(context.lang, 'setup.stopped', detail=job['detail']))
        self.generation = job['token']
        if not self.valid():
            raise ToolError(text(context.lang, 'setup.changed'))

    async def _load(self, context):
        try:
            if self.key in ADDONS:
                self.tools = await self.services.for_turn(self.key, self.names, self.valid)
            else:
                scoped = self.installer.hub.for_turn(self.key, self.valid)
                self.tools = tuple(t for t in mcp_tools(scoped) if t.server == self.key and t.name in self.names)
            if (not self.valid() or len(self.tools) != len(self.names)
                    or not all(t.enabled() and t.ready() for t in self.tools)):
                raise ValueError('stale')
        except Exception:
            self.tools = ()
            raise ToolError(text(context.lang, 'setup.changed')) from None


def plan_setup(services, router, result):
    """Bind a single reviewed package to the exact missing operations. Ignore client and model metadata."""
    if (not services or not services.installer or not result.resumable or len(result.needs) != 1
            or router.attachments or not router.refresh):
        return None
    row, = result.needs
    key = row['server']
    activate_only = (getattr(router, 'browser_only', False) and row['state'] == 'manual'
                     and key == 'playwright' and row['tools'] == ['mcp_browser'])
    if (key not in CATALOG or (not activate_only and row['state'] not in ('missing', 'missing_disabled')) or row['input']
            or row['version'] != VERSIONS[key]):
        return None
    names = set(row['tools'])
    if key == 'playwright' and names & {'mcp_click', 'mcp_refresh'}:
        names.add('mcp_read')
    selected = [item for item in router.recommendations if item.server == key and item.name in names
                and item.state == row['state'] and not item.needs_input(router.prompt)]
    if not selected or len(selected) != len(names):
        return None
    if key in ADDONS:
        if not names <= {'managed_' + name for name in ADDONS[key]['methods']}:
            return None
    elif not names <= {t.name for t in mcp_tools(services.installer.hub) if t.server == key}:
        return None
    revision = services.config.value['revision']
    def current():
        return services.config.value['revision'] == revision and router.current()
    return Setup(services, key, tuple(t.name for t in selected), tuple(t.title for t in selected),
                 VERSIONS[key], row['state'] == 'missing_disabled' or key in ADDONS, current,
                 generation=services.installer.generations.get(key, ''), activate_only=activate_only)
