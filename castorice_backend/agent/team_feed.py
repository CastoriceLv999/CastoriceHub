"""A read-only projection of one existing turn. Observers never own the model stream."""
from __future__ import annotations

import asyncio
from collections import deque
import json
import uuid

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse

from .team import LEADER, actor_id

PROTOCOL = dict(version=1, catalog='team', snapshot='turns/{request_id}/team',
                events='turns/{request_id}/team/events', replay=128)
HEADERS = {'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no'}
WORK = ('subtask', 'dependency')


def packet(cursor, kind, value):
    return f'id: {cursor}\nevent: {kind}\ndata: {json.dumps(value, ensure_ascii=False, separators=(",", ":"))}\n\n'


class Timeline:
    """One writer on the application event loop, with a bounded journal for reconnecting readers."""

    def __init__(self, request_id, message_id):
        self.request_id = request_id
        self.message_id = message_id
        self.epoch = uuid.uuid4().hex
        self.sequence = 0
        self.nodes = {}
        self.status = 'running'
        self.journal = deque(maxlen=PROTOCOL['replay'])
        self.changed = asyncio.Event()

    def cursor(self):
        return f'{self.epoch}.{self.sequence}'

    def snapshot(self):
        return dict(version=1, request_id=self.request_id, message_id=self.message_id,
                    leader_id=actor_id(LEADER), status=self.status, cursor=self.cursor(),
                    nodes=list(self.nodes.values()))

    def _publish(self, kind, **body):
        self.sequence += 1
        data = dict(type=kind, version=1, request_id=self.request_id, message_id=self.message_id,
                    cursor=self.cursor(), **body)
        self.journal.append((self.sequence, packet(self.cursor(), kind, data)))
        self.changed.set()
        self.changed = asyncio.Event()

    def _node(self, step_id, tool, info, label):
        info = info if isinstance(info, dict) else {}
        index = info.get('index') or len(self.nodes) + 1
        prior = {node['index']: node['id'] for node in self.nodes.values()}
        after = info.get('after') or []
        return dict(id=step_id, parent_id=self.message_id, index=index, agent_id=actor_id(info.get('agent')),
                    task=info.get('task') or label, kind=info.get('kind', 'task'),
                    location=info.get('location'), attempt=info.get('attempt', 1), retry_of=prior.get(index),
                    after=after, depends_on=[prior[i] for i in after if i in prior], label=label,
                    status='queued' if tool == 'subtask' else 'skipped', detail='', progress=None,
                    summary='', output=None, citations=[])

    def observe(self, event):
        kind = event.type
        if kind == 'message.end':
            self.finish(event.status)
            return
        key = getattr(event, 'step_id', None)
        if kind == 'step.start' and event.tool in WORK:
            node = self._node(key, event.tool, event.input, event.label)
        elif key in self.nodes:
            node = dict(self.nodes[key])
            if kind == 'step.progress':
                node.update(status='running', detail=event.detail, progress=event.progress)
            elif kind == 'approval.required':
                node.update(status='waiting_approval')
            elif kind == 'step.end':
                node.update(status='skipped' if node['status'] == 'skipped' else event.status,
                            summary=event.summary, output=event.output, citations=event.citations)
                if event.status == 'completed':
                    node['progress'] = 1
            else:
                return
        else:
            return
        self.nodes[key] = node
        self._publish('team.task', node=node)

    def finish(self, status='cancelled'):
        if self.status != 'running':
            return
        for key, node in self.nodes.items():
            if node['status'] in ('queued', 'running', 'waiting_approval'):
                self.nodes[key] = dict(node, status='cancelled')
                self._publish('team.task', node=self.nodes[key])
        self.status = status
        self._publish('team.end', status=status)

    @classmethod
    def restore(cls, request_id, message):
        timeline = cls(request_id, message['id'])
        timeline.status = message['status']
        for step in message['steps']:
            if step['tool'] not in WORK:
                continue
            node = timeline._node(step['id'], step['tool'], step['input'], step['label'])
            status = 'skipped' if step['tool'] == 'dependency' else step['status']
            node.update(status=status, detail=step.get('detail') or '', summary=step.get('summary') or '',
                        output=step.get('output'), progress=step.get('progress'), citations=step.get('citations') or [])
            timeline.nodes[step['id']] = node
        return timeline

    def resume(self, cursor):
        if cursor and cursor.startswith(self.epoch + '.'):
            number = cursor[len(self.epoch)+1:]
            if number.isascii() and number.isdigit() and len(number) <= 12:
                seq = int(number)
                if self.sequence - len(self.journal) <= seq <= self.sequence:
                    return seq
        return None

    async def events(self, cursor, check):
        seq = self.resume(cursor)
        while True:
            try:
                check()
            except HTTPException:
                return
            if seq is None or seq < self.sequence - len(self.journal):
                seq = self.sequence
                yield packet(self.cursor(), 'team.snapshot', dict(type='team.snapshot', **self.snapshot()))
            elif seq < self.sequence:
                # Send one entry at a time so a slow reader never blocks the writer or misses revocation.
                seq += 1
                yield self.journal[seq - self.journal[0][0]][1]
            elif self.status != 'running':
                return
            else:
                try:
                    await asyncio.wait_for(self.changed.wait(), 10)
                except TimeoutError:
                    yield ': keepalive\n\n'


def mount_team(router, authorize, lookup, active, log):
    def resolve(request, request_id):
        state = authorize(request)
        row = lookup(request_id, state)
        job = active.get(request_id)
        if job and job.generation == state['generation']:
            return job.timeline
        history = log.conversation(row['conversation_id'], message_id=row['message_id'])
        if not history or not history['messages']:
            raise HTTPException(410, '请求记录已删除')
        return Timeline.restore(request_id, history['messages'][0])

    @router.get('/api/v1/host/turns/{request_id}/team')
    @router.get('/api/v1/md/turns/{request_id}/team')
    async def snapshot(request_id: str, request: Request):
        timeline = resolve(request, request_id)
        return JSONResponse(timeline.snapshot(), headers=HEADERS)

    @router.get('/api/v1/host/turns/{request_id}/team/events')
    @router.get('/api/v1/md/turns/{request_id}/team/events')
    async def observe(request_id: str, request: Request):
        timeline = resolve(request, request_id)
        initial = authorize(request)
        def check():
            state = authorize(request)
            if state['revision'] != initial['revision'] or state['generation'] != initial['generation']:
                raise HTTPException(403, '授权已更新')
            lookup(request_id, state)
        return StreamingResponse(timeline.events(request.headers.get('last-event-id'), check),
                                 media_type='text/event-stream', headers=HEADERS)
