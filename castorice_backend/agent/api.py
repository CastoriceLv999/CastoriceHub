"""HTTP endpoints of the agent engine: event protocol v1 over Server-Sent Events.

POST   /api/v1/agent                                 start a turn; the response is its event stream
POST   /api/v1/agent/{message_id}/cancel             stop the turn
POST   /api/v1/agent/{message_id}/steer              add a message before the next model request;
                                                     {"queued": false} means send it as a new message
POST   /api/v1/agent/{message_id}/approvals/{id}     approve or decline a step: {"approved", "scope"};
                                                     the answer names the decision
GET    /api/v1/agent/{message_id}/tasks              the turn's background tasks (video), also after
                                                     the turn ended; `done` once its step shows the result
GET    /api/v1/agent/protocol                        event types, JSON schema and the tool list
GET    /api/v1/conversations                         stored conversations, most recent first
GET    /api/v1/conversations/{conversation_id}       one conversation with its steps, approvals,
                                                     citations and artifacts
DELETE /api/v1/conversations/{conversation_id}

The `message_id` and `conversation_id` come from the turn's `message.start` event. Turns are
stored in SQLite (storage/) as they stream. Approvals given "for this session" last for the
conversation while the backend runs; they are not stored. A video that is still rendering when its turn ends is
followed by `VideoTasks` (agent/local_tools.py), which this router starts and stops with the app.

The Agent model is a DashScope model or a model on the local Ollama server, as the settings choose.
A local model gets `local_registry`: the same tools without DashScope's built-in ones. Both search the
web and read pages with the tools of agent/web_search.py, which send the work to DashScope. A local
model's tokens cost nothing.
"""
from __future__ import annotations

import asyncio
import re
import json
import logging
import mimetypes
import uuid
from collections import OrderedDict
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import aclosing, asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote

import anyio
import httpx
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from .bilibili import official_account, upload_search, video_query, video_search, wants_navigation
from .capabilities import CapabilityRegistry, TEAM_TOOLS
from .desktop import close_request
from .skills import SkillLibrary
from .routing import Router, MAX_PROMPT
from .browser_intent import automation, goal as browser_goal
from .intent_rank import Ranker
from .tool_catalog import catalog as intent_catalog
from .app_dispatch import AppPolicy, dependencies
from .team_profiles import Profiles
from .capabilities import hub_review
from .mcp_tools import MCPTool
from .host_tools import bind as bind_host, md_settings_change
from . import video_session as video
from .host_protocol import Channel
from .local_code import HostTool, for_language, requested_language, standalone_program
from . import hybrid, planning, team
from .text import text as agent_text
from .events import EVENT_TYPES, PROTOCOL_VERSION, encode_sse, event_schema
from .embedded_browser import browser_for_prompt
from .local_tools import VideoTasks
from .pricing import ModelPrice, price_for
from .tools import Attachment, Source, ToolRegistry, ToolSpec, default_registry

logger = logging.getLogger(__name__)

MAX_CONVERSATIONS = 200
MAX_FILES = 20
LOCAL_PRICE = ModelPrice(Decimal(0), Decimal(0))
"""A model on this computer: its tokens are free; paid tools still count."""


class TurnRequest(BaseModel):
    messages: list[dict[str, Any]] = Field(min_length=1)
    """The conversation so far, as {'role': 'user' | 'assistant', 'content': str}; the last one is the user's."""
    files: list[str] = Field(default_factory=list, max_length=MAX_FILES)
    """Uploaded file ids. Images go to the model with the last message; documents can be searched
    with `search_documents`."""
    current_files: list[str] | None = Field(default=None, max_length=MAX_FILES)
    """Subset attached to this message, excluding documents carried forward by the native UI."""
    tools: list[str] | None = None
    """Tool names to offer; `None` offers the default set, `[]` none."""
    thinking: bool = True
    team: bool = False
    lang: Literal['zh-CN', 'en-US'] = 'zh-CN'
    conversation_id: str | None = Field(default=None, max_length=100)
    """From the first turn's `message.start`. Tools approved under the 'once' policy and permissions
    given "for this session" carry over within a conversation."""


class SteerRequest(BaseModel):
    text: str = Field(min_length=1, max_length=8000)


class ApprovalDecision(BaseModel):
    approved: bool
    scope: Literal['always', 'session', 'once'] | None = None
    """One of the event's `choices`, for a request that offers them."""
    target_index: int | None = Field(default=None, ge=0, strict=True)


@dataclass
class _Conversation:
    """What carries over between the turns of a conversation while the backend runs."""

    approved_tools: set[str] = field(default_factory=set)
    """Tools approved under the 'once' policy."""
    session_state: dict[str, Any] = field(default_factory=dict)
    """`ToolContext.session_state`, such as the folders allowed for this session."""


def agent_router(
    runtime: Callable[[str], Mapping[str, Any]],
    file_store: Mapping[str, Mapping[str, Any]],
    *,
    instructions: str | None = None,
    registry: ToolRegistry | None = None,
    local_registry: ToolRegistry | None = None,
    model_factory: Callable[[Mapping[str, Any]], Any] | None = None,
    log: Any = None,
    budget: Callable[[], Mapping[str, Any]] | None = None,
    inspect_local: Callable[[Mapping[str, Any]], Awaitable[list[str]]] | None = None,
    video_tasks: VideoTasks | None = None,
    enable_md_routes: bool = False,
    offline_documents: ToolSpec | None = None,
    module_configured: Callable[[str], bool] | None = None,
    skill_library: SkillLibrary | None = None,
    disabled_skills: Callable[[], list[str]] | None = None,
    custom_tools: Callable[[], tuple[MCPTool, ...]] | None = None,
    managed_status: Callable[[], dict] | None = None,
    setup: Callable | None = None,
    device_probe: Callable = hybrid.windows_device,
    health_transport: httpx.AsyncBaseTransport | None = None,
    team_data: Path | None = None,
    service=None,
    routing_transport: httpx.AsyncBaseTransport | None = None,
) -> APIRouter:
    """`runtime` is Configuration.runtime; `file_store` is the upload index in main.py.

    `registry` holds the tools for DashScope models and `local_registry` those for local models
    (by default `registry` without DashScope's built-in tools). `log` (storage.AgentLog) stores the
    turns; `budget` returns the cost caps from the settings, {'turn_cost_cap': CNY,
    'daily_cost_cap': CNY}, where 0 means no cap. `inspect_local` returns what a local model can do
    (Ollama's /api/show capabilities); tests replace it. `video_tasks` follows the videos that turns
    stopped waiting for; it resumes when the app starts and pauses when it stops.
    """
    registry = registry or default_registry()
    local_registry = local_registry or ToolRegistry(tool for tool in registry if tool.native is None)
    center = CapabilityRegistry(registry, local_registry, offline_documents, module_configured, custom_tools)
    ranker = Ranker()

    def intents(snapshot, route, lang):
        policy = route.get('routing') or {}
        if (not route.get('mode') or route.get('offline') or policy.get('enabled') is not True
                or not planning.validate_local(route)):
            return ()
        return intent_catalog(snapshot, lang, auto_mcp=policy.get('mcp') is True,
                              managed=managed_status() if managed_status else None)

    library = skill_library or SkillLibrary()
    disabled_skills = disabled_skills or (lambda: [])
    inspect_local = inspect_local or ollama_capabilities
    scheduler = hybrid.Scheduler(runtime, inspect_local, device_probe, health_transport)
    from .team_memory import TeamMemory
    memory = TeamMemory(team_data)
    roster = team.Roster()
    profiles = Profiles.default(team_data) if team_data else Profiles()

    @asynccontextmanager
    async def lifespan(app: Any) -> AsyncIterator[None]:
        if video_tasks is not None:
            _safely(video_tasks.resume)
        try:
            yield
        finally:
            if video_tasks is not None:
                await video_tasks.close()

    router = APIRouter(prefix='/api/v1/agent', lifespan=lifespan)
    turns: dict[str, Any] = {}
    conversations: OrderedDict[str, _Conversation] = OrderedDict()

    def active(message_id: str) -> Any:
        turn = turns.get(message_id)
        if turn is None:
            raise HTTPException(404, '这条回复已结束或不存在')
        return turn

    def conversation(conversation_id: str) -> _Conversation:
        if conversation_id in conversations:
            conversations.move_to_end(conversation_id)
        state = conversations.setdefault(conversation_id, _Conversation())
        while len(conversations) > MAX_CONVERSATIONS:
            conversations.popitem(last=False)
        return state

    def limits(engine: Any) -> Any:
        caps = budget() if budget else {}
        spent_today = Decimal(0)
        if log is not None and _cap(caps, 'daily_cost_cap') is not None:
            midnight = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
            spent_today = log.spent_since(midnight.timestamp())
        return engine.TurnLimits(turn_cost_cap=_cap(caps, 'turn_cost_cap'), daily_cost_cap=_cap(caps, 'daily_cost_cap'),
                                 spent_today=spent_today)

    async def prepare(req: TurnRequest, *, sources: tuple[tuple[Source, str], ...] = (),
                      allowed: set[str] | None = None,
                      route_snapshot: Mapping[str, Any] | None = None, compatibility: bool = False,
                      channel: Channel | None = None, app_policy: AppPolicy | None = None
                      ) -> tuple[Any, str, list[str], str]:
        """Build a single Turn. Both transports use the same routing, engine and limits."""
        engine = await asyncio.to_thread(_load_engine)
        original, history = _split_messages(req.messages)
        coding = app_policy.coding if app_policy else None
        requested_team = app_policy.team if app_policy else None
        team_work = requested_team if requested_team and requested_team.mode != 'off' else None
        disabled = frozenset(disabled_skills())
        explicit, prompt = (library.invocation(original) if allowed is None and not compatibility
                            else ('', original))
        if explicit and (explicit in disabled or not prompt):
            raise HTTPException(400, agent_text(req.lang, 'skills.disabled' if explicit in disabled else 'skills.task'))
        if req.current_files is not None and not set(req.current_files).issubset(req.files):
            raise HTTPException(400, '本轮附件与文件列表不一致')
        fresh_code = (allowed is None and not compatibility and req.tools is None and not req.team
                      and not req.current_files and standalone_program(prompt))
        # Skip old document IDs before resolving them. Expired files must not block a new example.
        custom_request = any(name.startswith('ext_') for name in req.tools or ())
        files = [] if (fresh_code or custom_request) and req.current_files == [] else req.files
        attachments, images = _load_files(files, file_store)
        if fresh_code and not images:
            history, attachments = [], []
        if route_snapshot is None:
            await scheduler.refresh()
        initial = runtime('agent')
        route = dict(route_snapshot if route_snapshot is not None else scheduler.resolve(
            prompt=prompt, images=bool(images), attachments=bool(attachments or sources),
            tools=req.tools, team=req.team or team.requested(prompt)))
        schedule = route.get('hybrid')
        remote = hybrid.guarded_cloud(route)
        if schedule and schedule['inference'] == 'unavailable':
            raise HTTPException(503, agent_text(req.lang, 'hybrid.' + schedule['reason']))
        if remote and (compatibility or hybrid.PRIVATE.search(prompt)):
            raise HTTPException(403, agent_text(req.lang, 'hybrid.' + ('compat' if compatibility else 'local_only')))
        def pinned():
            return runtime('agent') == initial and (not app_policy or app_policy.current())
        local = route.get('provider') == 'ollama'
        mode = 'local' if route.get('offline') else route.get('mode')
        cloud_only = planning.cloud_inference(route)
        mb = route.get('provider') == 'modelbest'
        if mb and not route.get('tools_verified') and req.tools:
            raise HTTPException(400, '面壁工具能力尚未验证，请在模型与功能中验证后再选择工具')
        if route.get('provider')=='openai_chat' and images:
            raise HTTPException(400,'当前自定义平台仅验证了文本与工具调用。')
        if mb and images:
            from providers.modelbest import VISION
            if route['model'] not in VISION:
                raise HTTPException(400, '所选面壁文本模型不支持图片，请切换为 MiniCPM-V')
        if mode is not None and not cloud_only and (mode not in ('local', 'hybrid') or not planning.validate_local(route)):
            raise HTTPException(400, agent_text(req.lang, 'auto.local_required'))
        if (allowed is None and mb and cloud_only and not remote and not compatibility and not req.tools and
                (req.team or team.requested(prompt))):
            from .team_request import TeamOptions
            if sources or attachments or explicit:
                raise HTTPException(400, agent_text(req.lang, 'hybrid.text_team'))
            team_work = TeamOptions(version=1, mode="on")
            history = []
        if team_work and (not (cloud_only or planning.validate_local(route))
                         or (cloud_only and hybrid.PRIVATE.search(prompt))):
            raise HTTPException(403, '团队请求需要可用的模型和允许的推理位置')
        if cloud_only and req.team and not remote and not team_work:
            raise HTTPException(400, agent_text(req.lang, 'cloud.single'))
        group = None
        if not team_work and (not cloud_only or remote) and allowed is None and (req.team or (req.tools is None and team.requested(prompt))):
            if remote and (attachments or req.tools):
                raise HTTPException(400, agent_text(req.lang, 'hybrid.text_team'))
            if req.team and req.tools is not None and not set(req.tools) <= TEAM_TOOLS:
                raise HTTPException(400, agent_text(req.lang, 'team.tools'))
            tasks = team.split_tasks(prompt, req.team)
            if not 1 <= len(tasks) <= team.LIMIT:
                raise HTTPException(400, agent_text(req.lang, 'team.limit'))
            group = (roster, tasks, local)
        audience = ('paired' if app_policy else 'compat' if compatibility else 'md' if allowed is not None
                    else 'team' if group else 'native')
        scoped = set(app_policy.requested) if app_policy else allowed
        privileged = bool(app_policy and any(hub_review(n) for n in scoped))
        automatic = bool(app_policy and app_policy.auto)
        if app_policy:
            if (allowed is None or compatibility or scoped != set(req.tools or ()) or not scoped <= allowed
                    or any(not set(dependencies(n)) <= scoped for n in scoped)):
                raise HTTPException(403, '所选工具或其依赖未获授权')
            if privileged:
                if sources:
                    raise HTTPException(400, '桌面、本机执行和 MCP 请求请单独发送，不附带文档上下文')
                history = []
            if not automatic and 'close_app' in scoped and not close_request(prompt):
                raise HTTPException(400, '请明确说明要退出的应用')
        snapshot = center.resolve(route, audience, grants=scoped, bilibili=not compatibility and not attachments
                                  and bool(official_account(prompt) or video_query(prompt)))
        if mode == 'local' and route.get('offline'):
            if req.tools is None and not group and requested_language(prompt):
                raise HTTPException(400, agent_text(req.lang, 'code.offline'))
            if video_query(prompt) or official_account(prompt):
                raise HTTPException(400, agent_text(req.lang, 'auto.offline'))
        selected_names = snapshot.browser_selection(req.tools) if audience == 'native' else None if automatic else req.tools
        if team_work and not coding:
            selected_names = []
        # A host with a visible surface owns its actions. Only select the separate Hub
        # window before dispatch, and only from the current grant-filtered snapshot.
        offered = set(channel.agreement.accepted) if channel else set()
        wanted = browser_goal(prompt)
        player = channel.agreement.offer.player if channel else None
        operation = video.request_key(wanted)
        native_video = bool(operation in offered and player and (
            video.handles(player, wanted.url) if wanted.url else video.supports_query(player, wanted.query)))
        bili = bool(official_account(prompt) or video_query(prompt))
        host_bili = bili and ('browser.open' in offered or (
            'video.play' in offered and player and 'bilibili' in player.providers))
        host_find = video.search_only(wanted) and ('video.search' in offered or (
            'video.series' in offered and video.is_series(wanted.query)))
        declared = host_find or host_bili or native_video or wanted and (
            ('browser.open' in offered and wanted.action in ('open', 'watch', 'play') and (wanted.url or wanted.query))
            or ('browser.media' in offered and not wanted.query and not wanted.url)
            or ('browser.interact' in offered and wanted.action in ('click', 'key', 'type')))
        manual_browser = bool(selected_names and 'mcp_browser' in selected_names
                              and set(selected_names) <= {'mcp_browser','mcp_read','mcp_click','mcp_refresh'})
        # Keep lookup and playback separately scoped. A browser grant alone is not
        # permission to query Bilibili. The verified URL exists for this turn only.
        host_latest = bool(official_account(prompt) and 'video.latest' in offered)
        bili_fallback = (bili and wants_navigation(prompt) and (host_latest or 'web_search' in snapshot.available)
                         and selected_names is None and not re.search(r'VS\s*Code|默认浏览器', prompt, re.I))
        browser_request = (not compatibility and not group and not explicit and not attachments and not sources
                           and not route.get('offline') and (
                               manual_browser and wanted and not bili or
                               selected_names is None and (bili_fallback or (not bili and automation(prompt)))
                               and (route.get('routing') or {}).get('enabled') is True))
        browser_entry = snapshot.entries.get('mcp_browser')
        use_browser = bool(browser_request and not declared and browser_entry
                           and browser_entry.reason in ('', 'runtime_missing')
                           and (manual_browser or automatic or audience == 'native'))
        if md_settings_change(channel) or (channel and channel.agreement.offer.studio_markdown):
            # The request belongs to the host settings UI, including when the
            # prompt contains words that usually select browser automation.
            use_browser = False
            selected_names = []
        if use_browser or (declared and manual_browser):
            selected_names = ['web_search'] if use_browser and bili_fallback and not host_latest else []
        if schedule and local and not schedule['local_tools'] and selected_names is None:
            selected_names = []
        if (automatic and requested_language(prompt) and 'run_host_code' not in snapshot.available
                and not (app_policy.request_access and app_policy.popup and app_policy.popup.chat)):
            raise HTTPException(403, '本轮未授权或无法使用本机执行，请检查语言和应用权限')
        if audience == 'native' and req.tools is None and not attachments and requested_language(prompt):
            host_entry = snapshot.entries.get('run_host_code')
            if host_entry and host_entry.reason == 'runtime_missing':
                raise HTTPException(400, agent_text(req.lang, 'cap.runtime_missing', tool=host_entry.title(req.lang)))
        for name in selected_names or ():
            entry = snapshot.entries.get(name)
            if entry is None or not entry.reason:
                continue
            if entry.reason == 'offline':
                raise HTTPException(400, agent_text(req.lang, 'auto.offline'))
            if entry.reason == 'mode':
                raise HTTPException(400, agent_text(req.lang, 'auto.cloud_required'))
            if entry.reason == 'disabled':
                raise HTTPException(400, agent_text(req.lang, 'mcp.disabled'))
            if entry.reason in ('runtime_missing', 'not_configured', 'dependency'):
                raise HTTPException(400, agent_text(req.lang, 'cap.' + entry.reason, tool=entry.title(req.lang)))
        cloud_preview = ''
        cloud_guard = None
        chosen = snapshot.entries.get(req.tools[0]) if req.tools and len(req.tools) == 1 else None
        if chosen and chosen.explicit and not chosen.reason:
            cloud = route['review']
            host = planning.disclosure(route)['execution']['review']['host']
            # Explicit cloud tools receive only the current prompt and requested reference images.
            history = []
            if req.tools != ['find_similar_image']:
                attachments, images = [], []
            else:
                attachments = [item for item in attachments if item.kind == 'image']
            cloud_preview = agent_text(req.lang, 'auto.cloud_tool', host=host, model=cloud['model'],
                                       tools=req.tools[0], images=', '.join(a.filename for a in attachments) or '—')
            cloud_preview += '\n\n' + prompt
            def cloud_guard():
                current_route = runtime('agent')
                return current_route.get('mode') == 'hybrid' and current_route.get('review') == cloud
            route, local = cloud, False
            snapshot = center.resolve(route)
        selected_registry = snapshot.registry
        if group and (remote or (schedule and not schedule['local_tools'])):
            tools = []
        elif group:
            tools = [t for t in selected_registry if req.tools is None or t.name in req.tools]
        else:
            tools = _select_tools(selected_registry, selected_names, attachments,
                                  cloud_registry=registry if local else None, prompt='' if compatibility else prompt,
                                  native_host=not compatibility and (allowed is None or app_policy is not None))
        if coding:
            from .coding import build_tools
            if channel or sources or attachments or group or history or automatic or compatibility:
                raise HTTPException(403, '编程任务需要独立的本轮授权')
            try:
                tools = build_tools(coding, app_policy.coding_owner, tools)
            except (ValueError, OSError):
                raise HTTPException(422, '编程运行环境或项目目录不可用') from None
        elif app_policy and selected_names == ['run_host_code'] and (language := requested_language(prompt)):
            tools = [for_language(tools[0], language)]
        if any(isinstance(t, MCPTool) and t.server.startswith('custom:') for t in tools):
            # An explicitly selected third-party service gets no prior conversation or attachment data.
            if req.current_files or (req.files and req.current_files is None):
                raise HTTPException(400, '自定义 MCP 命令仅支持文字，不支持附件。')
            history, attachments, images = [], [], []
        if scoped is not None and any(tool.name not in scoped for tool in tools if not (
                coding and coding.mode == 'project' and tool.name in
                {'code_project_read', 'code_project_patch', 'code_project_undo'})):
            raise HTTPException(403, '所选工具或其依赖未获授权')
        if channel and use_browser and host_latest:
            # Verification is a read operation. Keep it separate from the Hub's visible player.
            tools = [t for t in bind_host(channel, [], prompt) if t.name == 'host_video_latest']
        if channel and not use_browser:
            from .host_tools import studio_allowed
            studio = channel.agreement.offer.studio_markdown
            if studio and (not studio_allowed(channel.agreement.offer, route) or not app_policy
                           or not cloud_only or req.tools != [] or tools or attachments or sources or history
                           or group or team_work or coding or explicit or len(req.messages) != 1):
                raise HTTPException(403, 'Studio 文档请求范围已改变')
            if audience not in ('md', 'paired') or compatibility or (not studio and not planning.validate_local(route)):
                raise HTTPException(403, '宿主工具仅限已配对的本机模型请求')
            if any(t.name in ('run_host_code', 'close_app') or isinstance(t, MCPTool) for t in tools):
                raise HTTPException(400, '本机执行、退出应用或 MCP 必须与宿主操作分开发送')
            tools = bind_host(channel, tools, prompt)
        notice = app_policy.notice if app_policy else None
        direct_app = (app_policy.direct_app if app_policy and (automatic or app_policy.popup) and not channel
                      and any(t.name == 'launch_app' for t in tools) else '')
        launch_tool = None
        if (notice and app_policy.popup and app_policy.popup.provisional and automatic and not channel
                and not sources and not attachments and not scoped and not group and app_policy.direct_app):
            # Only pass this to the dedicated approval path. A missing permission
            # must never expose the launch function to the model or general router.
            proposal = center.resolve(route, 'paired', grants={'launch_app'})
            launch_tool = proposal.registry.get('launch_app')
            if launch_tool:
                direct_app, notice = app_policy.direct_app, None
                privileged = True
        if automatic and not attachments and not sources and not group:
            from .media_agent import parse as media_request
            if media_request(prompt) is not None:
                # A missing player should never turn a song title into an app lookup.
                direct_app = ''
                tools = [t for t in tools if t.name not in ('launch_app','search_apps','close_app')]
        if direct_app:
            launch_tool = launch_tool or next(t for t in tools if t.name == 'launch_app')
            tools = []
            history = []
        code_info = notice.message if notice else ''
        if not team_work and audience == 'native' and not explicit and (not attachments or req.current_files == []):
            code_info = library.answer(prompt, snapshot.available, req.lang, disabled)
            if not code_info and req.tools is None:
                code_info = snapshot.answer(prompt, req.lang)
        thinking = req.thinking
        if code_info or direct_app:
            thinking = False
        elif local:
            capabilities = route.get('_capabilities') or await inspect_local(route)
            _check_local_model(route.get('model'), capabilities, tools)
            if capabilities and 'vision' not in capabilities:
                images = []  # The model still sees the file list, so it can read the image with OCR.
            route['can_think'] = not capabilities or 'thinking' in capabilities
            thinking = thinking and route['can_think']
        elif not route.get('api_key'):
            raise HTTPException(400, '未配置 API Key，请在设置中填写')
        factory = model_factory or engine.build_model
        model = factory(route)
        if schedule:
            model = scheduler.wrap(model, route, pinned)
        offer_actions = bool(app_policy and app_policy.proposals and not compatibility and not channel
                             and not sources and not attachments and not images and not group and not direct_app
                             and not notice and not code_info and not route.get('offline') and not cloud_preview
                             and (not local or not capabilities or 'tools' in capabilities))
        coordination = None
        # A single compound instruction in Team can be planned. Explicit lines stay independent.
        single_goal = group is not None and len(group[1]) == 1
        cloud_planning = (remote and not attachments and not hybrid.TOOL_TASK.search(prompt)
                          and (not req.tools or single_goal) and not explicit and not channel and not privileged)
        if (not requested_team and not team_work and not coding and not offer_actions and mode and not use_browser and (not cloud_only or cloud_planning) and not privileged and not channel and not compatibility and not code_info and (not group or single_goal) and not images
                and not (official_account(prompt) or video_query(prompt))
                and not any(t.name in ('run_host_code', 'close_app') or isinstance(t, MCPTool) for t in tools)
                and (single_goal or allowed is not None or req.tools is None or
                     (req.tools and set(req.tools) <= TEAM_TOOLS and 'read_file' in req.tools))
                and planning.candidate(prompt)):
            group = None
            cloud = route.get('review') or {}
            review = None if single_goal else planning.disclosure(route)['execution']['review']
            def current():
                now = runtime('agent')
                return now.get('mode') == mode and now.get('review') == cloud
            coordination = planning.Coordination(roster, (lambda: factory(cloud)) if review else None,
                                                 review['host'] if review else '', cloud.get('model', ''), current,
                                                 cloud_lead=cloud_planning)
        skills = None
        if not team_work and not coding and not compatibility and not code_info and not cloud_preview:
            skills = library.select(prompt, tools, req.lang, disabled, explicit=explicit,
                                    team=bool(group or coordination))
        if explicit and (not skills or not any(s.name == explicit for s in skills.matches)):
            raise HTTPException(400, agent_text(req.lang, 'skills.unavailable'))
        router = None
        policy = route.get('routing') or {}
        if use_browser and skills and not code_info and not coordination:
            def browser_catalog(view):
                enabled = manual_browser or (route.get('routing') or {}).get('mcp') is True
                return tuple(i for i in intent_catalog(view, req.lang, auto_mcp=enabled) if i.name == 'mcp_browser')
            recommendation = browser_catalog(snapshot)
            router = Router(route.get('base_url',''), route.get('model',''), prompt, tuple(tools), skills, (),
                            (browser_entry.spec,), browser_only=True, current=pinned, recommendations=recommendation,
                            refresh=lambda: browser_catalog(center.resolve(route, audience, grants=scoped)),
                            setup=setup if not app_policy or app_policy.setup or browser_entry.reason == '' else None)
        elif (mode and local and not channel and ((audience == 'native' and req.tools is None) or automatic) and not explicit
                and skills and not coordination and policy.get('enabled') is True
                and len(prompt) <= MAX_PROMPT and (len(tools) > 1 or (automatic and any(
                    n.startswith('mcp_') for n in scoped)))
                and not (official_account(prompt) or video_query(prompt))
                and all(t.default and not t.native and t.name not in ('close_app', 'run_host_code') for t in tools)):
            # Keep the original offer for ambiguous classification. MCP requires separate opt-in.
            optional = ()
            def routed_intents(view):
                if app_policy:
                    return () if route.get('offline') else intent_catalog(view, req.lang, auto_mcp=policy.get('mcp') is True)
                return intents(view, route, req.lang)
            recommendations = () if attachments else routed_intents(snapshot)
            if policy.get('mcp') is True and not route.get('offline') and not attachments:
                executable = {item.name for item in recommendations if item.state == 'available'}
                optional = tuple(t for t in selected_registry if isinstance(t, MCPTool) and t.name in executable)
            def current_selection():
                if schedule:
                    return pinned()
                if app_policy and not app_policy.current():
                    return False
                now = runtime('agent')
                return all(now.get(key) == route.get(key) for key in (
                    'provider', 'model', 'base_url', 'routing', 'mode', 'offline'))
            router = Router(route['base_url'], route['model'], prompt, tuple(tools), skills,
                            tuple(sorted({a.kind for a in attachments})), optional,
                            current=current_selection, transport=routing_transport, recommendations=recommendations,
                            ranker=ranker, refresh=lambda: routed_intents(center.resolve(route, audience, grants=scoped)),
                            setup=setup if recommendations and (not app_policy or app_policy.setup) else None)
        conversation_id = req.conversation_id or f'conv_{uuid.uuid4().hex}'
        carried = conversation(conversation_id)
        if allowed is not None:
            carried.session_state['session_grants_only'] = True
        notes = _dated(instructions)
        if offer_actions:
            from .media_proposals import proposals
            tools=[*tools,*proposals(bili=app_policy.bili_proposal, media_tools=app_policy.media_tools)]
            if 'request_bili_live' in app_policy.media_tools:
                notes += '\n看直播用 request_bili_live，找已发布的视频才使用视频搜索。'
            if 'request_radio' in app_policy.media_tools:
                notes += '\n听网易云电台或播客用 request_radio，不能替换为同名歌曲或桌面应用。'
            if app_policy.bili_proposal:
                notes+='\n用户要求在 B 站查找或播放视频时，调用 request_bilibili，由应用确认和核验结果。不要自行编造链接或改为手动操作指南。'
            notes+='\n用户请求歌曲、影视播放或当天天气时，用对应的 request_* 工具向应用提出请求。有歧义时只调用 ask_media_kind，不调用网页搜索或启动应用。只从用户提问和本次对话提取信息，不得包含私密数据或链接。由应用单独确认执行，不要冒充已执行。'
        if tools and not compatibility:
            notes += '\n' + agent_text(req.lang, 'cap.boundary')
        if mode == 'local':
            notes += '\n' + agent_text(req.lang, 'auto.boundary' if route.get('offline') else 'public.boundary')
        if cloud_only:
            notes += '\n' + agent_text(req.lang, 'cloud.boundary', destination=planning.disclosure(route)['execution']['destination'])
            if (remote or team_work) and not code_info and not direct_app:
                preview = {'prompt': prompt}
                if history:
                    preview['history'] = history
                if sources:
                    preview['excerpts'] = [{'title': s.title, 'text': body} for s, body in sources]
                if attachments:
                    preview['attachments'] = [item.filename for item in attachments]
                if group:
                    preview['tasks'] = group[1]
                cloud_preview = agent_text(req.lang, 'hybrid.preview', model=route['model'],
                                           host=planning.disclosure(route)['execution']['destination'],
                                           images=len(images)) + '\n\n' + json.dumps(preview, ensure_ascii=False, indent=2)
            if mb and not route.get('tools_verified'):
                notes += '\n' + agent_text(req.lang, 'modelbest.no_tools')
            def cloud_guard():
                if schedule:
                    return pinned()
                now = runtime('agent')
                return planning.cloud_inference(now) and all(now.get(k) == route.get(k) for k in (
                    'connection', 'api_key', 'base_url', 'model', 'routing', 'tools_verified', 'allow_points'))
        if team_work:
            if (channel or group or attachments or sources or history or compatibility or
                    (not coding and tools) or offer_actions or direct_app or code_info):
                raise HTTPException(403, '团队模式只使用当前任务和独立授权的运行环境')
            if cloud_only:
                cloud_preview = team_work.disclosure(req.lang) + '\n' + cloud_preview
        pending_tools = {}
        if offer_actions and app_policy.request_access and app_policy.popup and app_policy.popup.chat:
            app_catalogue=center.application_tools()
            candidates=center.resolve(route,'paired',grants=set(app_catalogue))
            visible={t.name for t in tools}
            listing=[name+' (本轮已选)' for name in sorted(visible)]
            for name,entry in candidates.entries.items():
                if name not in app_catalogue or name in visible:
                    continue
                spec=entry.spec
                required=set(spec.requires)|set(dependencies(name))
                reason=entry.reason
                if not reason and not required<=app_policy.granted:
                    reason='dependency'
                if not reason and (spec.native or not spec.handler or not spec.parameters or entry.explicit):
                    reason='provider_only'
                if name.startswith('ext_') and name not in app_policy.granted:
                    # Private third-party definitions are not exported to an unpaired caller.
                    continue
                if not reason:
                    pending_tools[name]=spec
                listing.append(name+' · '+entry.title(req.lang)+' ('+(reason or ('已授权' if name in app_policy.granted else '可申请'))+')')
            if listing:
                notes+='\n当前应用工具目录。已授权或可申请的工具直接提出函数调用，等待应用确认。应用操作由本机执行，不要因为你在云端而拒绝调用。不可用时说明原因，不要声称已经执行。'+', '.join(listing)
        turn = engine.Turn(model, prompt, images=images, attachments=attachments, history=history, tools=tools, sources=sources,
                           instructions=notes, thinking=thinking, lang=req.lang, limits=limits(engine),
                           price=LOCAL_PRICE if local else price_for(route.get('model')),
                           approved_tools=carried.approved_tools, session_state=carried.session_state,
                           conversation_id=conversation_id, team=group, coordination=coordination,
                           cloud_preview=cloud_preview, cloud_guard=cloud_guard, code_info=code_info,
                           access_notice=notice.public() if notice else None, direct_app=direct_app,
                           launch_tool=launch_tool, launch_review=app_policy.popup if app_policy else None,
                           browser_owner=app_policy.pairing_id if app_policy else 'native',
                           skills=skills, router=router, app_guard=app_policy.current if app_policy else None,
                           schedule=schedule, inference_model=route.get('model', ''),
                           cloud_results=cloud_only and not compatibility,
                           cloud_destination=(route['model'] + ' · ' + planning.disclosure(route)['execution']['destination'])
                           if cloud_only else '')
        if coding:
            from .coding import CodingSession
            turn.coding = CodingSession(coding)
        if team_work:
            from .team_work import TeamSession
            memo = memory.bind(app_policy.client_id,app_policy.pairing_id,route) if app_policy and app_policy.pairing_id else None
            turn.team_work = TeamSession(turn, team_work, roster, cloud_only, memory=memo)
        turn.requestable=pending_tools
        turn.granted=app_policy.granted if app_policy else frozenset()
        return turn, original, [item.file_id for item in attachments], route.get('model')

    async def run_events(turn: Any, record: Any, *, external: bool = False) -> AsyncIterator[Any]:
        # External controls have their own authenticated namespace.
        if not external:
            turns[turn.message_id] = turn
        events = turn.events()
        try:
            async for event in events:
                if record is not None:
                    _safely(lambda: record.record(event))
                yield event
        finally:
            if not external:
                turns.pop(turn.message_id, None)
            # Stop the model and tools even if Starlette cancelled this task.
            turn.cancel()
            if record is not None:
                _safely(record.close)
            with anyio.move_on_after(5, shield=True):
                await events.aclose()
            if video_tasks is not None:
                _safely(lambda: video_tasks.settle(turn.message_id))

    @router.post('')
    async def start_turn(req: TurnRequest) -> StreamingResponse:
        if (req.conversation_id or '').startswith('md_'):
            raise HTTPException(403, '请使用 Studio 接口继续此会话')
        turn, prompt, files, model = await prepare(req)
        record = _safely(lambda: log.start_turn(conversation_id=turn.conversation_id, message_id=turn.message_id,
                                                prompt=prompt, files=files, model=model)) if log else None

        async def stream():
            async with aclosing(run_events(turn, record)) as events:
                async for event in events:
                    yield encode_sse(event)

        return StreamingResponse(stream(), media_type='text/event-stream',
                                 headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})

    @router.post('/{message_id}/cancel')
    async def cancel_turn(message_id: str) -> dict[str, bool]:
        active(message_id).cancel()
        return {'ok': True}

    @router.post('/{message_id}/steer')
    async def steer_turn(message_id: str, req: SteerRequest) -> dict[str, bool]:
        return {'queued': active(message_id).steer(req.text)}

    @router.post('/{message_id}/approvals/{approval_id}')
    async def decide_approval(message_id: str, approval_id: str, req: ApprovalDecision) -> dict[str, Any]:
        """The answer's `decision` is 'declined', 'once', 'session' or 'always'. "Always" is saved
        before the answer. A failed save falls back to the narrowest offered scope."""
        try:
            decision = active(message_id).decide(approval_id, req.approved, req.scope, req.target_index)
        except ValueError as exc:
            raise HTTPException(400, '这项审批不提供所选的允许方式') from exc
        if decision is None:
            raise HTTPException(404, '没有等待处理的审批')
        if log is not None:
            _safely(lambda: log.approval_decided(message_id, approval_id, req.approved))
        return {'ok': True, 'decision': decision}

    @router.get('/{message_id}/tasks')
    async def turn_tasks(message_id: str) -> dict[str, Any]:
        """For a page that lost the turn's stream: it reloaded, or the backend restarted."""
        return {'tasks': await asyncio.to_thread(log.message_tasks, message_id) if log is not None else []}

    def inventory(lang: str) -> dict[str, Any]:
        route = scheduler.resolve()
        snapshot = center.resolve(route)
        rows = snapshot.public(lang)
        policy = route.get('routing') or {}
        semantic = policy.get('enabled') is True and bool(route.get('mode')) and planning.validate_local(route)
        auto_mcp = semantic and policy.get('mcp') is True and not route.get('offline')
        for row in rows:
            if row.get('server') and not row['server'].startswith('custom:') and row['available'] and auto_mcp:
                row['explicit_only'] = False
        return {'capability_version': 1, 'tools': rows, 'languages': snapshot.languages(),
                'intent_catalog': [item.public() for item in intents(snapshot, route, lang)],
                'routing': {'enabled': semantic, 'mcp': auto_mcp},
                'provider': route.get('provider'), 'model': route.get('model'), **planning.disclosure(route),
                'skills': library.inventory(snapshot.available, lang, disabled_skills()),
                'invalid_skills': library.invalid, 'team_tools': center.resolve(route, 'team').available,
                'team': {'leader': team.LEADER, 'members': team.MEMBERS, 'limit': team.LIMIT},
                'team_profiles': profiles.catalog()}

    @router.get('/team/avatars/{key}.gif')
    async def team_avatar(key: str, request: Request, v: str = ''):
        from .md_bridge import local_only
        local_only(request)
        if ('authorization' in request.headers or request.headers.get('sec-fetch-site') != 'same-origin'
                or request.headers.get('sec-fetch-dest') != 'image'):
            raise HTTPException(403, '请通过配对应用的团队头像接口访问')
        return await asyncio.to_thread(profiles.avatar, key, request, v)

    @router.get('/capabilities', response_class=JSONResponse)
    async def capabilities(lang: Literal['zh-CN', 'en-US'] = 'zh-CN', refresh: bool = False) -> JSONResponse:
        await scheduler.refresh(force=refresh)
        return JSONResponse(await asyncio.to_thread(inventory, lang), headers={'Cache-Control': 'no-store'})

    @router.get('/protocol')
    async def protocol(lang: Literal['zh-CN', 'en-US'] = 'zh-CN') -> dict[str, Any]:
        await scheduler.refresh()
        return {'version': PROTOCOL_VERSION, 'events': list(EVENT_TYPES), 'schema': event_schema(),
                **await asyncio.to_thread(inventory, lang)}

    if enable_md_routes:
        from .md_bridge import md_router
        if log is None:
            raise ValueError('Studio requires persistent receipts')
        root = APIRouter()
        root.include_router(router)
        root.include_router(md_router(lambda module: scheduler.resolve(module, paired=True), log, center, prepare,
                                      run_events, refresh=scheduler.refresh, profiles=profiles, service=service, memory=memory))
        return root
    return router


def conversations_router(log: Any) -> APIRouter:
    """Read and delete the conversations that `log` (storage.AgentLog) stored."""
    router = APIRouter(prefix='/api/v1/conversations')

    @router.get('')
    async def list_conversations(limit: int = Query(50, ge=1, le=500), offset: int = Query(0, ge=0)) -> dict[str, Any]:
        return {'conversations': await asyncio.to_thread(log.conversations, limit, offset)}

    @router.get('/{conversation_id}')
    async def read_conversation(conversation_id: str) -> dict[str, Any]:
        conversation = await asyncio.to_thread(log.conversation, conversation_id)
        if conversation is None:
            raise HTTPException(404, '会话不存在')
        return conversation

    @router.delete('/{conversation_id}')
    async def delete_conversation(conversation_id: str) -> dict[str, bool]:
        if not await asyncio.to_thread(log.delete_conversation, conversation_id):
            raise HTTPException(404, '会话不存在')
        return {'ok': True}

    return router


def _load_engine() -> Any:
    # Pydantic AI takes about 2 s to import. It loads on the first turn, in a worker thread so the
    # event loop keeps serving other requests. A plain import keeps PyInstaller aware of the module.
    from . import engine
    return engine


async def ollama_capabilities(route: Mapping[str, Any]) -> list[str]:
    """What a local model can do ('completion', 'tools', 'vision', 'thinking'), from Ollama's /api/show.
    An empty list means Ollama did not say."""
    model = route.get('model')
    try:
        async with httpx.AsyncClient(timeout=15, trust_env=False) as client:
            response = await client.post(str(route.get('base_url') or '').rstrip('/') + '/api/show', json={'model': model})
    except httpx.HTTPError as exc:
        raise HTTPException(502, '无法连接本机 Ollama，请确认 Ollama 正在运行') from exc
    if response.status_code == 404:
        raise HTTPException(400, f'Ollama 中没有模型 {model}，请先下载，或在设置中更换 Agent 模型')
    if response.status_code >= 400:
        raise HTTPException(502, f'Ollama 返回 HTTP {response.status_code}，请检查 Ollama 是否正常运行')
    try:
        info = response.json()
        if route.get('mode') and (not isinstance(info, dict) or info.get('remote_host') or info.get('remote_model')
                                  or not info.get('model_info')):
            raise HTTPException(400, agent_text('zh-CN', 'auto.local_required'))
        capabilities = info.get('capabilities')
    except (ValueError, AttributeError):
        if route.get('mode'):
            raise HTTPException(400, agent_text('zh-CN', 'auto.local_required')) from None
        return []
    return [str(item) for item in capabilities] if isinstance(capabilities, list) else []


def _dated(instructions: str | None) -> str:
    """The instructions with today's date. Models do not know it; without it a small local model
    guessed one when it answered about "today"."""
    note = f'今天是 {datetime.now().astimezone().date().isoformat()}。'
    return f'{instructions}\n\n{note}' if instructions else note


def _check_local_model(model: Any, capabilities: list[str], tools: list[ToolSpec]) -> None:
    if not capabilities:
        return
    if 'completion' not in capabilities:
        raise HTTPException(400, f'{model} 不是对话模型，不能用作 Agent；请在设置中更换')
    if tools and 'tools' not in capabilities:
        raise HTTPException(400, f'本机模型 {model} 不支持工具调用，不能用作 Agent；请换用支持工具调用的模型，例如 qwen3.5')


def _select_tools(registry: ToolRegistry, names: list[str] | None, attachments: list[Attachment], *,
                  cloud_registry: ToolRegistry | None = None, prompt: str = '', native_host: bool = True) -> list[ToolSpec]:
    """The turn's tools. `cloud_registry` is given for a local model, to name the tools it cannot use."""
    if cloud_registry is not None and names:
        unavailable = [name for name in names if registry.get(name) is None and cloud_registry.get(name) is not None]
        if unavailable:
            titles = '、'.join(cloud_registry.get(name).title('zh-CN') for name in unavailable)  # type: ignore[union-attr]
            raise HTTPException(400, f'本机模型不能使用：{titles}。请换用其他工具，或在设置中把 Agent 改为百炼模型')
    try:
        selected = registry.select(names, has_image=any(item.kind == 'image' for item in attachments),
                                   has_document=any(item.kind == 'document' for item in attachments))
        if names and 'run_host_code' in names and names != ['run_host_code']:
            raise HTTPException(400, '本机执行必须单独选择，不能和其他工具混用')
        servers = {s.server for s in selected if isinstance(s, MCPTool)}
        if servers:
            if not native_host or not names or len(servers) != 1 or any(not isinstance(s, MCPTool) for s in selected):
                raise HTTPException(400, '请单独选择一个 MCP 服务')
            return selected
        if any(t.name == 'close_app' for t in selected):
            if native_host and not attachments and close_request(prompt):
                return [registry.get('close_app')]
            selected = [t for t in selected if t.name != 'close_app']
        if native_host and names is None and prompt and not attachments:
            host = registry.get('run_host_code')
            if isinstance(host, HostTool) and (language := requested_language(prompt)):
                return [for_language(host, language)]
        if names is None and any(item.name == 'run_python' for item in selected):
            # Keep the paid provider interpreter an explicit choice on the native Agent page.
            selected = [item for item in selected if item.name != 'run_code']
        if names is None and prompt and registry.get('open_in_app_browser'):
            browser = browser_for_prompt(prompt)
            if browser != 'open_url':
                selected = [tool for tool in selected if tool.name != 'open_url']
                if browser:
                    selected.append(registry.get(browser))
        # A single, named Bilibili upload has a first-party source. Keep the user's browser choice,
        # and never let a generic search digest, a different tool or a paid retry choose the video.
        account = official_account(prompt)
        query = video_query(prompt) if not account else None
        if (account or query) and not attachments and any(t.name == 'web_search' for t in selected):
            browsers = [t for t in selected if t.name in ('open_url', 'open_in_app_browser')
                        and wants_navigation(prompt)]
            return [upload_search(account) if account else video_search(query), *browsers]
        return selected
    except KeyError as exc:
        raise HTTPException(400, f'未知工具：{exc.args[0]}') from exc
    except ValueError as exc:
        raise HTTPException(400, '所选工具需要先上传文档' if exc.args[0] == 'document' else '所选工具需要先上传图片') from exc


def _safely(action: Callable[[], Any]) -> Any:
    """Storage problems are logged; they never break the turn the user is waiting for."""
    try:
        return action()
    except Exception:
        logger.exception('Could not store the agent turn')
        return None


def _cap(caps: Mapping[str, Any], key: str) -> Decimal | None:
    value = caps.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        return None
    return Decimal(str(value))


def _upload_url(path: Path) -> str:
    """main.py serves the upload folder at /uploads."""
    return '/uploads/' + quote(path.name)


def _split_messages(messages: list[dict[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
    conversation = [message for message in messages
                    if message.get('role') in ('user', 'assistant') and isinstance(message.get('content'), str)]
    if not conversation or conversation[-1]['role'] != 'user' or not conversation[-1]['content'].strip():
        raise HTTPException(400, '请输入用户消息')
    return conversation[-1]['content'], conversation[:-1]


def _load_files(file_ids: list[str], file_store: Mapping[str, Mapping[str, Any]]
                ) -> tuple[list[Attachment], list[tuple[bytes, str]]]:
    """The turn's attachments; images also as bytes for the model."""
    attachments, images = [], []
    for file_id in dict.fromkeys(file_ids):
        meta = file_store.get(file_id)
        if not meta or not meta['path'].is_file():
            raise HTTPException(404, '附件不存在，请重新上传')
        if meta['type'] == 'image':
            media_type = mimetypes.guess_type(str(meta['path']))[0] or 'image/png'
            images.append((meta['path'].read_bytes(), media_type))
            attachments.append(Attachment(file_id, meta['filename'], 'image', url=_upload_url(meta['path'])))
        elif meta['type'] == 'text':
            attachments.append(Attachment(file_id, meta['filename'], 'document', url=_upload_url(meta['path'])))
        else:
            raise HTTPException(400, 'Agent 暂不支持视频附件')
    return attachments, images
