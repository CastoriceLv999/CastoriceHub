"""Turn-local admission, cancellation and accounting shared by all team roles."""

from __future__ import annotations

import asyncio
import uuid
from contextlib import aclosing
from dataclasses import replace

from pydantic_ai.exceptions import RunCancelled
from pydantic_ai.usage import UsageLimits

from . import events as ev
from .team import MEMBERS
from .team_request import member_count


class RequestGate:
    """Reserve the worst-case output before dispatch, including parallel requests."""

    def __init__(self, session, limit, *, leave_review=False):
        self.session = session
        self.limit = limit
        self.leave_review = leave_review
        self.held = 0

    def begin(self, ctx):
        s = self.session
        s.guard()
        s.turn._check_budget()
        reserve = 1 if self.leave_review else 0
        cap = min(self.limit, s.remaining - reserve * 256)
        if self.held or s.calls >= s.max_calls - reserve or cap < 64:
            s.exhausted()
        s.calls += 1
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
        # A missing usage record must never release unaccounted capacity.
        s.spent += charged or allowance
        s.guard()
        if charged > allowance or s.remaining < 0:
            s.exhausted()


class TeamSession:
    def __init__(self, turn, options, roster, cloud):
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
