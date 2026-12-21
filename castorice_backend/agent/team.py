"""Team execution. One roster is shared by native and paired conversations."""
from __future__ import annotations

import asyncio
import random
import re
import uuid
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import aclosing, asynccontextmanager

from . import events as ev
from .text import text

LEADER = 'Castorice'
MEMBERS = ('Hyacine', 'Cyrene', 'Denia', 'Denia·Dark', 'Robin', 'Evernight')
LIMIT = len(MEMBERS)
ACTORS = {name.lower().replace('·', '-'): name for name in (LEADER, *MEMBERS)}


def actor_id(name):
    return next((key for key, original in ACTORS.items() if name == original), None)


_REQUEST = re.compile(r'^(?:请|让|请让|帮我|请帮我)?(?:使用|开启|安排|交给|派出|调用|让)?'
                      r'(?:团队协作|多\s*agent\s*协作|子\s*agent|子智能体|分派子任务|分配子任务)'
                      r'(?:模式)?\s*[：:]\s*', re.I)


def requested(prompt: str) -> bool:
    return bool(_REQUEST.match(prompt.strip()))


def split_tasks(prompt: str, explicit: bool) -> list[str]:
    value = prompt.strip() if explicit else _REQUEST.sub('', prompt.strip(), count=1)
    return [line.strip() for line in value.splitlines() if line.strip()]


class Roster:
    """Draw without replacement. A lease outlives the worker's nested steps, including retries."""

    def __init__(self):
        self._unused = set(MEMBERS)
        self._busy: set[str] = set()
        self._slots = asyncio.Semaphore(LIMIT)
        self._inference = asyncio.Semaphore(2)
        self._paid = asyncio.Semaphore(1)
        self._remote = asyncio.Semaphore(2)

    def cloud_slot(self):
        return self._paid

    @asynccontextmanager
    async def assign(self):
        async with self._slots:
            # No await between checking availability and taking the name. A worker spanning
            # a refill is never eligible while busy. Prefer undrawn names as soon as they return.
            available = set(MEMBERS) - self._busy
            if not self._unused:
                self._unused = set(MEMBERS)
            candidates = self._unused & available
            name = random.SystemRandom().choice(sorted(candidates or available))
            self._unused.discard(name)
            self._busy.add(name)
            try:
                yield name
            finally:
                self._busy.remove(name)

    async def run(self, tasks: Sequence[str], factory: Callable, lang: str, *, local: bool,
                  lanes: int | None = None,
                  metadata: dict[str, dict] | None = None, approvals: dict | None = None,
                  refill: Callable[[], str | None] | None = None) -> AsyncIterator:
        """Multiplex private worker streams into existing step events. No raw reasoning is forwarded."""
        queue = asyncio.Queue()
        pool = self._inference if local else self._remote if lanes == 2 else self._paid
        batch = asyncio.Semaphore(max(1, min(2, lanes or 2)))

        async def worker(task: str):
            step_id = 'worker_' + uuid.uuid4().hex
            async with self.assign() as name:
                info = {'agent': name, 'agent_id': actor_id(name), 'task': task, 'parent': LEADER,
                        'parent_id': actor_id(LEADER), **(metadata or {}).get(task, {})}
                forwarded = set()
                citations = []
                queue.put_nowait(ev.StepStart(step_id=step_id, tool='subtask',
                                              label=text(lang, 'team.queued'), input=info))

                def progress(detail):
                    queue.put_nowait(ev.StepProgress(step_id=step_id, detail=detail))

                status, summary, result = 'failed', text(lang, 'team.failed'), []
                try:
                    async with batch, pool:
                        progress(text(lang, 'team.working'))
                        child = factory(name, task)
                        async with aclosing(child.events()) as stream:
                            async for event in stream:
                                if isinstance(event, ev.MessageStart) and event.skills:
                                    info = {**info, 'skills': event.skills}
                                elif isinstance(event, ev.StepStart):
                                    result.clear()
                                    label = event.label
                                    if event.tool in ('list_folder', 'read_file') and event.input:
                                        name_part = str(event.input.get('path', '')).replace('\\', '/').split('/')[-1]
                                        if name_part:
                                            label += ' · ' + name_part[:100]
                                    progress(label)
                                elif isinstance(event, ev.StepProgress) and event.detail:
                                    progress(event.detail)
                                elif isinstance(event, ev.StepEnd):
                                    citations.extend(key for key in event.citations or () if key not in citations)
                                    progress(text(lang, 'team.review'))
                                elif isinstance(event, ev.Citation):
                                    citations.append(event.id)
                                    queue.put_nowait(event)
                                elif isinstance(event, ev.ApprovalRequired) and approvals is not None:
                                    key = event.approval_id
                                    approvals[key] = child._approvals[key]
                                    forwarded.add(key)
                                    queue.put_nowait(event.model_copy(update={'step_id': step_id}))
                                elif isinstance(event, ev.TextDelta):
                                    if not result:
                                        progress(text(lang, 'team.writing'))
                                    result.append(event.text)
                                elif isinstance(event, ev.Error):
                                    summary = event.message
                                elif isinstance(event, ev.MessageEnd):
                                    if event.status == 'completed' and ''.join(result).strip():
                                        status, summary = 'completed', text(lang, 'team.done')
                                    elif event.status == 'cancelled':
                                        status, summary = 'cancelled', text(lang, 'step.cancelled')
                except Exception:
                    # An unavailable worker must not erase successful siblings or leak provider details.
                    status, summary = 'failed', text(lang, 'team.failed')
                finally:
                    if approvals is not None:
                        for key in forwarded:
                            approvals.pop(key, None)
                output = ''.join(result).strip() if status == 'completed' else ''
                queue.put_nowait(ev.StepEnd(step_id=step_id, status=status, summary=summary,
                                           input=info, output=output, citations=citations))

        # A single lease per worker, including those waiting for a model. Do not queue a seventh
        # worker until a slot is released, even when another conversation is already running.
        if not 1 <= len(tasks) <= LIMIT:
            raise ValueError('Expected one to six tasks')
        jobs = [asyncio.create_task(worker(task)) for task in tasks]
        for job in jobs:
            job.add_done_callback(queue.put_nowait)
        try:
            pending = len(jobs)
            while pending:
                event = await queue.get()
                if isinstance(event, asyncio.Task):
                    event.result()
                    pending -= 1
                    # StepEnd precedes the done callback. The caller has recorded the result,
                    # so newly ready work can use a slot before unrelated siblings finish.
                    while refill and pending < LIMIT:
                        next_task = refill()
                        if next_task is None:
                            break
                        job = asyncio.create_task(worker(next_task))
                        jobs.append(job)
                        job.add_done_callback(queue.put_nowait)
                        pending += 1
                else:
                    yield event
        finally:
            for job in jobs:
                job.cancel()
            await asyncio.gather(*jobs, return_exceptions=True)
