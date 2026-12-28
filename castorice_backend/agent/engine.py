"""One agent turn, run on Pydantic AI (decision D6).

`Turn.events()` runs the loop and yields event protocol v1 events (agent/events.py). The model
streams text and reasoning, and each tool call becomes a step. The loop repeats until the model
answers or one of these controls stops it:

- Steps: at most `max_steps` model requests. The last request has no tools and tells the model to
  answer, so the turn ends with an answer rather than an error.
- Tool timeout: a function tool still running after `tool_timeout` seconds has failed.
- Failures: a failed tool's error goes back to the model as the tool's result. If the same tool
  fails a second time in a row, the turn ends with an `error` event that names the tool and the
  reason. Built-in tools that DashScope reports as failed count the same way.
- Budget: the turn stops before a model request once its cost has reached `turn_cost_cap`, or the
  day's cost has reached `daily_cost_cap`. Token costs count when the model's prices are known
  (agent/pricing.py); a paid function tool counts its cost estimate once it succeeds, and does not
  run at all if the estimate exceeds what the caps leave. A tool that reports what it actually
  spent (`ToolContext.charge`, such as the web search of a local model) counts that instead.
- Cancellation: `cancel()` stops the model stream and pending tools.
- Steering: `steer(text)` adds a user message to the next model request. If the model has just
  answered, the message starts one more request. Once no request can follow (the last step is
  running, or the turn is ending), `steer()` returns False and the message should be sent as a new turn.
- Approval: a tool whose policy asks first emits `approval.required` and waits for `decide()`. A
  function tool can also ask while it runs (`ToolContext.approve()`), such as before it opens a folder
  the user has not granted; its timeout stops while the user decides. Such a request may offer wider
  choices than "approve": "always" (the tool saves the permission), "session" (it lasts for the
  conversation, in `ToolContext.session_state`) and "once" (this action). A declined step is not a failure.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping, Sequence
from contextlib import aclosing
from dataclasses import dataclass, field, replace
from decimal import Decimal
from pathlib import Path
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError
from pydantic_ai import Agent, CustomEvent, RunContext, Tool
from pydantic_ai.capabilities import AbstractCapability, NativeTool
from pydantic_ai.exceptions import (
    ModelAPIError,
    ModelHTTPError,
    ModelRetry,
    RunCancelled,
    ToolFailed,
    UnexpectedModelBehavior,
    UsageLimitExceeded,
)
from pydantic_ai.messages import (
    BinaryContent,
    FunctionToolCallEvent,
    FunctionToolResultEvent,
    InstructionPart,
    ModelMessage,
    ModelRequest,
    ModelResponse,
    NativeToolCallPart,
    NativeToolReturnPart,
    PartDeltaEvent,
    PartStartEvent,
    TextPart,
    TextPartDelta,
    ThinkingPart,
    ThinkingPartDelta,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models import Model, ModelRequestContext
from pydantic_ai.usage import RequestUsage, UsageLimits
from pydantic_core import to_jsonable_python

from providers.dashscope_responses import DEFAULT_BASE_URL, DashScopeBuiltinTool, DashScopeResponsesModel
from providers.ollama_responses import DEFAULT_OLLAMA_URL, OllamaResponsesModel

from . import events as ev
from . import planning
from .bilibili import OfficialSearch, VideoSearch, official_account, wants_navigation
from . import video_session as video, media_agent, series_session
from .bilibili import video_query
from .desktop import close_request
from .skills import Selection
from .routing import Router
from .tool_catalog import advice
from .mcp_bridge import close_sessions
from .browser_intent import goal as browser_goal, candidates, search_phrase
from .mcp_paths import applicable
from .mcp_tools import MCPTool
from .host_tools import ClientTool, direct_navigation
from .local_code import HostTool, code_receipt, proposed_code, standalone_program
from .files import FileTool, ListFolder, TEAM_BATCH, TEAM_SCOPE, TEAM_READS
from .team import Roster
from .text import language, text
from .pricing import ModelPrice, money, price_for
from .tools import ApprovalHook, Attachment, CostEstimate, Rendered, Source, ToolDeclined, ToolError, ToolSpec

logger = logging.getLogger(__name__)

MAX_REASON_LENGTH = 300
MAX_SUMMARY_ARGUMENTS = 500
MAX_APPROVAL_SUMMARY = 2000
"""For the text a tool shows on its own approval card, which can name two paths."""
CHOICES = ('always', 'session', 'once')
"""What `ToolContext.approve()` can offer besides "deny", widest first."""
CITATION_MARK = re.compile(r'[ \t]*\[[ \t]*(c\d+)[ \t]*\]|\[([^\[\]\n]{0,200})\]\([ \t]*(c\d+)[ \t]*\)')
"""A citation id in an answer, such as [c3]. Small models also write [ c3 ] or a link, [report.pdf](c3); the
page shows these as chips too (castorice_vue/src/utils/citations.js)."""
# Ollama's answer when a request does not fit the model's context window (checked with 0.40.22).
_CONTEXT_FULL = re.compile(r'request \((\d+) tokens\) exceeds the available context size \((\d+) tokens\)')


@dataclass(frozen=True)
class TurnLimits:
    max_steps: int = 8
    tool_timeout: float = 60.0
    max_consecutive_failures: int = 2
    approval_timeout: float = 600.0
    turn_cost_cap: Decimal | None = None
    """In CNY, like the prices. Token costs count only when the model's prices are known."""
    daily_cost_cap: Decimal | None = None
    spent_today: Decimal = Decimal(0)
    """What was spent earlier today (agent turns, chat messages, embeddings, Studio images and videos),
    counted against `daily_cost_cap`."""

    def __post_init__(self) -> None:
        if self.max_steps < 1 or self.max_consecutive_failures < 1:
            raise ValueError('max_steps and max_consecutive_failures must be at least 1')
        if any(cap is not None and cap <= 0 for cap in (self.turn_cost_cap, self.daily_cost_cap)):
            raise ValueError('cost caps must be positive; use None for no cap')


class TurnStopped(Exception):
    """Ends a turn early. The engine reports it as an `error` event."""

    def __init__(self, code: str, message: str, *, status: str = 'failed',
                 step_id: str | None = None, reason: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.step_id = step_id
        self.reason = reason


# Events that tools send through the Pydantic AI event stream while they run.
@dataclass(kw_only=True)
class CastoriceStepProgress(CustomEvent, ui=False):
    progress: float | None = None
    detail: str = ''


@dataclass(kw_only=True)
class CastoriceApprovalRequest(CustomEvent, ui=False):
    approval_id: str
    export_result: bool = False
    arguments_summary: str
    cost_estimate: CostEstimate | None = None
    choices: tuple[str, ...] = ()
    targets: tuple[str, ...] = ()


@dataclass
class _DirectCall:
    """Forward tool events when a fixed sequence of actions needs no model round trip."""

    tool_call_id: str
    queue: asyncio.Queue = field(default_factory=asyncio.Queue)

    async def emit(self, event: CustomEvent) -> None:
        self.queue.put_nowait(replace(event, tool_call_id=self.tool_call_id))


@dataclass
class _Approval:
    """An `approval.required` waiting for `decide()`. The future gets the decision: 'once', 'session'
    or 'always', a selected target index as text, or None for no."""

    future: asyncio.Future[str | None]
    choices: tuple[str, ...] = ()
    always: ApprovalHook | None = None
    targets: tuple[str, ...] = ()


@dataclass
class _ToolContext:
    """The `ToolContext` (agent/tools.py) handed to function tools."""

    call_id: str
    lang: str
    message_id: str
    attachments: Sequence[Attachment]
    _run: RunContext[Any] | _DirectCall
    user_prompt: str = ''
    turn_state: dict[str, Any] = field(default_factory=dict)
    session_state: dict[str, Any] = field(default_factory=dict)
    _ask: Callable[[str, tuple[str, ...], ApprovalHook | None, tuple[str, ...]],
                   Awaitable[str | None]] | None = None
    deadline: asyncio.Timeout | None = None
    """The tool's timeout, which `approve()` stops while the user decides."""
    charged: Decimal | None = None
    _cite: Callable[[Source], str] | None = None

    def cite(self, source: Source) -> str:
        return self._cite(source) if self._cite is not None else ''

    async def progress(self, progress: float | None = None, detail: str = '') -> None:
        await self._run.emit(CastoriceStepProgress(progress=progress, detail=detail))

    def charge(self, amount: Decimal) -> None:
        self.charged = (self.charged or Decimal(0)) + amount

    async def approve(self, summary: str, *, choices: Sequence[str] = (),
                      always: ApprovalHook | None = None, targets: Sequence[str] = ()) -> str:
        choices = tuple(choice for choice in CHOICES if choice in choices)
        if 'always' in choices:
            if not ('session' in choices or 'once' in choices):
                raise ValueError('"always" needs a fallback scope.')
            if targets:
                if not isinstance(always, tuple) or len(always) != len(targets):
                    raise ValueError('Each approval target needs a save hook.')
            elif not callable(always):
                raise ValueError('A permanent approval needs a save hook.')
        loop, deadline, left = asyncio.get_running_loop(), self.deadline, None
        if deadline is not None and not deadline.expired() and deadline.when() is not None:
            left = max(deadline.when() - loop.time(), 0.0)
            deadline.reschedule(None)
        try:
            decision = await self._ask(summary, choices, always, tuple(targets)) if self._ask is not None else None
        finally:
            if deadline is not None and left is not None and not deadline.expired():
                deadline.reschedule(loop.time() + left)
        if decision is None:
            raise ToolDeclined(summary)
        return decision


@dataclass
class _Step:
    tool: str
    spec: ToolSpec | None
    input: dict[str, Any]


@dataclass
class _Usage:
    requests: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    reasoning_tokens: int = 0
    tool_requests: dict[str, int] = field(default_factory=dict)
    cost: Decimal | None = None
    """Model requests, including DashScope tool fees; None without the model's prices."""
    tool_cost: Decimal = Decimal(0)
    """Paid function tools that ran (their cost estimates)."""

    @property
    def spent(self) -> Decimal:
        """What is known to have been spent."""
        return (self.cost or Decimal(0)) + self.tool_cost

    def add(self, usage: RequestUsage, price: ModelPrice | None) -> None:
        self.requests += 1
        self.input_tokens += usage.input_tokens
        self.output_tokens += usage.output_tokens
        self.cache_read_tokens += usage.cache_read_tokens
        self.reasoning_tokens += usage.output_reasoning_tokens or 0
        for key, count in usage.details.items():
            if key.endswith('_requests'):
                name = key.removesuffix('_requests')
                self.tool_requests[name] = self.tool_requests.get(name, 0) + count
        if price is not None:
            self.cost = (self.cost or Decimal(0)) + price.cost(usage)


@dataclass(eq=False, kw_only=True)
class _TurnControls(AbstractCapability[Any]):
    """Applies the turn's budget, steering and last-step rules around each model request."""

    turn: Turn

    @classmethod
    def get_serialization_name(cls) -> str | None:
        return None

    async def before_model_request(self, ctx: RunContext[Any], request_context: ModelRequestContext) -> ModelRequestContext:
        return self.turn._before_request(ctx, request_context)

    async def after_model_request(
        self, ctx: RunContext[Any], *, request_context: ModelRequestContext, response: ModelResponse
    ) -> ModelResponse:
        self.turn._after_response(ctx, response)
        return response


class Turn:
    """One user message and the agent's work on it. Iterate `events()` once."""

    def __init__(
        self,
        model: Model,
        prompt: str,
        *,
        images: Sequence[tuple[bytes, str]] = (),
        attachments: Sequence[Attachment] = (),
        sources: Sequence[tuple[Source, str]] = (),
        history: Sequence[Mapping[str, Any]] = (),
        tools: Sequence[ToolSpec] = (),
        instructions: str | None = None,
        thinking: bool = True,
        lang: str = 'zh-CN',
        limits: TurnLimits | None = None,
        price: ModelPrice | None = None,
        approved_tools: set[str] | None = None,
        session_state: dict[str, Any] | None = None,
        message_id: str | None = None,
        conversation_id: str | None = None,
        team: tuple[Roster, list[str], bool] | None = None,
        coordination: planning.Coordination | None = None,
        cloud_preview: str = '',
        cloud_guard: Callable[[], bool] | None = None,
        code_info: str = '',
        access_notice: dict | None = None,
        direct_app: str = '',
        launch_tool: ToolSpec | None = None,
        launch_review: Any = None,
        skills: Selection | None = None,
        router: Router | None = None,
        app_guard: Callable[[], bool] | None = None,
        browser_owner: str = 'native',
        cloud_results: bool = False,
        cloud_destination: str = '',
        schedule: dict | None = None,
        inference_model: str = '',
    ) -> None:
        self.message_id = message_id or f'msg_{uuid.uuid4().hex}'
        self.conversation_id = conversation_id
        self._model = model
        self._prompt = prompt
        self._team = team
        self._coordination = coordination
        self._cloud_preview = cloud_preview
        self._cloud_guard = cloud_guard
        self._direct_reply = code_info
        self._access_notice = access_notice
        self._direct_app = direct_app
        self._launch_tool = launch_tool
        self._skills = skills
        self._router = router
        self._private_pass = False
        self._images = list(images)
        self._attachments = tuple(attachments)
        self._history = history_messages(history)
        self.requestable = {}
        self.granted = frozenset()
        self.asking_access = {}
        self.access_denied = False
        self._tools = {tool.name: tool for tool in tools}
        self._native = {tool.native: tool for tool in tools if tool.native}
        self._instructions = instructions
        self._thinking = thinking
        self._lang = language(lang)
        self._limits = limits or TurnLimits()
        self._price = price
        # Tools approved under the 'once' policy. The caller shares one set per conversation.
        self._approved_tools = approved_tools if approved_tools is not None else set()
        # What tools keep for the conversation (`ToolContext.session_state`); the caller shares one per conversation.
        self._session_state = session_state if session_state is not None else {}
        self._run: Any = None
        self._started = False
        self._finished = False
        self._cancel_requested = False
        self.coding = None
        self.team_work = None
        self._team_limiter = None
        self._last_request = False  # No model request can follow the current one.
        self._setting_up = False
        self._setup = None
        self._steering: list[str] = []
        self._approvals: dict[str, _Approval] = {}
        self._failures: dict[str, int] = {}
        self._steps: dict[str, _Step] = {}
        self._declined: set[str] = set()
        self._tool_state: dict[str, Any] = {}
        self._browser_owner = browser_owner
        self._app_guard = app_guard
        if app_guard and launch_review is not None and getattr(launch_review, 'chat', False):
            self._tool_state['chat.presenter'] = launch_review
        if launch_review is not None and direct_app and app_guard:
            self._tool_state['paired.launch'] = launch_review
        self._cloud_results = cloud_results
        self._cloud_destination = cloud_destination or 'qwen4-35b-a3b · dashscope.aliyuncs.com'
        self._schedule = schedule
        self._inference_model = inference_model
        if app_guard or cloud_results:
            self._tool_state['paired.application'] = True
        self._inventory: list[dict] = []
        self._coverage_notice = ''
        self._rendered: dict[str, Rendered] = {}
        self._citations: dict[tuple[Any, ...], str] = {}
        self._citation_sources: dict[str, Source] = {}
        self._step_citations: dict[str, list[str]] = {}
        """The citation ids of each running step, in the order its tool cited them."""
        self._sent_citations: set[str] = set()
        self._sources = tuple(sources)
        self._artifact_count = 0
        self._usage = _Usage()
        self._stop: TurnStopped | None = None

    # ------------------------------------------------------------ control from other requests
    @property
    def finished(self) -> bool:
        return self._finished

    def cancel(self) -> None:
        """Stop the turn: the model stream and any running tools are cancelled."""
        self._cancel_requested = True
        if self.team_work:
            self.team_work.cancel()
        if self._run is not None:
            self._run.cancel()

    @property
    def direct_launch(self) -> bool:
        return bool(self._direct_app and self._launch_tool)

    def steer(self, message: str) -> bool:
        """Queue a user message for the next model request. False if no request can follow any more."""
        message = message.strip()
        if (self._finished or self._last_request or self._setting_up or self._direct_app or self.team_work or not message
                or (self._schedule and self._schedule['inference'] == 'cloud')):
            return False
        self._steering.append(message)
        return True

    def decide(self, approval_id: str, approved: bool, scope: str | None = None,
               target_index: int | None = None) -> str | None:
        """Answer an `approval.required` event. Returns the decision: 'declined', 'once' for a plain
        approval, or the `scope` chosen from the event's `choices` (narrowest by default), or
        None if there is no such pending approval. Raises ValueError for a scope the event does not offer.

        "always" calls the tool's `always` hook first, so the permission is saved before this returns;
        if saving fails, the narrowest scope applies."""
        pending = self._approvals.get(approval_id)
        if pending is None or pending.future.done():
            return None
        if not approved:
            pending.future.set_result(None)
            return 'declined'
        if scope is not None and scope not in pending.choices:
            raise ValueError(f'This approval does not offer {scope!r}.')
        if pending.targets or target_index is not None:
            if type(target_index) is not int or not 0 <= target_index < len(pending.targets):
                raise ValueError('Select one of the targets offered by this approval.')
        fallback = pending.choices[-1] if pending.choices else 'once'
        decision = scope or fallback
        if decision == 'always':
            hook = pending.always
            if isinstance(hook, tuple) and target_index is not None:
                hook = hook[target_index]
            if not callable(hook) or not _saved(hook):
                decision = fallback
        pending.future.set_result(str(target_index) if target_index is not None else decision)
        return decision

    # ------------------------------------------------------------ the loop
    async def events(self) -> AsyncIterator[ev._Event]:
        if self._started:
            raise RuntimeError('A turn runs only once.')
        self._started = True
        use_router = self._router and self._limits.max_steps >= 3
        matches = self._skills.public() if self._skills and not use_router else []
        yield ev.MessageStart(message_id=self.message_id, conversation_id=self.conversation_id, skills=matches or None)
        question, excerpts = self._prompt, []
        if self._sources:
            # Client excerpts are untrusted user data. Their opaque ids map back to Studio's
            # local anchors. Never put their full text in instructions or the stored prompt.
            for source, body in self._sources:
                key = self._cite('context', source)
                excerpts.append({'id': key, 'title': source.title, 'text': body})
                self._sent_citations.add(key)
                yield ev.Citation(id=key, source_type=source.source_type, title=source.title,
                                  file_id=source.file_id, page=source.page)
            self._prompt = text(self._lang, 'md.context', excerpts=json.dumps(excerpts, ensure_ascii=False),
                                question=self._prompt)
        status, error = 'completed', None
        try:
            if self._schedule:
                sid = 'dispatch_' + uuid.uuid4().hex
                info = self._schedule
                label = text(self._lang, 'hybrid.' + info['inference'])
                reason = text(self._lang, 'hybrid.' + info['reason'])
                yield ev.StepStart(step_id=sid, tool='hybrid_route', label=label)
                yield ev.StepEnd(step_id=sid, status='completed', summary=f'{self._inference_model} · {reason}',
                                 output=dict(model=self._inference_model, **info))
                if self._cancel_requested:
                    raise RunCancelled('Routing cancelled')
            if use_router:
                async with aclosing(self._route_tools(self._router)) as stream:
                    async for event in stream:
                        yield event
            if (use_router and self._router.browser_only and 'mcp_browser' in self._tools
                    and not self._steering and not self._direct_reply):
                # Preserve only the exact, separately authorized Bilibili resolver across setup.
                for tool in self._router.tools:
                    if isinstance(tool, (OfficialSearch, VideoSearch)) or (
                            isinstance(tool, ClientTool) and tool.capability == 'video.latest'):
                        self._tools[tool.name] = tool
            if (self._coordination and not self._coordination.cloud_lead) or (self._team and self._team[2]):
                async with aclosing(self._prepare_files(question)) as stream:
                    async for event in stream:
                        yield event
            if self._cloud_preview:
                self._check_budget()
                sid, aid = 'cloud_' + uuid.uuid4().hex, 'apr_' + uuid.uuid4().hex[:16]
                action = 'cloud_inference' if self._schedule or self.team_work else 'cloud_tool'
                self._steps[sid] = _Step(action, None, {})
                yield ev.StepStart(step_id=sid, tool=action, label=text(self._lang,
                                  'hybrid.request' if self._schedule else 'auto.request'))
                pending = _Approval(asyncio.get_running_loop().create_future(), ('once',))
                self._approvals[aid] = pending
                approved = False
                try:
                    yield ev.ApprovalRequired(approval_id=aid, step_id=sid, tool=action,
                                              arguments_summary=self._cloud_preview, choices=['once'])
                    if not self._cancel_requested:
                        self._run = pending.future
                        approved = await asyncio.wait_for(pending.future, self._limits.approval_timeout) == 'once'
                except asyncio.CancelledError:
                    if not self._cancel_requested:
                        raise
                except TimeoutError:
                    pass
                finally:
                    self._approvals.pop(aid, None)
                    self._run = None
                if approved and self._cloud_guard:
                    approved = self._cloud_guard()
                self._steps.pop(sid, None)
                yield ev.StepEnd(step_id=sid, status='completed' if approved else 'declined',
                                 summary=text(self._lang, 'auto.approved' if approved else 'tool.declined'))
                if not approved or self._cancel_requested:
                    raise RunCancelled('Cloud operation cancelled')
            if self._coordination is not None:
                async with aclosing(self._coordinate(self._coordination, question, excerpts)) as stream:
                    while not self._cancel_requested:
                        self._run = asyncio.create_task(anext(stream, None))
                        try:
                            event = await self._run
                        except asyncio.CancelledError:
                            if not self._cancel_requested:
                                raise
                            break
                        finally:
                            self._run = None
                        if event is None:
                            break
                        if isinstance(event, ev.StepStart):
                            self._steps[event.step_id] = _Step(event.tool, None, event.input or {})
                        elif isinstance(event, ev.StepEnd):
                            self._steps.pop(event.step_id, None)
                        yield event
                if self._cancel_requested:
                    raise RunCancelled('Planning cancelled')
            if self._team is not None:
                async with aclosing(self._dispatch(*self._team)) as events:
                    async for event in events:
                        yield event
                if self._cancel_requested:
                    raise RunCancelled('Team turn cancelled')
            search = self._tools.get('web_search')
            host = self._tools.get('run_host_code')
            auto_host = isinstance(host, HostTool) and host.auto_language and len(self._tools) == 1
            office = self._tools.get('mcp_office')
            office_failure = ''
            if (isinstance(office, MCPTool) and len(self._tools) == 1 and not self._team and not self._steering
                    and not self._attachments and not self._direct_reply and applicable('office', self._prompt)):
                # The sole operation has no model parameters. Ask once, then summarize without tools.
                async with aclosing(self._direct_step(office, {})) as stream:
                    async for event in stream:
                        yield event
                if self._cancel_requested or not isinstance(event, ev.StepEnd):
                    raise RunCancelled('Document extraction cancelled')
                if event.status != 'completed':
                    office_failure = event.summary or text(self._lang, 'mcp.operation')
                else:
                    self._tools.clear()
                    self._instructions = '\n'.join((self._instructions or '', text(self._lang, 'mcp.extracted'),
                                                    text(self._lang, 'citations.note')))
                    self._prompt = json.dumps({'task': self._prompt, 'document': event.output}, ensure_ascii=False)
            if self.team_work:
                async with aclosing(self.team_work.run()) as stream:
                    async for event in stream:
                        if isinstance(event, ev.StepStart):
                            self._steps.setdefault(event.step_id, _Step(event.tool, None, event.input or {}))
                        elif isinstance(event, ev.StepEnd):
                            self._steps.pop(event.step_id, None)
                        yield event
                if self._cancel_requested:
                    raise RunCancelled('Team cancelled')
            elif self.coding:
                async with aclosing(self._coding_events()) as stream:
                    async for event in stream:
                        yield event
            elif office_failure:
                self._last_request = True
                yield ev.TextDelta(text=office_failure)
            elif self._direct_reply:
                self._last_request = True
                if self._cancel_requested:
                    raise RunCancelled('Capability request cancelled')
                if self._access_notice:
                    sid = 'permission_' + uuid.uuid4().hex
                    label = '检查工具权限' if self._lang == 'zh-CN' else 'Check tool access'
                    yield ev.StepStart(step_id=sid, tool='tool_access', label=label)
                    yield ev.StepEnd(step_id=sid, status='completed', summary=self._direct_reply,
                                     output=self._access_notice)
                yield ev.TextDelta(text=self._direct_reply)
            elif (not self._team and not self._steering and not self._attachments and not self._sources
                  and isinstance(self._tools.get('host_video_series'), ClientTool)
                  and (navigation := series_session.intent(question))):
                self._last_request = True
                async with aclosing(self._navigate_series(navigation, question)) as stream:
                    async for event in stream:
                        yield event
            elif (not self._team and not self._steering and not self._attachments and not self._sources
                  and isinstance(self._tools.get('host_video_series'), ClientTool)
                  and (media_request := media_agent.parse(question)) and media_request.kind == 'video'
                  and not isinstance(search, VideoSearch) and (media_request.action == 'list' or self._native_player())):
                self._last_request = True
                async with aclosing(self._media_series(media_request, media_request.title)) as stream:
                    async for event in stream:
                        yield event
            elif self._direct_app and not self._steering and self._app_guard and not self._sources:
                self._last_request = True
                async with aclosing(self._direct_step(self._launch_tool, {'name': self._direct_app})) as stream:
                    async for event in stream:
                        yield event
                        if isinstance(event, ev.StepEnd):
                            yield ev.TextDelta(text=event.summary)
            elif (not self._team and not self._steering and not self._attachments and not self._sources
                  and (account := official_account(question))
                  and (isinstance(search, OfficialSearch) or 'host_video_latest' in self._tools
                       or 'host_browser_open' in self._tools or 'host_video_play' in self._tools)):
                self._last_request = True
                async with aclosing(self._official_upload(account, question)) as stream:
                    async for event in stream:
                        yield event
            elif ('mcp_browser' in self._tools and not self._team and not self._sources
                  and not self._steering and not self._attachments and browser_goal(question)):
                self._last_request = True
                async with aclosing(self._direct_step(self._tools['mcp_browser'], {})) as stream:
                    async for event in stream:
                        yield event
                        if isinstance(event, ev.StepEnd):
                            yield ev.TextDelta(text=event.summary)
            elif auto_host and host.auto_language not in host.languages:
                self._last_request = True
                yield ev.TextDelta(text=text(self._lang, 'code.undetected', languages=host.auto_language))
            elif (len(self._tools) == 1 and 'close_app' in self._tools and not self._team
                  and (name := close_request(question))):
                self._last_request = True
                async with aclosing(self._direct_step(self._tools['close_app'], {'name': name})) as stream:
                    async for event in stream:
                        yield event
                        if isinstance(event, ev.StepEnd):
                            yield ev.TextDelta(text=event.summary)
            elif (not self._team and not self._steering and not self._attachments and not self._sources
                  and not isinstance(search, VideoSearch) and (goal := browser_goal(question))
                  and self._host_can_handle(goal)):
                self._last_request = True
                async with aclosing(self._host_browser(goal)) as stream:
                    async for event in stream:
                        yield event
            elif (isinstance(self._tools.get('host_browser_open'), ClientTool) and not self._team
                  and not self._steering and (url := direct_navigation(question))):
                self._last_request = True
                async with aclosing(self._direct_step(self._tools['host_browser_open'], {'url': url})) as stream:
                    async for event in stream:
                        yield event
                        if isinstance(event, ev.StepEnd):
                            yield ev.TextDelta(text=event.summary)
            elif (not self._team and not self._steering and not self._attachments and not self._sources
                  and not isinstance(search, VideoSearch) and isinstance(self._tools.get('host_video_search'), ClientTool)
                  and self._native_player() and wants_navigation(question)
                  and (topic := video_query(question)) and '最新' not in topic):
                self._last_request = True
                async with aclosing(self._host_named_video(topic)) as stream:
                    async for event in stream:
                        yield event
            elif isinstance(search, VideoSearch) and wants_navigation(question) and not self._team:
                self._last_request = True
                async with aclosing(self._open_video(search)) as stream:
                    async for event in stream:
                        yield event
            else:
                draft, receipt = [], None
                # On a write turn the host is authoritative. A model may ask
                # for a lookup first or even announce success without writing.
                writes = {name for name, tool in self._tools.items()
                          if isinstance(tool, ClientTool) and tool.final_receipt}
                write_steps = set()
                async with self._agent().run_stream_events(
                    self._user_prompt(),
                    message_history=self._history or None,
                    model_settings={'dashscope_enable_thinking': self._thinking},
                    usage_limits=UsageLimits(request_limit=self._limits.max_steps),
                ) as run:
                    self._run = run
                    if self._cancel_requested:
                        run.cancel()
                    async for event in run:
                        for out in self._translate(event):
                            if writes:
                                if isinstance(out, ev.TextDelta):
                                    continue
                                if isinstance(out, ev.StepStart) and out.tool in writes:
                                    write_steps.add(out.step_id)
                                if isinstance(out, ev.StepEnd) and out.step_id in write_steps:
                                    receipt = out
                            if auto_host and isinstance(out, ev.TextDelta):
                                draft.append(out.text)
                                continue
                            if auto_host and isinstance(out, ev.StepEnd):
                                receipt = out
                                draft.clear()
                            yield out
                        if self._stop is not None:
                            raise self._stop
                        if receipt and (writes or receipt.status in ('completed', 'declined')):
                            self._last_request = True
                            break
                if writes and not self._cancel_requested:
                    if receipt:
                        yield ev.TextDelta(text=receipt.summary)
                    else:
                        if 'host_app_actions_invoke' in writes:
                            yield ev.TextDelta(text='未收到文档批注回执，操作尚未确认。' if self._lang == 'zh-CN'
                                               else 'The document comment operation was not confirmed.')
                        else:
                            yield ev.TextDelta(text='未收到应用的设置更改回执，无法确认已更改。'
                                           if self._lang == 'zh-CN' else 'No setting change was confirmed by the app.')
                if auto_host and not self._cancel_requested:
                    self._run = None
                    if receipt is None and self._usage.requests < self._limits.max_steps:
                        async with aclosing(self._review_draft(host, ''.join(draft))) as stream:
                            async for out in stream:
                                if isinstance(out, ev.StepEnd):
                                    receipt = out
                                yield out
                    if not self._cancel_requested:
                        yield ev.TextDelta(text=code_receipt(self._lang, host.auto_language, receipt))
            if self._coverage_notice and not self._cancel_requested:
                yield ev.TextDelta(text='\n\n' + self._coverage_notice)
        except Exception as exc:  # Every failure ends the turn with an `error` event.
            status, error = self._classify(exc)
        finally:
            self._finished = True
            if self._setup is not None:
                self._setup.expired = True
            self._tool_state.pop(TEAM_SCOPE, None)
            self._tool_state.pop(TEAM_BATCH, None)
            self._tool_state.pop(TEAM_READS, None)
            self._inventory.clear()
            self._run = None
            for pending in self._approvals.values():
                pending.future.cancel()
            await close_sessions(self._tool_state)
        for out in self._close_open_steps():
            yield out
        if error is not None:
            yield error
        if self.team_work:
            if status == 'completed' and self.team_work.outcome:
                status = {'declined': 'cancelled', 'failed': 'failed', 'completed': 'completed'}.get(self.team_work.outcome, 'incomplete')
            await self.team_work.remember(status)
            for event in self.team_work.report(status):
                yield event
        yield self._usage_event()
        yield ev.MessageEnd(message_id=self.message_id, status=status)

    async def _route_tools(self, router: Router) -> AsyncIterator[ev._Event]:
        """Run a cancellable local selection before constructing the Pydantic AI agent."""
        self._check_budget()
        sid = 'route_' + uuid.uuid4().hex
        self._steps[sid] = _Step('route_tools', None, {})
        yield ev.StepStart(step_id=sid, tool='route_tools', label=text(self._lang, 'routing.label'))
        if self._cancel_requested:
            raise RunCancelled('Selection cancelled')
        self._run = asyncio.create_task(router.classify())
        try:
            result = await self._run
        except asyncio.CancelledError:
            if not self._cancel_requested:
                raise
            raise RunCancelled('Selection cancelled') from None
        finally:
            self._run = None
        self._usage.add(RequestUsage(input_tokens=result.prompt_tokens, output_tokens=result.completion_tokens), self._price)
        self._limits = replace(self._limits, max_steps=self._limits.max_steps - 1)
        if self._cancel_requested:
            raise RunCancelled('Selection cancelled')
        if not router.current():
            raise TurnStopped('tool_failed', text(self._lang, 'routing.changed'))
        if self._steering:
            # The new message wasn't seen by the classifier. Preserve the unextended original scope.
            result = replace(result, mode='unsure', tools=router.tools, skills=router.selection)
        elif result.needs or any(isinstance(t, MCPTool) for t in result.tools):
            if router.refresh and router.refresh() != router.recommendations:
                raise TurnStopped('tool_failed', text(self._lang, 'routing.changed'))
            if result.needs:
                self._direct_reply = advice(result.needs, self._lang)
        from .media_proposals import Proposal
        proposals = [tool for tool in self._tools.values() if isinstance(tool,Proposal)]
        self._tools = {tool.name: tool for tool in [*result.tools,*proposals]}
        self._skills = result.skills
        self._instructions = (self._instructions or '') + '\n' + text(self._lang, 'routing.note')
        if any(isinstance(t, MCPTool) for t in result.tools):
            self._tool_state['mcp.auto_guard'] = router.current
        summary = text(self._lang, 'routing.' + result.mode, count=len(result.tools),
                       names=', '.join(t.title(self._lang) for t in result.tools))
        self._steps.pop(sid)
        output = {'mode': result.mode, 'tools': list(self._tools), 'skills': self._skills.public()}
        if result.ranking != 'none':
            output['ranking'] = result.ranking
        setup = None
        if result.mode == 'needs_tool':
            output['requirements'] = list(result.needs)
            if router.setup:
                setup = router.setup(router, result)
                if setup:
                    self._setup = setup
                    self._setting_up = True
                    output['setup'] = setup.key
        yield ev.StepEnd(step_id=sid, status='completed', summary=summary, output=output)
        if setup is None:
            return
        # A folder, browser or desktop operation has not run yet. Keep this same turn and request ID.
        try:
            stages = (('activate',) if getattr(setup, 'activate_only', False) else
                      ('install', 'activate') if setup.activation else ('install',))
            for stage in stages:
                if self._cancel_requested:
                    raise RunCancelled('Setup cancelled')
                async with aclosing(self._direct_step(setup.spec(stage), {})) as stream:
                    async for event in stream:
                        yield event
                if not isinstance(event, ev.StepEnd) or self._cancel_requested:
                    raise RunCancelled('Setup cancelled')
                if event.status != 'completed':
                    self._direct_reply = event.summary
                    return
            if not setup.valid() or not setup.tools:
                self._direct_reply = text(self._lang, 'setup.changed')
                return
            self._check_budget()
            self._tools = {tool.name: tool for tool in setup.tools}
            self._tool_state['mcp.auto_guard'] = setup.valid
            self._skills = router.selection.library.select(self._prompt, setup.tools, self._lang,
                                                           router.selection.disabled)
            self._history = []
            self._instructions += '\n' + text(self._lang, 'setup.continue')
            self._direct_reply = ''
        finally:
            self._setting_up = False

    async def _project_access(self):
        journey = self.coding
        if journey.project:
            from .coding import access_tool
            async with aclosing(self._direct_step(access_tool(journey.request), {})) as stream:
                async for event in stream:
                    yield event
            if self._cancel_requested or not isinstance(event, ev.StepEnd) or event.status != 'completed':
                raise RunCancelled('Project access was not granted')

    async def _coding_events(self, access_checked=False):
        """Use the normal guard, tool, approval and cost paths. Only actual receipts mark success."""
        journey = self.coding
        if journey.project and not access_checked:
            async with aclosing(self._project_access()) as stream:
                async for event in stream:
                    yield event
        names, draft, last = {}, [], None
        async with self._agent().run_stream_events(
            self._user_prompt(), model_settings={'dashscope_enable_thinking': self._thinking},
            usage_limits=UsageLimits(request_limit=self._limits.max_steps),
        ) as run:
            self._run = run
            if self._cancel_requested:
                run.cancel()
            async for item in run:
                if (self.team_work and isinstance(item, FunctionToolCallEvent) and item.part.tool_name == 'run_python'):
                    await self.team_work.collect_design()
                for event in self._translate(item):
                    if isinstance(event, ev.TextDelta):
                        draft.append(event.text)
                        continue
                    if isinstance(event, ev.StepStart):
                        draft.clear()
                        names[event.step_id] = event.tool
                    if isinstance(event, ev.StepEnd):
                        last = event
                        journey.observe(names.pop(event.step_id, ''), event, self._tool_state.get('cloud.withheld', False))
                    yield event
                if self._stop is not None:
                    raise self._stop
                if journey.stopped:
                    break
        self._last_request = True
        if self._cancel_requested:
            return
        if last and last.status in ('cancelled', 'declined'):
            yield ev.TextDelta(text=last.summary)
        elif self._tool_state.get('cloud.withheld'):
            yield ev.TextDelta(text=text(self._lang, 'cloud.withheld'))
        elif journey.project and last and not journey.stopped:
            # Allow explanations of inspected files while keeping the most recent verification visible.
            summary = ''.join(draft).strip() if last.status == 'completed' else ''
            if journey.patched:
                label = '本次文件变更尚未运行验证。' if self._lang == 'zh-CN' else 'These changes have not been tested.'
            else:
                label = (journey.last_run or last).summary
            yield ev.TextDelta(text=(summary + '\n\n' + label).strip() if summary != label else label)
        else:
            yield ev.TextDelta(text=journey.receipt(self._lang))

    async def _review_draft(self, host: HostTool, draft: str) -> AsyncIterator[ev._Event]:
        """Recover an omitted tool call without replaying an attempt, refusal or prior message."""
        language = host.auto_language
        source = proposed_code(draft, language)
        if source is None and standalone_program(self._prompt):
            self._check_budget()
            self._run = asyncio.create_task(self._private_answer(
                self._model, self._prompt, 'code.generate', self._price))
            try:
                source = proposed_code(await self._run, language)
            except asyncio.CancelledError:
                if not self._cancel_requested:
                    raise
                raise RunCancelled('Program generation cancelled') from None
            finally:
                self._run = None
        if source and not self._cancel_requested:
            async with aclosing(self._direct_step(host, {'language': language, 'code': source})) as stream:
                async for event in stream:
                    yield event

    async def _direct_step(self, spec: ToolSpec, arguments: dict) -> AsyncIterator[ev._Event]:
        """Use the same budget, one-time approval, timeout and cancellation as a model tool call."""
        self._check_budget()
        if isinstance(spec, ClientTool) and spec.capability.startswith('video.'):
            self._tool_state['video.command'] = (spec.capability, arguments)
        sid = 'direct_' + uuid.uuid4().hex
        for event in self._open_step(sid, spec, spec.name, arguments):
            yield event
        if self._cancel_requested:
            raise RunCancelled('Action cancelled')
        ctx = _DirectCall(sid)
        task = self._run = asyncio.create_task(self._call(spec, ctx, arguments))
        task.add_done_callback(ctx.queue.put_nowait)
        try:
            while (item := await ctx.queue.get()) is not task:
                for event in self._translate(item):
                    yield event
            task.result()
        except asyncio.CancelledError:
            if not self._cancel_requested:
                raise
            raise RunCancelled('Action cancelled') from None
        except ToolFailed as exc:
            declined = sid in self._declined
            key = {'host_browser_open': 'step.declined', 'mcp_install': 'setup.install_declined', 'mcp_activate': 'setup.activate_declined',
                   'close_app': 'close.declined', 'launch_app': 'step.declined', 'run_host_code': 'step.declined',
                   'mcp_office': 'step.declined'}.get(spec.name, 'step.declined' if spec.name.startswith(
                        ('mcp_', 'host_')) else 'bili.declined')
            reason = text(self._lang, key) if declined else exc.message
            self._steps.pop(sid)
            yield ev.StepEnd(step_id=sid, status='declined' if declined else 'failed',
                             summary=reason, input=arguments)
            return
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            self._run = None
        rendered = self._rendered.pop(sid)
        for event in self._finish(sid, self._steps.pop(sid), rendered):
            yield event

    def _native_player(self, url=''):
        player = self._tools.get('host_video_play')
        if isinstance(player, ClientTool) and (not url or video.handles(player.player, url)):
            return player
        return None

    async def _video_destination(self, url, *, playable=True, allow_mcp=True, prefix=""):
        """Choose one destination before emitting an action. Never retry an uncertain delivery."""
        player = self._native_player(url) if playable else None
        browser = self._tools.get('host_browser_open')
        mcp = self._tools.get('mcp_browser') if allow_mcp else None
        spec = player or browser or mcp or self._tools.get('open_url') or self._tools.get('open_in_app_browser')
        if not spec:
            yield ev.TextDelta(text=prefix + text(self._lang, 'bili.no_browser'))
            return
        args = {'url':url}
        if player:
            args['player_id'] = player.player.id
        elif spec is mcp:
            self._tool_state['browser.verified_url'] = url
            args = {}
        async with aclosing(self._direct_step(spec, args)) as stream:
            async for event in stream:
                yield event
        if self._cancel_requested:
            raise RunCancelled('Video request cancelled')
        if event.status != 'completed' or player or spec is mcp:
            yield ev.TextDelta(text=prefix + event.summary)
            return
        output = event.output or {}
        if not playable:
            yield ev.TextDelta(text=prefix + event.summary + '\n' + text(self._lang, 'bili.search_only'))
        elif output.get('playback') == 'playing':
            yield ev.TextDelta(text=prefix + event.summary)
        elif output.get('playback') == 'paused':
            yield ev.TextDelta(text=prefix + event.summary + (' 视频处于暂停状态。' if self._lang == 'zh-CN' else ' Video is paused.'))
        else:
            yield ev.TextDelta(text=prefix + event.summary + '\n' + text(self._lang, 'bili.playback'))

    async def _official_upload(self, account, question):
        search = self._tools.get('host_video_latest') or self._tools.get('web_search')
        if not isinstance(search, OfficialSearch) and not (
                isinstance(search, ClientTool) and search.capability == 'video.latest'):
            yield ev.TextDelta(text=('请授权中枢的网页搜索或宿主的官方投稿查询。本轮没有打开视频。'
                                     if self._lang == 'zh-CN' else 'Grant web_search or video.latest to verify the publisher.'))
            return
        args = {'query':account} if isinstance(search, OfficialSearch) else {'name':account}
        async with aclosing(self._direct_step(search, args)) as stream:
            async for event in stream:
                yield event
        if event.status != 'completed':
            yield ev.TextDelta(text=event.summary)
            return
        upload = self._tool_state.get('bili.verified')
        if not upload:
            yield ev.TextDelta(text=text(self._lang, 'bili.required'))
            return
        label = upload.summary(self._lang)
        self._tool_state['host.title'] = label
        label = re.sub(r'([\\\[\]<>*_\x60])', r'\\\1', label)
        report = label + '\n\n' + upload.url
        if wants_navigation(question):
            async with aclosing(self._video_destination(upload.url, prefix=report + '\n\n')) as stream:
                async for event in stream:
                    yield event
        else:
            yield ev.TextDelta(text=report)

    def _host_can_handle(self, goal):
        if video.search_only(goal):
            return ('host_video_search' in self._tools or
                    video.is_series(goal.query) and 'host_video_series' in self._tools)
        if goal.action in ('click', 'type', 'key'):
            name = 'host_browser_interact'
        elif goal.action == 'watch' or goal.action in ('play','open') and goal.url:
            if self._native_player(goal.url) and (goal.action != 'open' or video.provider(goal.url) != 'web'):
                return True
            name = 'host_browser_open'
        elif goal.action in video.CONTROL:
            return ('host_' + video.CONTROL[goal.action].replace('.', '_') in self._tools
                    or 'host_browser_media' in self._tools)
        else:
            return False
        return isinstance(self._tools.get(name), ClientTool)

    async def _host_browser(self, goal):
        from .browser_control import summary
        zh = self._lang == 'zh-CN'
        url = goal.url
        if not url and goal.action in video.CONTROL:
            capability = video.CONTROL[goal.action]
            spec = self._tools.get('host_' + capability.replace('.', '_'))
            if isinstance(spec, ClientTool):
                args = {'player_id':spec.player.id}
                if capability == 'video.control':
                    args['action'] = goal.action
                elif capability == 'video.fullscreen':
                    args['enabled'] = goal.action == 'fullscreen'
                async with aclosing(self._direct_step(spec, args)) as stream:
                    async for event in stream:
                        yield event
                yield ev.TextDelta(text=event.summary)
                return
        if goal.action == 'watch' or video.search_only(goal):
            series = self._tools.get('host_video_series') if video.is_series(goal.query) else None
            search = (series or self._tools.get('host_video_search') or
                      self._tools.get('host_browser_search') or self._tools.get('web_search'))
            if not search or search.native:
                yield ev.TextDelta(text='请授权网页搜索或提供视频链接。' if zh else 'Grant web search or supply a video link.')
                return
            query = goal.query if search.name.startswith('host_video_') else search_phrase(goal)
            async with aclosing(self._direct_step(search, {'query':query})) as stream:
                async for event in stream:
                    yield event
            if event.status != 'completed':
                yield ev.TextDelta(text=event.summary)
                return
            rows = self._tool_state.get('host.search') or (event.output or {}).get('sources', [])
            if goal.action == 'search' and not video.is_series(goal.query):
                hits = rows[:6]
            else:
                hits = candidates(goal.query, rows)
            if not hits:
                yield ev.TextDelta(text='没有找到标题和编号都匹配的正片，未打开网页。' if zh else 'No matching title and episode. No navigation.')
                return
            if goal.action == 'search':
                lines = []
                for item in hits:
                    label = re.sub(r'([\\\[\]<>*_\x60])', r'\\\1', item['title'])
                    lines.append(label + '\n' + item['url'])
                yield ev.TextDelta(text='\n\n'.join(lines))
                return
            url = hits[0]['url']
            self._tool_state['host.title'] = hits[0]['title']
        if goal.action in ('click', 'type', 'key'):
            spec = self._tools['host_browser_interact']
            async with aclosing(self._direct_step(spec, dict(url=url, action=goal.action, text=goal.query))) as stream:
                async for event in stream:
                    yield event
            yield ev.TextDelta(text=event.summary)
            return
        if url and (self._native_player(url) or 'host_browser_open' not in self._tools):
            async with aclosing(self._video_destination(url, allow_mcp=False)) as stream:
                async for event in stream:
                    yield event
            return
        if url:
            async with aclosing(self._direct_step(self._tools['host_browser_open'], {'url':url})) as stream:
                async for event in stream:
                    yield event
            if event.status != 'completed':
                yield ev.TextDelta(text=event.summary)
                return
            if (event.output or {}).get('playback') == 'playing':
                yield ev.TextDelta(text=event.summary)
                return
        media = self._tools.get('host_browser_media')
        if not media:
            yield ev.TextDelta(text=summary({'state':'opened'}, self._lang))
            return
        action = 'play' if goal.action == 'watch' else goal.action
        async with aclosing(self._direct_step(media, {'action':action, 'url':url or None})) as stream:
            async for event in stream:
                yield event
        if event.status != 'completed':
            yield ev.TextDelta(text=event.summary)
            return
        output = event.output or {}
        state = output.get('playback', 'unknown')
        yield ev.TextDelta(text=summary(dict(state='opened' if state=='unknown' else state, action=action,
                                             fullscreen=output.get('fullscreen')), self._lang))

    async def _host_named_video(self, topic):
        async with aclosing(self._direct_step(self._tools['host_video_search'], {'query':topic})) as stream:
            async for event in stream:
                yield event
        if event.status != 'completed':
            yield ev.TextDelta(text=event.summary)
            return
        rows = [r for r in self._tool_state.get('host.search', [])
                if video.provider(r['url']) == 'bilibili' and self._native_player(r['url'])]
        if len(rows) != 1:
            listing = '\n'.join(f"{i}. {r['title']}" for i, r in enumerate(rows[:5], 1))
            yield ev.TextDelta(text=listing or ('未核实匹配的视频。' if self._lang == 'zh-CN' else 'No verified video.'))
            return
        self._tool_state['host.title'] = rows[0]['title']
        async with aclosing(self._video_destination(rows[0]['url'], allow_mcp=False, prefix=rows[0]['title'] + '\n')) as stream:
            async for event in stream:
                yield event

    async def _navigate_series(self, op, question):
        spec = self._tools['host_video_series']
        async with aclosing(self._direct_step(spec, {'query':question})) as stream:
            async for event in stream:
                yield event
        if event.status != 'completed':
            yield ev.TextDelta(text=event.summary)
            return
        session = self._tool_state.pop('host.series', None)
        rows = self._tool_state.get('host.search', [])
        if not session:
            yield ev.TextDelta(text='没有可用的播放会话，请提供片名。')
            return
        if op in series_session.READ:
            yield ev.TextDelta(text=series_session.describe(op, session))
            return
        if (len(rows) != 1 or not series_session.verify(question, session)
                or video.provider(rows[0]['url']) != session.provider
                or not self._native_player(rows[0]['url'])):
            yield ev.TextDelta(text='未核实目标剧集，保留当前播放。')
            return
        item = rows[0]
        self._tool_state['host.title'] = item['title']
        async with aclosing(self._video_destination(item['url'], allow_mcp=False, prefix=item['title'] + '\n')) as stream:
            async for event in stream:
                yield event

    async def _media_series(self, request, question):
        # The approved catalogue and the player are separate host capabilities.
        spec = self._tools['host_video_series']
        async with aclosing(self._direct_step(spec, {'query': question.strip()})) as stream:
            async for event in stream:
                yield event
        if event.status != 'completed':
            yield ev.TextDelta(text=event.summary)
            return
        hits = media_agent.select_video(request, self._tool_state.get('host.search', []))
        if not hits:
            yield ev.TextDelta(text='未核实对应正片，请补充平台或集数。' if self._lang == 'zh-CN' else 'No verified match.')
            return
        if request.action == 'list' or len(hits) > 1:
            yield ev.TextDelta(text='\n'.join(f"{i}. {r['title']}" for i, r in enumerate(hits[:5], 1)))
            return
        item = hits[0]
        if not self._native_player(item['url']):
            yield ev.TextDelta(text='当前播放器不支持此来源。' if self._lang == 'zh-CN' else 'Unsupported player source.')
            return
        self._tool_state['host.title'] = item['title']
        async with aclosing(self._video_destination(item['url'], allow_mcp=False, prefix=item['title'] + '\n')) as stream:
            async for event in stream:
                yield event

    async def _open_video(self, search: VideoSearch) -> AsyncIterator[ev._Event]:
        """Pass an exact search result to the approved browser. Report only its receipt."""
        async with aclosing(self._direct_step(search, {'query':search.query})) as stream:
            async for event in stream:
                yield event
        if event.status != 'completed':
            yield ev.TextDelta(text=event.summary)
            return
        item = next(iter(event.output['videos']), None)
        if not item and self._native_player():
            yield ev.TextDelta(text=event.summary)
            return
        url = item['url'] if item else event.output['search_page']
        label = self._tool_state['bili.destinations'][url]
        self._tool_state['host.title'] = label
        label = re.sub(r'([\\\[\]<>*_\x60])', r'\\\1', label)
        label += f" [{item['cite']}]" if item else ''
        report = f'{event.summary}\n\n{label}\n\n{url}\n\n'
        if item and url.startswith('https://www.bilibili.com/zh-Hans/video/'):
            canonical = url.replace('/zh-Hans/video/', '/video/', 1)
            if self._native_player(canonical):
                url = canonical
                self._tool_state['bili.destinations'][url] = label
                report = label + '\n'
        async with aclosing(self._video_destination(url, playable=bool(item), prefix=report)) as stream:
            async for event in stream:
                yield event

    async def _private_answer(self, model: Model, prompt: str, instruction: str, price: ModelPrice | None) -> str:
        """A single tool-free model pass. Never stream private planning or cloud reasoning to clients."""
        if instruction == 'auto.planner':
            context = {'goal': prompt}
            if self._inventory:
                context['file_counts'] = [len(g['paths']) for g in self._inventory]
            prompt = json.dumps(context, ensure_ascii=False) + '\n' + text(self._lang, 'auto.format')
        note = text(self._lang, instruction)
        if instruction == 'auto.planner' and self._inventory:
            note += '\n' + text(self._lang, 'files.plan')
        turn = Turn(model, prompt, instructions=note, thinking=False, lang=self._lang,
                    price=price, limits=replace(self._limits, max_steps=1))
        turn._private_pass = True
        turn._usage = self._usage
        parts = []
        async with aclosing(turn.events()) as stream:
            async for event in stream:
                if isinstance(event, ev.TextDelta):
                    parts.append(event.text)
                if isinstance(event, ev.MessageEnd) and event.status == 'completed':
                    return ''.join(parts).strip()
        return ''

    async def _prepare_files(self, question: str) -> AsyncIterator[ev._Event]:
        """Resolve only explicit locations in the parent request, before any model sees them."""
        specs = {k: t for k, t in self._tools.items() if isinstance(t, FileTool)}
        if not specs:
            return
        self._check_budget()
        try:
            targets = await asyncio.to_thread(next(iter(specs.values())).targets, question,
                                              self._session_state, self._lang)
        except ToolError as exc:
            raise TurnStopped('tool_failed', str(exc)) from exc
        if not targets:
            return
        if len(targets) > 6 or any(('list_folder' if t.folder else 'read_file') not in specs for t in targets):
            raise TurnStopped('tool_failed', text(self._lang, 'files.scope'))
        for target in targets:
            if self._cancel_requested:
                raise RunCancelled('File access cancelled')
            spec = specs['list_folder' if target.folder else 'read_file']
            sid = 'scope_' + uuid.uuid4().hex
            args = {'path': str(target.real)}
            if target.folder:
                args.update(recursive=True, limit=60)
            for event in self._open_step(sid, spec, spec.name, args):
                yield event
            if not target.allowed:
                aid = 'apr_' + uuid.uuid4().hex[:16]
                choices = ('always', 'once') if target.save else ('once',)
                pending = _Approval(asyncio.get_running_loop().create_future(), choices, target.save)
                self._approvals[aid] = pending
                decision = None
                try:
                    yield ev.ApprovalRequired(approval_id=aid, step_id=sid, tool=spec.name,
                                              arguments_summary=text(self._lang, 'files.team_ask', path=target.real),
                                              choices=list(choices))
                    if not self._cancel_requested:
                        self._run = pending.future
                        decision = await asyncio.wait_for(pending.future, self._limits.approval_timeout)
                except asyncio.CancelledError:
                    if not self._cancel_requested:
                        raise
                except TimeoutError:
                    pass
                finally:
                    self._approvals.pop(aid, None)
                    self._run = None
                if not decision or self._cancel_requested:
                    self._steps.pop(sid, None)
                    yield ev.StepEnd(step_id=sid, status='declined', summary=text(self._lang, 'tool.declined'))
                    raise RunCancelled('File access declined')
            if self._cancel_requested:
                raise RunCancelled('File access cancelled')
            if target.folder:
                context = _ToolContext(sid, self._lang, self.message_id, (), None,
                                       turn_state={TEAM_SCOPE: (target,)})
                try:
                    self._run = asyncio.create_task(spec.handler(context, ListFolder(**args)))
                    listing = await asyncio.wait_for(self._run, spec.timeout)
                except asyncio.CancelledError:
                    if not self._cancel_requested:
                        raise
                    raise RunCancelled('File access cancelled') from None
                except ToolError as exc:
                    raise TurnStopped('tool_failed', str(exc)) from exc
                finally:
                    self._run = None
                self._inventory.append({'folder': listing['folder'], 'truncated': listing['truncated'],
                                        'paths': [e['path'] for e in listing['entries'] if e['type'] == 'file']})
                rendered = spec.render(listing, args, self._lang)
            else:
                self._inventory.append({'paths': [str(target.real)]})
                rendered = Rendered(text(self._lang, 'auto.approved'))
            for event in self._finish(sid, self._steps.pop(sid), rendered):
                yield event
        # Do not hand permanent-grant callbacks, conversation permissions or other roots to workers.
        self._tool_state[TEAM_SCOPE] = tuple(replace(t, path=t.real, save=None) for t in targets)
        self._tool_state[TEAM_READS] = {}
        for name, spec in specs.items():
            self._tools[name] = replace(spec, instructions=lambda lang: text(lang, 'files.team_note'),
                                        description=('List an approved directory.' if name == 'list_folder'
                                                     else 'Read text or OCR from an approved file. Continue at next_start.'))

    def _share_files(self, child: 'Turn') -> None:
        if self._inventory:
            for key in (TEAM_SCOPE, TEAM_READS):
                child._tool_state[key] = self._tool_state[key]
            child._citations, child._citation_sources = self._citations, self._citation_sources
            child._sent_citations = self._sent_citations

    def _summarize(self, reports: list[dict]) -> None:
        if not self._inventory:
            self._instructions = (self._instructions or '') + '\n' + text(self._lang, 'team.leader')
            self._prompt += '\n\n' + json.dumps({'reports': reports}, ensure_ascii=False)
            return
        reads = self._tool_state[TEAM_READS]
        paths = {p for group in self._inventory for p in group['paths']}
        complete = set()
        for path, spans in reads.items():
            cursor = 0
            for start, end, total, cut in sorted(spans):
                if start > cursor or cut:
                    break
                cursor = max(cursor, end)
            else:
                if cursor == total and all(span[2] == total for span in spans):
                    complete.add(path)
        coverage = {'read': sorted(complete),
                    'partial': sorted(set(reads).difference(complete)),
                    'unread': sorted(paths.difference(reads)),
                    'truncated': any(g.get('truncated') for g in self._inventory)}
        if coverage['partial'] or coverage['unread'] or coverage['truncated']:
            self._coverage_notice = text(self._lang, 'files.counts', count=len(complete),
                                         partial=len(coverage['partial']), unread=len(coverage['unread']))
            if coverage['truncated']:
                self._coverage_notice += text(self._lang, 'files.incomplete')
        # Keep execution metadata out of the user's question. Only tool reads contribute
        # to the evidence index, never names or claims generated by a worker.
        lang = self._lang
        self._instructions = (self._instructions or '') + '\n' + text(lang, 'files.coverage')
        ledger = text(lang, 'files.counts', count=len(complete), partial=len(coverage['partial']),
                      unread=len(coverage['unread']))
        if coverage['truncated']:
            ledger += text(lang, 'files.incomplete')
        self._instructions += '\n' + text(lang, 'files.ledger', ledger=ledger)
        index = {f'[{k}]': source.title for k, source in self._citation_sources.items() if source.quote in reads}
        parts = [text(lang, 'files.sources'), json.dumps(index, ensure_ascii=False)]
        for key in ('partial', 'unread'):
            if coverage[key]:
                parts.append(text(lang, 'files.' + key) + json.dumps(coverage[key], ensure_ascii=False))
        for i, report in enumerate(reports, 1):
            title = text(lang, 'files.finding', index=i)
            if report.get('status') != 'completed':
                title += ' ' + text(lang, 'team.failed')
            if report.get('truncated'):
                title += ' ' + text(lang, 'files.clipped')
            parts.extend((title, str(report.get('result') or report.get('review') or '')))
        self._prompt = '\n\n'.join([*parts, text(lang, 'files.goal'), self._prompt])

    async def _coordinate(self, policy: planning.Coordination, question: str,
                          excerpts: list[dict]) -> AsyncIterator[ev._Event]:
        lang = self._lang
        sid = 'plan_' + uuid.uuid4().hex
        yield ev.StepStart(step_id=sid, tool='plan', label=text(lang, 'auto.plan'))
        jobs = []
        if 'read_file' in self._tools and not excerpts and not self._attachments:
            jobs = planning.file_plan(question, self._inventory, lang)
        partitioned = bool(jobs)
        if not jobs:
            raw = await self._private_answer(self._model, question[:8000], 'auto.planner', self._price)
            jobs = planning.parse_plan(raw)
        # Small local audits are often over-split into a new pass per column.
        # Keep the entire goal available to both the extractor and the verifier.
        small_audit = (len(jobs) > 3 and not excerpts and not self._attachments
                       and not planning.wants_web(question) and all(j.kind != 'research' for j in jobs)
                       and not any(g.get('truncated') for g in self._inventory)
                       and 0 < sum(len(g['paths']) for g in self._inventory) <= 3)
        if (not jobs or small_audit) and self._inventory and 'read_file' in self._tools:
            jobs = [planning.Job(1, text(lang, 'files.gather')),
                    planning.Job(2, text(lang, 'files.verify'), (1,), 'verify')]
        yield ev.StepEnd(step_id=sid, status='completed',
                         input={'count': len(jobs)},
                         summary=text(lang, 'auto.split', count=len(jobs)) if jobs else text(lang, 'auto.direct'))
        self._check_budget()
        if not jobs:
            if self._inventory:
                self._prompt += '\n' + json.dumps({'files': self._inventory}, ensure_ascii=False)
            return
        reports: dict[int, dict] = {}
        attempts = {job.index: 0 for job in jobs}
        pending = {job.index: job for job in jobs}
        # A model can describe work. Only the router and explicit user intent grant tools.
        web = planning.wants_web(question)
        safe = {'run_python', 'search_documents', 'ocr_image'}
        if self._inventory:
            safe.update(('list_folder', 'read_file'))
        retry_budget = min(2, planning.MAX_JOBS - len(jobs))
        failures = {}
        while pending:
            self._check_budget()
            ready = [j for j in pending.values() if all(i in reports for i in j.after)]
            if not ready:
                raise TurnStopped('tool_failed', text(lang, 'team.all_failed'))
            batch = {}
            for job in ready:
                if any(reports[i]['status'] != 'completed' for i in job.after):
                    reports[job.index] = {'task': job.task, 'status': 'skipped', 'result': text(lang, 'auto.skip')}
                    del pending[job.index]
                    skip_id = 'skip_' + uuid.uuid4().hex
                    yield ev.StepStart(step_id=skip_id, tool='dependency', label=job.task,
                                       input={'index': job.index, 'task': job.task, 'after': list(job.after)})
                    yield ev.StepEnd(step_id=skip_id, status='cancelled', summary=text(lang, 'auto.skip'))
                    continue
                if job.index in failures:
                    # Replan this one local item only. Its identity and dependency edges stay stable.
                    repair_id = 'repair_' + uuid.uuid4().hex
                    yield ev.StepStart(step_id=repair_id, tool='replan', label=text(lang, 'auto.retry'),
                                       input={'index': job.index})
                    payload = json.dumps({'task': job.task, 'failure': failures[job.index]}, ensure_ascii=False)
                    raw = await self._private_answer(self._model, payload, 'auto.replan', self._price)
                    narrowed = planning.repair(raw, jobs + list(pending.values()))
                    if narrowed:
                        job = pending[job.index] = replace(job, task=narrowed)
                    yield ev.StepEnd(step_id=repair_id, status='completed',
                                     summary=text(lang, 'auto.retry'), output=job.task)
                attempts[job.index] += 1
                batch[job.task] = job
                if len(batch) == planning.LIMIT:
                    break
            if not batch:
                continue

            def factory(name: str, task: str) -> Turn:
                job = batch[task]
                allowed = set(safe)
                if web and job.kind == 'research':
                    allowed.update(('web_search', 'web_extract'))
                tools = [] if policy.cloud_lead else [t for t in self._tools.values() if t.name in allowed and not t.native]
                data = {'task': task, 'goal': question[:3000], 'kind': job.kind,
                        'evidence': planning.relevant(task, excerpts),
                        'previous': [reports[i] for i in job.after]}
                if job.paths:
                    tools = [t for t in tools if t.name == 'read_file']
                    data['files'] = [{'paths': list(job.paths)}]
                elif partitioned and job.kind == 'compute':
                    tools = [t for t in tools if t.name == 'run_python']
                elif partitioned and job.kind == 'verify':
                    tools = [t for t in tools if t.name == 'read_file']
                    citations = {s.quote: key for key, s in self._citation_sources.items() if s.quote}
                    data['files'] = [{'path': p, 'cite': citations.get(p)} for j in jobs for p in j.paths]
                elif self._inventory:
                    data['files'] = self._inventory
                if attempts[job.index] > 1:
                    data['retry'] = {'original': jobs[job.index - 1].task, 'error': failures[job.index]}
                note = text(lang, 'auto.worker', name=name)
                if self._inventory:
                    note += '\n' + text(lang, 'files.focus')
                if job.paths:
                    note += '\n' + text(lang, 'files.extract')
                elif partitioned:
                    note += '\n' + text(lang, 'files.reuse')
                child = Turn(self._model, json.dumps(data, ensure_ascii=False), tools=tools,
                             skills=self._skills.worker(task, tools) if self._skills else None,
                             instructions=note, lang=lang,
                             attachments=self._attachments, thinking=self._thinking, price=self._price,
                             limits=self._limits if self._inventory else replace(self._limits, max_steps=min(3, self._limits.max_steps)))
                child._usage = self._usage
                self._share_files(child)
                if job.paths:
                    child._tool_state[TEAM_BATCH] = frozenset(Path(p) for p in job.paths)
                child._citations, child._citation_sources = self._citations, self._citation_sources
                child._sent_citations = self._sent_citations
                return child

            def metadata(j: planning.Job) -> dict:
                return {'index': j.index, 'after': list(j.after), 'kind': j.kind,
                        'attempt': attempts[j.index], 'location': 'cloud' if policy.cloud_lead else 'local'}

            meta = {j.task: metadata(j) for j in batch.values()}

            def refill() -> str | None:
                # Failed prerequisites and repair calls are handled by the outer loop.
                for item in pending.values():
                    if attempts[item.index] or any(reports.get(i, {}).get('status') != 'completed'
                                                   for i in item.after):
                        continue
                    attempts[item.index] = 1
                    batch[item.task] = item
                    meta[item.task] = metadata(item)
                    return item.task
                return None

            async with aclosing(policy.roster.run(list(batch), factory, lang, local=not policy.cloud_lead,
                                                  lanes=self._schedule['concurrency'] if self._schedule else None,
                                                  metadata=meta, approvals=self._approvals, refill=refill)) as stream:
                async for event in stream:
                    if isinstance(event, ev.StepEnd):
                        job = batch[event.input['task']]
                        if (event.status == 'failed' and attempts[job.index] == 1 and retry_budget
                                and job.kind != 'research'):
                            retry_budget -= 1
                            failures[job.index] = event.summary[:300]
                        else:
                            result = str(event.output or event.summary)
                            limit = max(planning.MAX_REPORT, 24000 // len(jobs)) if partitioned else planning.MAX_REPORT
                            report = {**event.input, 'status': event.status, 'result': result[:limit]}
                            if len(result) > limit:
                                report['truncated'] = True
                            reports[job.index] = report
                            del pending[job.index]
                    yield event
        self._check_budget()
        if not any(r['status'] == 'completed' for r in reports.values()):
            raise TurnStopped('tool_failed', text(lang, 'team.all_failed'))
        ordered = [reports[i] for i in sorted(reports)]
        if policy.review:
            async with aclosing(self._review(policy, ordered)) as stream:
                async for event in stream:
                    if isinstance(event, ev.StepEnd) and event.status == 'completed':
                        ordered.append({'agent': policy.model, 'status': 'completed', 'review': event.output})
                    yield event
        self._check_budget()
        self._tools.clear()
        self._native.clear()
        self._instructions = (self._instructions or '') + '\n' + text(lang, 'auto.evidence')
        self._summarize(ordered)

    async def _review(self, policy: planning.Coordination, reports: list[dict]) -> AsyncIterator[ev._Event]:
        """One optional, previewed cloud request. No raw chat, tools, attachments or hidden context."""
        lang = self._lang
        completed = [r for r in reports if r['status'] == 'completed']
        limit = min(900, 5400 // len(completed))
        payload = json.dumps([{'task': r['task'], 'result': r['result'][:limit]} for r in completed],
                             ensure_ascii=False, indent=2)
        sid = 'review_' + uuid.uuid4().hex
        aid = 'apr_' + uuid.uuid4().hex[:16]
        yield ev.StepStart(step_id=sid, tool='cloud_review', label=text(lang, 'auto.cloud'),
                           input={'model': policy.model, 'host': policy.host})
        pending = _Approval(asyncio.get_running_loop().create_future(), ('once',))
        self._approvals[aid] = pending
        approved = False
        try:
            summary = text(lang, 'auto.preview', host=policy.host, model=policy.model)
            yield ev.ApprovalRequired(approval_id=aid, step_id=sid, tool='cloud_review',
                                     arguments_summary=summary + '\n\n' + payload, choices=['once'])
            async with asyncio.timeout(self._limits.approval_timeout):
                approved = await pending.future == 'once'
        except TimeoutError:
            pass
        finally:
            self._approvals.pop(aid, None)
        if not approved:
            yield ev.StepEnd(step_id=sid, status='declined', summary=text(lang, 'auto.declined'))
            return
        result = ''
        self._check_budget()
        try:
            async with policy.roster.cloud_slot():
                price = price_for(policy.model)
                if price and policy.current() and not self._cancel_requested:
                    result = await self._private_answer(policy.review(), payload, 'auto.review', price)
        except Exception:
            logger.warning('Cloud reviewer unavailable for %s', self.message_id)
        yield ev.StepEnd(step_id=sid, status='completed' if result else 'failed',
                         summary=text(lang, 'auto.done' if result else 'auto.failed'),
                         output=result[:planning.MAX_REPORT])

    async def _dispatch(self, roster: Roster, tasks: list[str], local: bool) -> AsyncIterator[ev._Event]:
        """Run independent contexts, then give Castorice the reports as data for a tool-free summary."""
        tools = [t for t in self._tools.values() if t.name == 'run_python'
                 or (self._inventory and isinstance(t, FileTool))]
        self._tools.clear()
        self._native.clear()

        def make_child(name: str, task: str) -> Turn:
            prompt = json.dumps({'task': task, 'files': self._inventory}, ensure_ascii=False) if self._inventory else task
            child = Turn(self._model, prompt, instructions=text(self._lang, 'team.worker', name=name),
                         skills=self._skills.worker(task, tools) if self._skills else None,
                         tools=tools, lang=self._lang, thinking=self._thinking, price=self._price,
                         limits=self._limits if self._inventory else replace(self._limits, max_steps=min(3, self._limits.max_steps)))
            child._usage = self._usage
            self._share_files(child)
            return child

        reports = {}
        metadata = {task: {'location': 'local' if local else 'cloud'} for task in tasks}
        async with aclosing(roster.run(tasks, make_child, self._lang, local=local, metadata=metadata,
                                      lanes=self._schedule['concurrency'] if self._schedule else None)) as stream:
            while not self._cancel_requested:
                self._run = asyncio.create_task(anext(stream, None))
                try:
                    event = await self._run
                except asyncio.CancelledError:
                    if self._cancel_requested:
                        return
                    raise
                finally:
                    self._run = None
                if event is None:
                    break
                if isinstance(event, ev.StepStart):
                    self._steps[event.step_id] = _Step(event.tool, None, event.input or {})
                    reports[event.step_id] = dict(event.input or {})
                elif isinstance(event, ev.StepEnd):
                    self._steps.pop(event.step_id, None)
                    reports[event.step_id].update(status=event.status, result=str(event.output or event.summary)[:5000])
                yield event
        if self._cancel_requested:
            return
        self._check_budget()
        if not any(report.get('status') == 'completed' for report in reports.values()):
            raise TurnStopped('tool_failed', text(self._lang, 'team.all_failed'))
        self._summarize(list(reports.values()))

    def _agent(self) -> Agent[None, str]:
        tools = [self._function_tool(spec) for spec in self._tools.values()
                 if spec.handler is not None and not (isinstance(spec, ClientTool)
                                                     and spec.capability.startswith('video.'))]
        tools.extend(self._function_tool(spec) for name,spec in self.requestable.items() if name not in self._tools)
        capabilities: list[Any] = [
            NativeTool(DashScopeBuiltinTool(name=spec.native))  # type: ignore[arg-type]
            for spec in self._tools.values() if spec.native
        ]
        capabilities.append(_TurnControls(turn=self))
        # `retries` counts Pydantic AI's own retries (invalid arguments): with the default of two
        # consecutive failures, a second invalid call in a row ends the turn too.
        return Agent(self._model, instructions=self._full_instructions(), tools=tools, capabilities=capabilities,
                     retries=self._limits.max_consecutive_failures - 1, name='castorice')

    def _full_instructions(self) -> str | None:
        notes = [self._instructions] if self._instructions else []
        if self._skills and (guidance := self._skills.instructions(self._tools)):
            notes.append(text(self._lang, 'skills.boundary') + '\n' + guidance)
        for spec in self._tools.values():
            try:
                note = spec.instructions(self._lang) if spec.instructions else None
            except Exception:  # A tool's note is a help, not a reason to fail the turn.
                logger.exception('Instructions of tool %s failed', spec.name)
                continue
            if note and note not in notes:
                notes.append(note)
        if self.coding:
            notes.append(self.coding.guidance())
        if self._sources or any(spec.cites for spec in self._tools.values()):
            notes.append(text(self._lang, 'citations.note'))
        if self._attachments:
            files = '\n'.join(f'- {item.filename} ({text(self._lang, f"kind.{item.kind}")}, file_id: {item.file_id})'
                              for item in self._attachments)
            notes.append(text(self._lang, 'attachments.list', files=files))
        return '\n\n'.join(notes) or None

    def _user_prompt(self) -> str | list[Any]:
        if self.team_work and self.team_work.brief:
            content = json.dumps({'user_task': self._prompt, 'untrusted_design_notes': self.team_work.brief},
                                 ensure_ascii=False)
            if self.team_work.contract:
                content += ('\n中枢会附加独立输入检查。保留指定接口，只打印题目要求的结果，不要额外输出。'
                            if self._lang == 'zh-CN' else
                            '\nThe host appends independent inputs. Keep the requested interface. Print only the requested output.')
            return content
        if not self._images:
            return self._prompt
        return [self._prompt, *(BinaryContent(data, media_type=media_type) for data, media_type in self._images)]

    # ------------------------------------------------------------ hooks around model requests
    def _before_request(self, ctx: RunContext[Any], request_context: ModelRequestContext) -> ModelRequestContext:
        self._check_budget()
        self._deliver_steering(ctx)
        if self._team_limiter:
            request_context = self._team_limiter.begin(request_context)
        if self.coding and (self._cancel_requested or self._app_guard and not self._app_guard()
                            or self._cloud_results and (not self._cloud_guard or not self._cloud_guard())):
            raise RunCancelled('Coding authorization changed')
        if self._tool_state.get('host.stopped') or (ctx.run_step >= self._limits.max_steps and not self._private_pass):
            self._last_request = True
            parameters = request_context.model_request_parameters
            final = InstructionPart(text(self._lang, 'turn.final_step'), dynamic=True)
            parameters = replace(parameters, function_tools=[], native_tools=[],
                                 instruction_parts=[*(parameters.instruction_parts or []), final])
            request_context = replace(request_context, model_request_parameters=parameters)
        return request_context

    def _after_response(self, ctx: RunContext[Any], response: ModelResponse) -> None:
        self._usage.add(response.usage, self._price)
        if self._team_limiter:
            self._team_limiter.complete(response)
        calls_tools = any(isinstance(part, ToolCallPart) and not isinstance(part, NativeToolCallPart)
                          for part in response.parts)
        if self.coding and sum(isinstance(p, ToolCallPart) for p in response.parts) > 1:
            raise TurnStopped('tool_failed', '编程操作必须逐项确认。' if self._lang == 'zh-CN'
                              else 'Only one coding operation is allowed at a time.')
        if calls_tools:
            return
        if (self.coding and not self.coding.project and not self.coding.nudged
                and not self._last_request and not self.coding.stopped):
            self.coding.nudged = True
            ctx.enqueue('Use the supplied runner to submit the complete corrected program as a function call.')
            return
        if self._steering and not self._last_request:
            # The model has answered. Enqueued now, the message makes Pydantic AI send one more
            # request instead of ending the run.
            self._deliver_steering(ctx)
        else:
            self._last_request = True

    # ------------------------------------------------------------ cost caps
    def _currency(self) -> str:
        return self._price.currency if self._price else 'CNY'

    def _check_budget(self) -> None:
        limits, spent = self._limits, self._usage.spent
        if limits.turn_cost_cap is not None and spent >= limits.turn_cost_cap:
            message = text(self._lang, 'turn.budget', cap=money(limits.turn_cost_cap), currency=self._currency())
            raise TurnStopped('budget_exceeded', message, status='incomplete')
        if limits.daily_cost_cap is not None and limits.spent_today + spent >= limits.daily_cost_cap:
            message = text(self._lang, 'turn.daily_budget', cap=money(limits.daily_cost_cap), currency=self._currency())
            raise TurnStopped('budget_exceeded', message, status='incomplete')

    def _budget_left(self) -> Decimal | None:
        limits, spent = self._limits, self._usage.spent
        left = [cap - spent for cap in (limits.turn_cost_cap,) if cap is not None]
        if limits.daily_cost_cap is not None:
            left.append(limits.daily_cost_cap - limits.spent_today - spent)
        return min(left) if left else None

    def _over_budget(self, estimate: CostEstimate | None) -> str | None:
        """Why a paid tool call must not run, or None if the caps allow it."""
        left = self._budget_left()
        if estimate is None or left is None or estimate.amount <= left:
            return None
        return text(self._lang, 'tool.over_budget', amount=money(estimate.amount), left=money(max(left, Decimal(0))),
                    currency=estimate.currency)

    def _deliver_steering(self, ctx: RunContext[Any]) -> None:
        while self._steering:
            ctx.enqueue(self._steering.pop(0))

    # ------------------------------------------------------------ function tools
    def _function_tool(self, spec: ToolSpec) -> Tool[Any]:
        async def call(ctx: RunContext[Any], **arguments: Any) -> Any:
            return await self._call(spec, ctx, arguments)

        assert spec.parameters is not None
        return Tool.from_schema(call, name=spec.name, description=spec.description or None,
                                json_schema=spec.parameters.model_json_schema(), takes_ctx=True,
                                sequential=spec.approval_preview is not None or isinstance(spec, (MCPTool, ClientTool)))

    async def _call(self, spec: ToolSpec, ctx: RunContext[Any] | _DirectCall, arguments: dict[str, Any]) -> Any:
        assert spec.parameters is not None and spec.handler is not None
        if (self._tool_state.get('host.stopped') or (self._cancel_requested and (self._app_guard or self._cloud_results))
                or (self._app_guard and not self._app_guard())
                or (self._cloud_results and (not self._cloud_guard or not self._cloud_guard()
                                            or self._tool_state.get('cloud.withheld')))):
            self._declined.add(ctx.tool_call_id or '')
            raise ToolFailed(text(self._lang, 'tool.declined'))
        if spec.name == 'launch_app':
            self._tool_state['desktop.guard'] = lambda: (
                not self._cancel_requested and (not self._app_guard or self._app_guard())
                and (not self._cloud_results or self._cloud_guard and self._cloud_guard()))
        if isinstance(spec, MCPTool) and spec.name == 'mcp_browser':
            self._tool_state['browser.owner'] = self._browser_owner
            self._tool_state['browser.guard'] = lambda: not self._cancel_requested and (
                not self._app_guard or self._app_guard())
        if isinstance(spec, ClientTool):
            self._tool_state['host.web_sources'] = {
                source.url for source in self._citation_sources.values()
                if source.source_type == 'web' and source.url
            }
        call_id = ctx.tool_call_id or ''
        if self.team_work and spec.name == 'run_python':
            await self.team_work.collect_design()
        arguments = self._checked_program(spec.name, arguments)
        try:
            parsed = spec.parameters.model_validate(arguments)
        except ValidationError as exc:
            raise ModelRetry(f'Invalid arguments for {spec.name}: {exc}') from exc
        estimate = spec.estimate_cost(parsed) if spec.estimate_cost else None
        reason = self._over_budget(estimate)
        if reason is None:
            if self.access_denied:
                self._declined.add(call_id)
                raise ToolFailed(text(self._lang,'tool.declined'))
            if self.requestable.get(spec.name) is spec and spec.name not in self.granted:
                if not self._app_guard or not self._app_guard():
                    self._declined.add(call_id)
                    raise ToolFailed(text(self._lang,'tool.declined'))
                self.asking_access[call_id]=spec.name
                try:
                    args=parsed.model_dump_json()
                    summary=f'{spec.title(self._lang)} · {spec.name}\n本次参数：{args}'
                    answer=await self._ask(ctx,summary,estimate,choices=('once',))
                finally:
                    self.asking_access.pop(call_id,None)
                if answer!='once' or self._cancel_requested or not self._app_guard() or self.access_denied:
                    self.access_denied=True
                    self._declined.add(call_id)
                    raise ToolFailed(text(self._lang,'tool.declined'))
            if self.coding and not self.coding.start(spec.name, getattr(parsed, 'code', '')):
                raise ToolFailed('Skipped duplicate program or exhausted retry budget.')
            if not await self._approve(spec, ctx, call_id, parsed, estimate):
                self._declined.add(call_id)
                raise ToolFailed(text(self._lang, 'tool.declined'))
            seconds = spec.timeout or self._limits.tool_timeout
            context = _ToolContext(call_id, self._lang, self.message_id, self._attachments, ctx,
                                   turn_state=self._tool_state, session_state=self._session_state, user_prompt=self._prompt,
                                   _ask=lambda summary, choices, always, targets: self._ask(
                                       ctx, _clip(summary, MAX_APPROVAL_SUMMARY), choices=choices, always=always,
                                       targets=targets),
                                   _cite=lambda source: self._cite(call_id, source))
            try:
                try:
                    async with asyncio.timeout(seconds) as context.deadline:
                        output = await spec.handler(context, parsed)
                finally:
                    # Money a tool reports spending counts even if it then fails or is cancelled.
                    if context.charged is not None:
                        self._usage.tool_cost += context.charged
            except ModelRetry:
                if self._cloud_results:
                    raise ToolFailed(text(self._lang, 'cloud.failed')) from None
                raise
            except TimeoutError:
                reason = text(self._lang, 'reason.timeout', seconds=f'{seconds:g}')
            except ToolDeclined:
                self._declined.add(call_id)
                raise ToolFailed(text(self._lang, 'tool.declined')) from None
            except ToolFailed as exc:
                reason = exc.message
            except Exception as exc:  # A tool's error goes back to the model as its result.
                reason = str(exc) or type(exc).__name__
            else:
                if estimate is not None and context.charged is None:
                    self._usage.tool_cost += estimate.amount
                if self.team_work and self.team_work.members and spec.name == 'run_python':
                    from .team_checks import verify_output
                    output = verify_output(self.team_work, output, parsed.code)
                rendered = spec.rendered(output, parsed.model_dump(mode='json'), self._lang)
                if spec.name == 'run_python' and isinstance(output, dict) and output.get('validation_error'):
                    rendered = replace(rendered, summary=output['validation_error'], failed=True)
                self._rendered[call_id] = rendered
                if not rendered.failed:
                    self._failures.pop(spec.name, None)
                result = self._with_citation_reminder(call_id, output)
                from .media_proposals import Proposal
                if isinstance(spec,Proposal):
                    # The model receives only a static acknowledgement. No host data is read or returned.
                    return 'Pending user confirmation in the host. Nothing has been executed.'
                if self.coding and spec.name == self.coding.request.runner and isinstance(output, dict) and (
                        not rendered.failed and not self.coding.project
                        or output.get('status') in ('timeout', 'output_limit')
                        or rendered.failed and self.coding.attempts > self.coding.request.max_repairs):
                    # No follow-up inference is required. The actual receipt stays with the client.
                    return 'Execution finished. The user received the local result.'
                if self._cloud_results and isinstance(spec, ClientTool) and spec.final_receipt:
                    # The turn terminates with its local receipt. Never export it
                    # or send another inference request with the host's result.
                    return 'Local approval handled. No further action.'
                if self._cloud_results and not isinstance(ctx, _DirectCall):
                    # Return the very same serialized value the owner saw. Never truncate an export preview.
                    try:
                        data = json.dumps(result, ensure_ascii=False, allow_nan=False, separators=(',', ':'))
                    except (TypeError, ValueError):
                        data = ''
                    if data and len(data) <= 64000 and await self._ask(ctx, text(
                            self._lang, 'cloud.export', tool=spec.title(self._lang), destination=self._cloud_destination, data=data),
                            choices=('once',), export_result=True) == 'once':
                        return data
                    self._tool_state['cloud.withheld'] = True
                    return text(self._lang, 'cloud.withheld')
                return result
        if self._cloud_results:
            reason = text(self._lang, 'cloud.failed')
        reason = _shorten(reason)
        failures = self._failures.get(spec.name, 0) + 1
        self._failures[spec.name] = failures
        if failures >= self._limits.max_consecutive_failures:
            raise TurnStopped('tool_failed', self._failed_twice(spec.name, reason), step_id=call_id, reason=reason)
        raise ToolFailed(reason)

    def _with_citation_reminder(self, call_id: str, output: Any) -> Any:
        """What the model gets from a tool that cited sources: the result, ending with how to cite them. The
        instructions say it once; on 2026-12-17 minicpm5:15b-a2.5b cited a file it had read in 5 of 10 turns with
        that alone and in 10 of 10 with the reminder next to the id. The step's output, which the page shows and
        the database keeps, stays as the tool returned it."""
        ids = self._step_citations.get(call_id)
        if not ids:
            return output
        marks = [f'[{citation_id}]' for citation_id in ids]
        reminder = (text(self._lang, 'citations.reminder_one', id=marks[0]) if len(marks) == 1
                    else text(self._lang, 'citations.reminder_many', ids=' '.join(marks)))
        if isinstance(output, dict):
            return output if 'citation' in output else {**output, 'citation': reminder}
        if isinstance(output, (list, tuple)):
            return {'results': list(output), 'citation': reminder}
        if isinstance(output, str):
            return f'{output}\n\n{reminder}'
        return output

    async def _approve(self, spec: ToolSpec, ctx: RunContext[Any] | _DirectCall, call_id: str, arguments: BaseModel,
                       estimate: CostEstimate | None) -> bool:
        if spec.approval == 'auto' or (spec.approval == 'once' and spec.name in self._approved_tools):
            return True
        if spec.approval_preview:
            # Never clip executable code. A refusal blocks retries for the rest of this turn.
            key = 'declined.' + spec.name
            if self._tool_state.get(key):
                return False
            try:
                summary = spec.approval_preview(arguments, self._lang)
            except (ToolError, OSError, ValueError) as exc:
                raise ToolFailed(text(self._lang, 'cloud.failed') if self._cloud_results
                                 else _shorten(str(exc))) from None
            if await self._ask(ctx, summary, estimate, choices=('once',)) != 'once':
                self._tool_state[key] = True
                return False
            return not self._cancel_requested and not self._tool_state.get(key)
        summary = _clip(json.dumps(arguments.model_dump(mode='json'), ensure_ascii=False), MAX_SUMMARY_ARGUMENTS)
        approved = await self._ask(ctx, summary, estimate) is not None
        if approved and spec.approval == 'once':
            self._approved_tools.add(spec.name)
        return approved

    async def _ask(self, ctx: RunContext[Any] | _DirectCall, summary: str, estimate: CostEstimate | None = None, *,
                   choices: tuple[str, ...] = (), always: ApprovalHook | None = None,
                   targets: tuple[str, ...] = (), export_result: bool = False) -> str | None:
        """Emits `approval.required` for the running tool call and waits for `decide()`. Returns the
        decision, or None for no; no answer within `approval_timeout` counts as no."""
        approval_id = f'apr_{uuid.uuid4().hex[:16]}'
        pending = _Approval(asyncio.get_running_loop().create_future(), choices, always, targets)
        self._approvals[approval_id] = pending
        try:
            await ctx.emit(CastoriceApprovalRequest(approval_id=approval_id, cost_estimate=estimate, export_result=export_result,
                                                    arguments_summary=summary, choices=choices, targets=targets))
            async with asyncio.timeout(self._limits.approval_timeout):
                decision = await pending.future
                if decision and self._cloud_results and (not self._cloud_guard or not self._cloud_guard()
                                                         or self._cancel_requested):
                    return None
                if decision and self._app_guard and (self._cancel_requested or not self._app_guard()):
                    return None
                return decision
        except TimeoutError:
            return None
        finally:
            self._approvals.pop(approval_id, None)

    def _failed_twice(self, tool: str, reason: str) -> str:
        spec = self._tools.get(tool) or self._native.get(tool)
        return text(self._lang, 'tool.failed_twice', tool=spec.title(self._lang) if spec else tool, reason=reason)

    # ------------------------------------------------------------ Pydantic AI events -> protocol events
    def _translate(self, event: Any) -> Iterator[ev._Event]:
        if isinstance(event, PartStartEvent):
            part = event.part
            if isinstance(part, TextPart):
                if part.content:
                    yield ev.TextDelta(text=part.content)
            elif isinstance(part, ThinkingPart):
                if self._thinking and part.content:
                    yield ev.ReasoningDelta(text=part.content)
            elif isinstance(part, NativeToolCallPart):
                yield from self._native_call(part)
            elif isinstance(part, NativeToolReturnPart):
                yield from self._native_result(part)
        elif isinstance(event, PartDeltaEvent):
            delta = event.delta
            if isinstance(delta, TextPartDelta):
                if delta.content_delta:
                    yield ev.TextDelta(text=delta.content_delta)
            elif isinstance(delta, ThinkingPartDelta):
                if self._thinking and delta.content_delta:
                    yield ev.ReasoningDelta(text=delta.content_delta)
        elif isinstance(event, FunctionToolCallEvent):
            part = event.part
            yield from self._open_step(part.tool_call_id, self._tools.get(part.tool_name) or self.requestable.get(part.tool_name), part.tool_name, _arguments(part.args))
        elif isinstance(event, FunctionToolResultEvent):
            yield from self._function_result(event.part)
        elif isinstance(event, CastoriceStepProgress):
            if event.tool_call_id in self._steps:
                yield ev.StepProgress(step_id=event.tool_call_id, progress=event.progress, detail=event.detail)
        elif isinstance(event, CastoriceApprovalRequest):
            step = self._steps.get(event.tool_call_id or '')
            estimate = event.cost_estimate
            yield ev.ApprovalRequired(
                approval_id=event.approval_id, step_id=event.tool_call_id or '',
                tool='app_permission' if event.tool_call_id in self.asking_access else 'cloud_export' if event.export_result else step.tool if step else event.tool_name or '',
                arguments_summary=event.arguments_summary,
                cost_estimate=ev.CostEstimate(amount=float(estimate.amount), currency=estimate.currency) if estimate else None,
                choices=list(event.choices) or None,
                targets=list(event.targets) or None,
            )

    def _checked_program(self, name, arguments):
        if name == 'run_python' and self.team_work and self.team_work.contract:
            from .team_checks import with_tests
            return with_tests(self.team_work.contract, arguments)
        return arguments

    def _open_step(self, step_id: str, spec: ToolSpec | None, tool: str, arguments: dict[str, Any]) -> Iterator[ev._Event]:
        name = spec.name if spec else tool
        arguments = self._checked_program(name, arguments)
        self._steps[step_id] = _Step(name, spec, arguments)
        yield ev.StepStart(step_id=step_id, tool=name, label=spec.label(self._lang) if spec else tool, input=arguments or None)

    def _native_call(self, part: NativeToolCallPart) -> Iterator[ev._Event]:
        arguments = _arguments(part.args)
        step = self._steps.get(part.tool_call_id)
        if step is None:
            yield from self._open_step(part.tool_call_id, self._native.get(part.tool_name), part.tool_name, arguments)
        elif arguments:
            # The finished item replaces the started one and may say more (the code that ran).
            step.input = arguments

    def _native_result(self, part: NativeToolReturnPart) -> Iterator[ev._Event]:
        if part.tool_call_id not in self._steps:
            yield from self._open_step(part.tool_call_id, self._native.get(part.tool_name), part.tool_name, {})
        step = self._steps.pop(part.tool_call_id)
        if part.outcome == 'failed':
            reason = _reason(part.content) or text(self._lang, 'reason.unknown')
            yield ev.StepEnd(step_id=part.tool_call_id, status='failed', summary=text(self._lang, 'step.failed', reason=reason),
                             input=step.input or None, output=_jsonable(part.content))
            failures = self._failures.get(step.tool, 0) + 1
            self._failures[step.tool] = failures
            if failures >= self._limits.max_consecutive_failures:
                self._stop = TurnStopped('tool_failed', self._failed_twice(step.tool, reason))
            return
        self._failures.pop(step.tool, None)
        rendered = (step.spec.rendered(part.content, step.input, self._lang) if step.spec
                    else Rendered(text(self._lang, 'step.done'), output=part.content))
        yield from self._finish(part.tool_call_id, step, rendered)

    def _function_result(self, part: ToolReturnPart) -> Iterator[ev._Event]:
        step = self._steps.pop(part.tool_call_id, None)
        if step is None:
            return
        if part.outcome != 'success' or part.tool_call_id in self._declined:
            self._step_citations.pop(part.tool_call_id, None)  # The model did not get what they named.
        if part.tool_call_id in self._declined:
            yield ev.StepEnd(step_id=part.tool_call_id, status='declined', summary=text(self._lang, 'step.declined'),
                             input=step.input or None)
        elif part.outcome in ('interrupted', 'skipped'):
            yield ev.StepEnd(step_id=part.tool_call_id, status='cancelled', summary=text(self._lang, 'step.cancelled'),
                             input=step.input or None)
        elif part.outcome != 'success':
            reason = _reason(part.content) or text(self._lang, 'reason.unknown')
            yield ev.StepEnd(step_id=part.tool_call_id, status='failed', summary=text(self._lang, 'step.failed', reason=reason),
                             input=step.input or None)
        else:
            rendered = self._rendered.pop(part.tool_call_id, None)
            if rendered is None:
                rendered = (step.spec.rendered(part.content, step.input, self._lang) if step.spec
                            else Rendered(text(self._lang, 'step.done'), output=part.content))
            yield from self._finish(part.tool_call_id, step, rendered)
            # A process can return useful diagnostics and still fail. Preserve them in step.end.
            if rendered.failed and not (self.coding and step.tool == self.coding.request.runner):
                failures = self._failures.get(step.tool, 0) + 1
                self._failures[step.tool] = failures
                if failures >= self._limits.max_consecutive_failures:
                    self._stop = TurnStopped('tool_failed', self._failed_twice(step.tool, rendered.summary))

    def _cite(self, step_id: str, source: Source) -> str:
        """The citation id of `source`, new if no step of the turn has used it, listed with the step."""
        key = (source.source_type, source.url, source.file_id, source.page, source.quote)
        citation_id = self._citations.get(key)
        if citation_id is None:
            citation_id = self._citations[key] = f'c{len(self._citations) + 1}'
            self._citation_sources[citation_id] = source
        cited = self._step_citations.setdefault(step_id, [])
        if citation_id not in cited:
            cited.append(citation_id)
        return citation_id

    def _finish(self, step_id: str, step: _Step, rendered: Rendered) -> Iterator[ev._Event]:
        # The sources the tool cited while it ran (ToolContext.cite), then those its result shows.
        for source in rendered.sources:
            self._cite(step_id, source)
        citation_ids = self._step_citations.pop(step_id, [])
        for citation_id in citation_ids:
            if citation_id not in self._sent_citations:
                self._sent_citations.add(citation_id)
                source = self._citation_sources[citation_id]
                yield ev.Citation(id=citation_id, source_type=source.source_type, title=source.title, url=source.url,
                                  file_id=source.file_id, page=source.page, quote=source.quote)
        artifact_ids: list[str] = []
        for media in rendered.media:
            self._artifact_count += 1
            artifact_id = f'a{self._artifact_count}'
            yield ev.Artifact(artifact_id=artifact_id, kind=media.kind, uri=media.uri, title=media.title)
            artifact_ids.append(artifact_id)
        yield ev.StepEnd(step_id=step_id, status='failed' if rendered.failed else 'completed',
                         summary=rendered.summary, citations=citation_ids,
                         artifacts=artifact_ids, input=step.input or None, output=_jsonable(rendered.output))

    # ------------------------------------------------------------ the end of a turn
    def _classify(self, exc: BaseException) -> tuple[str, ev.Error | None]:
        lang = self._lang
        stop = _find(exc, TurnStopped)
        if stop is not None:
            self._stop = stop
            return stop.status, ev.Error(code=stop.code, message=stop.message)  # type: ignore[arg-type]
        if self._cancel_requested or _find(exc, RunCancelled) is not None:
            return 'cancelled', None
        if isinstance(exc, UsageLimitExceeded):
            return 'incomplete', ev.Error(code='max_steps', message=text(lang, 'turn.max_steps', count=self._limits.max_steps))
        if isinstance(exc, ModelHTTPError):
            code = 'rate_limited' if exc.status_code == 429 else 'model_error'
            retryable = exc.status_code in (408, 409, 429) or exc.status_code >= 500
            message = _http_error_message(exc)
            if full := _CONTEXT_FULL.search(message):
                message = text(lang, 'turn.context_full', needed=full.group(1), size=full.group(2))
            return 'failed', ev.Error(code=code, message=message, retryable=retryable)
        if isinstance(exc, ModelAPIError):
            return 'failed', ev.Error(code='model_error', message=_message(exc), retryable=True)
        if isinstance(exc, UnexpectedModelBehavior):
            match = re.match(r"Tool '([^']+)' exceeded max retries", _message(exc))
            if match:
                # Pydantic AI's own retries (invalid arguments) ran out; close that tool's step as failed.
                tool = match.group(1)
                reason = _shorten(str(exc.__cause__)) if exc.__cause__ else text(lang, 'reason.unknown')
                step_id = next((key for key, step in reversed(self._steps.items()) if step.tool == tool), None)
                self._stop = TurnStopped('tool_failed', self._failed_twice(tool, reason), step_id=step_id, reason=reason)
                return 'failed', ev.Error(code='tool_failed', message=self._stop.message)
            return 'failed', ev.Error(code='model_error', message=_message(exc), retryable=True)
        logger.error('Agent turn %s failed', self.message_id, exc_info=exc)
        return 'failed', ev.Error(code='internal', message=text(lang, 'turn.internal', name=type(exc).__name__))

    def _close_open_steps(self) -> Iterator[ev._Event]:
        stop = self._stop
        for step_id, step in self._steps.items():
            if stop is not None and stop.step_id == step_id:
                summary = text(self._lang, 'step.failed', reason=stop.reason or text(self._lang, 'reason.unknown'))
                yield ev.StepEnd(step_id=step_id, status='failed', summary=summary, input=step.input or None)
            else:
                yield ev.StepEnd(step_id=step_id, status='cancelled', summary=text(self._lang, 'step.cancelled'),
                                 input=step.input or None)
        self._steps.clear()

    def _usage_event(self) -> ev.Usage:
        usage = self._usage
        tool_requests: dict[str, int] = {}
        for native, count in usage.tool_requests.items():
            spec = self._native.get(native)
            name = spec.name if spec else native
            tool_requests[name] = tool_requests.get(name, 0) + count
        known = usage.cost is not None and self._price is not None
        return ev.Usage(
            input_tokens=usage.input_tokens, output_tokens=usage.output_tokens,
            cost=float(round(usage.spent, 6)) if known else None,
            currency=self._price.currency if known else None,  # type: ignore[union-attr]
            requests=usage.requests, tool_requests=tool_requests,
            cache_read_tokens=usage.cache_read_tokens, reasoning_tokens=usage.reasoning_tokens,
        )


def build_model(route: Mapping[str, Any]) -> DashScopeResponsesModel:
    """The model for a settings route from Configuration.runtime(): {'provider', 'model', 'api_key', 'base_url'}.

    An Ollama route may also say whether the model can think ('can_think'), from Ollama's /api/show.
    """
    if route.get('provider') == 'openai_chat':
        from providers.modelbest_chat import CompatibleChat
        from .planning import cloud_inference
        if not cloud_inference(route):
            raise ValueError('Invalid cloud route')
        return CompatibleChat(route['model'],api_key=route['api_key'],base_url=route['base_url'])
    if route.get('provider') == 'modelbest':
        from providers.modelbest import valid
        from providers.modelbest_chat import ModelBestChatModel
        if not valid(route) or route.get('offline'):
            raise ValueError('Invalid ModelBest route')
        return ModelBestChatModel(route['model'], api_key=route['api_key'], verified=route.get('tools_verified') is True, catalog=route.get('catalog_verified') is True)
    if route.get('provider') == 'ollama':
        return OllamaResponsesModel(route['model'], base_url=route.get('base_url') or DEFAULT_OLLAMA_URL,
                                    can_think=route.get('can_think', True))
    return DashScopeResponsesModel(route['model'], api_key=route.get('api_key') or '',
                                   base_url=route.get('base_url') or DEFAULT_BASE_URL)


def citation_ids(answer: str) -> list[str]:
    """The citation ids an answer uses, in order."""
    return [match[1] or match[3] for match in CITATION_MARK.finditer(answer)]


def strip_citations(answer: str) -> str:
    """An answer without its citation ids. Each turn numbers its citations from c1, so an earlier answer's
    ids would name the new turn's sources. A link keeps its text."""
    return CITATION_MARK.sub(lambda match: match[2] or '', answer)


def history_messages(messages: Sequence[Mapping[str, Any]]) -> list[ModelMessage]:
    """Earlier turns as Pydantic AI messages. Only the text of user and assistant messages is kept, and
    answers lose their citation ids: they named sources of their own turn."""
    result: list[ModelMessage] = []
    for message in messages:
        content = message.get('content')
        if not isinstance(content, str) or not content.strip():
            continue
        if message.get('role') == 'user':
            result.append(ModelRequest(parts=[UserPromptPart(content)]))
        elif message.get('role') == 'assistant':
            result.append(ModelResponse(parts=[TextPart(strip_citations(content))]))
    return result


_E = TypeVar('_E', bound=BaseException)


def _find(exc: BaseException | None, kind: type[_E]) -> _E | None:
    """`exc` or the first exception of `kind` among its causes, contexts and group members."""
    stack, seen = [exc], set()
    while stack:
        current = stack.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, kind):
            return current
        if isinstance(current, BaseExceptionGroup):
            stack.extend(current.exceptions)
        stack.extend((current.__cause__, current.__context__))
    return None


def _arguments(args: Any) -> dict[str, Any]:
    if isinstance(args, dict):
        return args
    if isinstance(args, str) and args.strip():
        try:
            value = json.loads(args)
        except ValueError:
            return {'raw': args}
        return value if isinstance(value, dict) else {'value': value}
    return {}


def _reason(content: Any) -> str:
    if isinstance(content, str):
        return _shorten(content)
    if isinstance(content, list) and content and all(isinstance(item, dict) and 'msg' in item for item in content):
        return _shorten('; '.join(str(item['msg']) for item in content))
    if content in (None, '', [], {}):
        return ''
    return _shorten(json.dumps(_jsonable(content), ensure_ascii=False))


def _shorten(value: str, limit: int = MAX_REASON_LENGTH) -> str:
    return _clip(' '.join(value.split()), limit)


def _saved(always: Callable[[], bool | None]) -> bool:
    """Runs a tool's "always" hook; False if it could not save the permission."""
    try:
        return always() is not False
    except Exception:
        logger.exception('Saving an "always allow" permission failed')
        return False


def _clip(value: str, limit: int) -> str:
    """Caps the length but keeps line breaks and spaces, as in an approval card's question and path."""
    value = value.strip()
    return value if len(value) <= limit else value[: limit - 1] + '…'


def _message(exc: BaseException) -> str:
    return _shorten(str(getattr(exc, 'message', None) or exc))


def _jsonable(value: Any) -> Any:
    return to_jsonable_python(value, fallback=str)


def _http_error_message(exc: ModelHTTPError) -> str:
    body = exc.body
    if isinstance(body, dict):
        error = body.get('error')
        message = (error.get('message') if isinstance(error, dict) else error) or body.get('message')
        if message:
            return _shorten(str(message))
    if isinstance(body, str) and body.strip():
        return _shorten(body)
    return f'HTTP {exc.status_code}'
