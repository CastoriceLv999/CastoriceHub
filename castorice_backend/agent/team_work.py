"""Turn-local admission, cancellation and accounting shared by all team roles."""

from __future__ import annotations

import asyncio
import time
import re
import logging
import uuid
from contextlib import aclosing
from dataclasses import replace

from pydantic_ai.exceptions import RunCancelled
from pydantic_ai.usage import UsageLimits

from . import events as ev
from .team import MEMBERS
from .team_request import member_count
from .team_verify import arithmetic_target


def category(question, coding):
    if coding:
        return coding.request.mode
    if arithmetic_target(question) is not None:
        return "math"
    if re.search(r"json", question, re.I):
        return "json"
    if re.search(r"核对|账单|对账|异常|reconcil|audit", question, re.I) or (
        question.count("=") > 5 and "\n" in question
    ):
        return "reconcile"
    if re.search(r"比对|修订版|文本差异|compare|diff", question, re.I):
        return "text"
    if len(question) <= 100 and "\n" not in question:
        return "quick"
    return "analysis"


def recommended(kind, length):
    if kind == "math":
        return 192
    if kind == "quick":
        return 512
    if kind == "sandbox":
        return 1280 if length <= 210 else 2304
    if kind in ("host", "project"):
        return 6144
    if kind == "reconcile":
        return 4096
    return 1536 if length <= 512 else 4096


class RequestGate:
    """Reserve the worst-case output before dispatch, including parallel requests."""

    def __init__(self, session, limit, *, leave_review=False, dynamic=False):
        self.session = session
        self.limit = limit
        self.leave_review = leave_review
        self.dynamic = dynamic
        self.held = 0

    def begin(self, ctx):
        s = self.session
        s.guard()
        s.turn._check_budget()
        reserve = 1 if self.leave_review else 0
        limit = self.limit
        if self.dynamic:
            if s.turn.coding.attempts or s.turn.coding.nudged:
                limit = s.expand("developer", min(4096, 2 * self.limit))
            else:
                limit = s.allowance("developer", limit)
        cap = min(limit, s.remaining - reserve * 256)
        if (
            self.dynamic
            and s.expected_peer
            and not s.expected_peer.done()
            and s.inflight == 0
            and not s.contract
        ):
            cap = min(cap, max(64, s.remaining - reserve * 256 - 400))
        if self.held or s.calls >= s.max_calls - reserve or cap < 32:
            s.exhausted()
        s.calls += 1
        s.inflight += 1
        s.peak = max(s.peak, s.inflight)
        s.reserved += cap
        self.held = cap
        return replace(
            ctx,
            model_settings={
                **(ctx.model_settings or {}),
                "max_tokens": cap,
                "dashscope_enable_thinking": False,
            },
        )

    def complete(self, response):
        s = self.session
        charged = response.usage.output_tokens
        allowance, self.held = self.held, 0
        s.reserved -= allowance
        s.inflight -= 1
        # A missing usage record must never release unaccounted capacity.
        s.spent += charged or allowance
        if s.spent > s.target:
            s.raise_target(s.spent)
        s.guard()
        if charged > allowance or s.remaining < 0:
            s.exhausted()


class TeamSession:
    def __init__(self, turn, options, roster, cloud, memory=None):
        self.turn = turn
        self.options = options
        self.lang = turn._lang
        self.question = turn._prompt
        self.location = "cloud" if cloud else "local"
        self.max_calls = min(options.max_calls, turn._limits.max_steps)
        self.max_tokens = options.max_tokens
        self.members = member_count(
            options, self.question, turn.coding is not None, self.max_calls
        )
        self.names = MEMBERS[: self.members]
        self.lanes = min(
            options.concurrency,
            max(1, self.members),
            (turn._schedule or {}).get("concurrency", 2) or 1,
        )
        self.category = category(self.question, turn.coding)
        self.memory = memory
        self.memory_samples = 0
        self.memory_strategy = "default"
        self.pending_design = None
        self.expected_peer = None
        self.initial_tokens = min(
            self.max_tokens, recommended(self.category, len(self.question))
        )
        self.started = time.monotonic()
        self.inflight = self.peak = self.expansions = self.checks = self.conflicts = 0
        if memory is not None and self.members:
            try:
                hint = memory.suggest(
                    self.category,
                    concurrency=self.lanes,
                    max_calls=self.max_calls,
                    max_tokens=self.max_tokens,
                )
                self.memory_samples = hint.samples
                self.memory_strategy = hint.strategy
                if hint.samples >= 3:
                    self.initial_tokens = min(
                        self.max_tokens
                        if hint.strategy == "verify"
                        else self.initial_tokens,
                        max(self.initial_tokens // 2, hint.initial_tokens),
                    )
                    self.lanes = max(1, min(self.lanes, hint.concurrency))
            except (OSError, ValueError, RuntimeError):
                logging.getLogger(__name__).warning("Experience hint unavailable")
        self.target = self.initial_tokens
        self._pool = roster._remote if cloud else roster._inference
        self._slots = asyncio.Semaphore(self.lanes)
        self.calls = self.reserved = self.spent = 0
        self.launched = set()
        self.active = set()
        self.strategy = (
            "single" if not self.members else "coding" if turn.coding else "analysis"
        )
        self.outcome = ""
        self.contract = None
        self.probe = {}
        self.revisions = 0
        self.completed_agents = set()
        self.brief = ""

    @property
    def remaining(self):
        return self.max_tokens - self.reserved - self.spent

    def raise_target(self, goal):
        old = self.target
        self.target = min(self.max_tokens, max(goal, old))
        if self.target > old:
            self.expansions += 1

    def allowance(self, role, desired):
        # Soft targets adapt per request. Gate reservations enforce the original
        # hard cap even if both parallel roles request an extension at once.
        limits = {
            "quick": 96 if self.category == "math" else 256,
            "planner": 460,
            "tester": 288,
            "developer": (1100 if len(self.question) <= 210 else 1850)
            if self.category == "sandbox"
            else 4096,
            "reviewer": 256,
            "worker": 2048,
            "summary": 2048,
        }
        cap = limits.get(role, 2048)
        if self.memory_strategy == "compact" and role not in ("developer", "quick"):
            cap = max(128, cap * 3 // 4)
        if self.memory_strategy == "verify" and role in ("reviewer", "worker"):
            cap = min(4096, cap * 3 // 2)
        if role == "quick":
            cap = max(
                48 if self.category == "math" else 128, min(cap, self.target // 2)
            )
        if role == "developer" and self.category == "sandbox":
            cap = min(cap, max(768, self.target - 224))
        return min(desired, cap, max(0, self.remaining))

    def expand(self, role, desired):
        granted = min(desired, max(0, self.remaining))
        target = min(self.max_tokens, self.spent + granted)
        if target > self.target:
            self.raise_target(target)
        elif granted > self.allowance(role, desired):
            self.expansions += 1
        return granted

    def validation(self, kind, status, detail, count=1):
        self.guard()
        if status not in ("passed", "failed", "unknown"):
            raise ValueError("Unsupported check status")
        self.checks += 1
        if status == "failed":
            self.conflicts += 1
        label = "本地核验" if self.lang == "zh-CN" else "Local check"
        sid = "team_validation_" + uuid.uuid4().hex
        yield ev.StepStart(step_id=sid, tool="team_validation", label=label)
        yield ev.StepEnd(
            step_id=sid,
            status="completed",
            summary=detail[:200],
            output=dict(
                kind=kind, status=status, detail=detail[:200], count=max(0, count)
            ),
        )

    async def remember(self, status):
        if (
            not self.memory
            or not self.launched
            or self.turn._cancel_requested
            or status == "cancelled"
        ):
            return
        outcome = self.outcome or status
        if outcome in ("declined", "cancelled"):
            return
        if len(self.completed_agents) < 2 or self.conflicts:
            outcome = "incomplete" if outcome == "completed" else outcome
        try:
            await asyncio.to_thread(
                self.memory.record,
                self.category,
                status=outcome,
                calls=self.calls,
                output_tokens=self.turn._usage.output_tokens,
                elapsed_ms=max(1, int(1000 * (time.monotonic() - self.started))),
                contributors=len(self.completed_agents),
                revisions=self.revisions,
                concurrency=self.peak,
                conflicts=self.conflicts,
            )
        except (ValueError, OSError, RuntimeError):
            logging.getLogger(__name__).warning(
                "Could not persist anonymous scheduling statistics"
            )

    def share(self, n):
        return max(64, self.remaining // max(1, n))

    def exhausted(self):
        from .engine import TurnStopped

        self.outcome = "budget_exceeded"
        raise TurnStopped(
            "budget_exceeded",
            "本轮已达到团队请求或输出上限，未继续执行。"
            if self.lang == "zh-CN"
            else "Team request or output limit reached. Stopped before further work.",
            status="incomplete",
        )

    def cancel(self):
        for task in tuple(self.active):
            task.cancel()

    def guard(self):
        t = self.turn
        if (
            t._cancel_requested
            or t._app_guard
            and not t._app_guard()
            or t._cloud_results
            and (
                not t._cloud_guard
                or not t._cloud_guard()
                or t._tool_state.get("cloud.withheld")
            )
        ):
            raise RunCancelled("Team consent changed")

    async def ask(self, instruction, prompt, *, tokens):
        """One fresh tool-free member. Share accounting, never model history, grants or a file system."""
        from .engine import Turn

        self.guard()
        t = self.turn
        task = asyncio.current_task()
        self.active.add(task)
        try:
            async with self._slots, self._pool:
                self.guard()
                child = Turn(
                    t._model,
                    prompt,
                    instructions=instruction,
                    thinking=False,
                    lang=self.lang,
                    price=t._price,
                    limits=replace(t._limits, max_steps=1),
                )
                child._private_pass = True
                child._usage = t._usage
                child._team_limiter = RequestGate(self, tokens)
                chunks = []
                async with child._agent().run_stream_events(
                    prompt,
                    model_settings={"dashscope_enable_thinking": False},
                    usage_limits=UsageLimits(request_limit=1),
                ) as stream:
                    async for item in stream:
                        if t._cancel_requested:
                            raise RunCancelled("Team cancelled")
                        for e in child._translate(item):
                            if isinstance(e, ev.TextDelta):
                                chunks.append(e.text)
                self.guard()
                return "".join(chunks).strip()
        except asyncio.CancelledError:
            if t._cancel_requested:
                raise RunCancelled("Team cancelled") from None
            raise
        finally:
            self.active.discard(task)

    async def collect_design(self):
        # Synchronize at the executable boundary, never after an approval.
        future = self.pending_design
        if future is None or self.contract is not None:
            return
        try:
            raw = await asyncio.shield(future)
        except asyncio.CancelledError:
            if self.turn._cancel_requested:
                raise RunCancelled("Design cancelled")
            raise
        self.guard()
        if raw and self.contract is None:
            from .team_checks import contract

            self.contract = contract(raw, self.question)

    def assign(self, role, occupied=()):
        # Stable actors for an unchanged plan. An extra pass may reuse an actor.
        priority = {
            "developer": 0,
            "reviewer": 1,
            "architect": 2,
            "tester": 3,
            "compute": 0,
            "read": 1,
            "verify": 2,
        }.get(role, 0)
        n = priority % len(self.names)
        pool = self.names[n:] + self.names[:n]
        return next((name for name in pool if name not in occupied), pool[0])

    def revise(self, reason):
        self.guard()
        self.revisions += 1
        sid = "team_revision_" + uuid.uuid4().hex
        message = " ".join(str(reason).split())[:360]
        yield ev.StepStart(
            step_id=sid,
            tool="team_revision",
            label="更新分工" if self.lang == "zh-CN" else "Plan update",
        )
        yield ev.StepEnd(
            step_id=sid,
            status="completed",
            summary=message,
            output=dict(reason=message, revision=self.revisions),
        )

    def plan(self):
        en = self.lang == "en-US"
        if self.members:
            why = (
                ("Team explicitly selected." if en else "已按本轮选择启用团队。")
                if self.options.mode == "on"
                else (
                    "The coordinator is assessing the task."
                    if en
                    else "遐蝶正在评估任务。"
                )
            )
        else:
            why = (
                "Using a single assistant for this turn."
                if en
                else "本轮无需分工，由遐蝶直接处理。"
            )
        sid = "team_plan_" + uuid.uuid4().hex
        yield ev.StepStart(
            step_id=sid, tool="team_plan", label="Team plan" if en else "团队分工"
        )
        yield ev.StepEnd(
            step_id=sid,
            status="completed",
            summary=why,
            output=dict(
                mode=self.options.mode,
                strategy=self.strategy,
                category=self.category,
                initial_tokens=self.initial_tokens,
                memory_samples=self.memory_samples,
                memory_strategy=self.memory_strategy,
                members=self.members,
                concurrency=self.lanes,
                max_calls=self.max_calls,
                max_tokens=self.max_tokens,
                reason=why,
                location=self.location,
            ),
        )

    def report(self, status):
        sid = "team_budget_" + uuid.uuid4().hex
        label = "Team usage" if self.lang == "en-US" else "团队用量"
        yield ev.StepStart(step_id=sid, tool="team_budget", label=label)
        yield ev.StepEnd(
            step_id=sid,
            status="completed",
            summary=label,
            output=dict(
                calls=self.calls,
                max_calls=self.max_calls,
                output_tokens=self.turn._usage.output_tokens,
                max_tokens=self.max_tokens,
                members=len(self.launched),
                peak_concurrency=self.peak,
                expansions=self.expansions,
                checks=self.checks,
                memory_samples=self.memory_samples,
                contributors=len(self.completed_agents),
                revisions=self.revisions,
                concurrency=self.lanes,
                status=self.outcome or status,
            ),
        )

    async def run(self):
        self.guard()
        if self.options.mode == "on" and self.members < 2:
            self.exhausted()
        for e in self.plan():
            yield e
        if self.turn.coding:
            from .team_programming import run_programming

            work = run_programming(self)
        elif self.members:
            from .team_analysis import run_analysis

            work = run_analysis(self)
        else:
            answer = await self.ask(
                "Answer the user directly in their language. You have no tools.",
                self.question,
                tokens=self.remaining,
            )
            if not answer:
                raise RunCancelled("Empty reply")
            yield ev.TextDelta(text=answer)
            return
        workers = {}
        async with aclosing(work):
            async for event in work:
                if isinstance(event, ev.StepStart) and event.tool == "subtask":
                    self.launched.add(event.input.get("agent"))
                    workers[event.step_id] = event.input.get("agent")
                if (
                    isinstance(event, ev.StepEnd)
                    and event.status == "completed"
                    and event.output
                    and workers.get(event.step_id)
                ):
                    self.completed_agents.add(workers[event.step_id])
                yield event
        if self.turn._cancel_requested:
            raise RunCancelled("Team cancelled")
        if (
            self.options.mode == "on"
            and not self.outcome
            and len(self.completed_agents) < 2
        ):
            from .engine import TurnStopped

            self.outcome = "incomplete"
            raise TurnStopped(
                "model_error",
                "未完成两位不同成员的独立工作。"
                if self.lang == "zh-CN"
                else "Two independent contributions are required.",
                status="incomplete",
            )
