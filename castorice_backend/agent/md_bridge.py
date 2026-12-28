"""Loopback transport for independent applications and the legacy shared Studio link."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
from contextlib import nullcontext
import json
import re
import sqlite3
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import anyio
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse

from storage import AgentLog

from .media_proposals import MEDIA_TOOLS
from .api import TurnRequest
from .planning import disclosure
from .events import EVENT_TYPES, PROTOCOL_VERSION, StepProgress, encode_sse, event_schema
from .md_chat import MODELS, ChatRequest, ChatResult
from .md_protocol import (MAX_BODY, MAX_CONTEXTS, MAX_MESSAGES, MAX_TEXT, Decision, LinkChange,
                          MDRequest, MemoryControl, Steering, digest, read_body)
from .capabilities import CapabilityRegistry, EXTERNAL_TOOLS, OFFLINE, PUBLIC, SETUP_GRANT, hub_review
from .app_dispatch import AppDecision, AppPolicy, approval_rows, app_catalog, check_app_grants, dependencies
from . import host_tools
from .pairing import Pairings
from . import common_access as common
from .chat_review import Layout, Slot
from .team_profiles import mount_profiles
from .team_feed import PROTOCOL as TEAM_PROTOCOL, Timeline, mount_team
from .service import Service, PROTOCOL as SERVICE_PROTOCOL
from .host_protocol import Binding, Channel, Negotiations, Offer, Receipt, TTL, VERSION, conflict as host_conflict

HEADERS = {'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no'}
LOOPBACK = {'127.0.0.1', 'localhost', '::1'}


def local_only(request: Request) -> None:
    if (request.url.hostname not in LOOPBACK or not request.client or request.client.host not in LOOPBACK):
        raise HTTPException(403, '只允许本机连接')


def settings_page(request: Request) -> None:
    local_only(request)
    # Browsers cannot send this header cross-origin without a successful CORS preflight.
    # The main app also checks Origin, including the development proxy's allowed origins.
    if (request.headers.get('x-castorice-settings') != '1' or 'authorization' in request.headers
            or request.headers.get('sec-fetch-site', 'same-origin') != 'same-origin'
            or (request.method != 'GET' and
                urlsplit(request.headers.get('origin', '')).hostname not in LOOPBACK)):
        raise HTTPException(403, '请在 Castorice 的设置中管理接入')


@dataclass
class Running:
    turn: Any
    record: Any
    events: AsyncIterator[Any]
    generation: str
    timeline: Timeline
    channel: Channel | None = None
    policy: AppPolicy | None = None
    reviews: dict = field(default_factory=dict)
    client_approvals: set[str] = field(default_factory=set)
    web_approvals: set[str] = field(default_factory=set)
    dialogs: dict[str, asyncio.Task] = field(default_factory=dict)
    cards: dict[str, Slot] = field(default_factory=dict)
    card_errors: set[str] = field(default_factory=set)

    def drop_card(self, aid):
        card = self.cards.pop(aid,None)
        if card:
            card.stop.set()

    def dismiss(self):
        for aid in list(self.cards):
            self.drop_card(aid)
        for task in self.dialogs.values():
            task.cancel()
        self.dialogs.clear()

    async def close(self) -> None:
        self.dismiss()
        if self.channel:
            self.channel.close()
        self.turn.cancel()
        with anyio.move_on_after(6, shield=True):
            await self.events.aclose()
        self.record.close()  # Also covers a disconnect before the first event.


class ManagedStream(StreamingResponse):
    """Release the active slot even when sending headers or a chunk fails."""
    def __init__(self, stream: AsyncIterator[str], headers: dict[str, str], close: Callable[[], Awaitable[None]]):
        super().__init__(stream, media_type='text/event-stream', headers=headers)
        self.cleanup = close

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            await self.cleanup()


def md_router(runtime: Callable[[str], Mapping[str, Any]], log: AgentLog, center: CapabilityRegistry,
              prepare: Callable[..., Awaitable[Any]],
              run_events: Callable[..., AsyncIterator[Any]], *, refresh, profiles, service=None, memory=None) -> APIRouter:
    router = APIRouter()
    db = log.database
    active: dict[str, Running] = {}
    catalog = center.md_catalog
    host_grants = {host_tools.grant(k) for k in host_tools.CATALOG}
    pairings = Pairings(db)
    service = service or Service()
    agreements: dict[str, Negotiations] = {}
    # One short-lived, non-executable suggestion per pairing. Never save the prompt.
    suggestions = {}

    def notices():
        for key, row in list(suggestions.items()):
            if row['until'] <= time.monotonic():
                suggestions.pop(key, None)
        return [dict(pairing_id=k, revision=v['revision'], tools=v['tools'])
                for k,v in suggestions.items()]

    def namespace_for(state):
        return agreements.setdefault(state['generation'], Negotiations())

    def grant_rows():
        return db.query('SELECT pairing_id, generation, revision FROM host_links')

    def invalidate(generation):
        service.invalidate(generation)
        for key, row in list(suggestions.items()):
            if row['generation'] == generation:
                suggestions.pop(key, None)
        previous = agreements.pop(generation, None)
        if previous:
            previous.clear()
        for job in list(active.values()):
            if job.generation == generation:
                job.timeline.changed.set()
                if job.channel:
                    job.channel.close()
                job.dismiss()
                job.turn.cancel()
        if service.native_reviews:
            service.native_reviews.saved.prune(grant_rows())

    def link() -> sqlite3.Row:
        return db.query('SELECT * FROM md_link WHERE singleton=1')[0]

    def authorize(request: Request) -> sqlite3.Row:
        local_only(request)
        auth = request.headers.get('authorization', '')
        if auth.startswith('Bearer cst1.'):
            paired = pairings.authenticate(auth[7:]) if len(request.headers.getlist('authorization')) == 1 else None
            if not paired:
                raise HTTPException(401, {'code': 'not_paired'}, headers={'WWW-Authenticate': 'Bearer'})
            return paired
        state = link()
        if not state['verifier']:
            raise HTTPException(403, '请先在 Castorice 设置中启用 Studio 接入')
        if (len(request.headers.getlist('authorization')) != 1 or not auth.startswith('Bearer ')
                or not hmac.compare_digest(hashlib.sha256(auth[7:].encode()).hexdigest(), state['verifier'])):
            raise HTTPException(401, '接入密钥无效或已更换', headers={'WWW-Authenticate': 'Bearer'})
        return state

    def describe(state: sqlite3.Row, snapshot: Mapping[str, Any] | None = None) -> dict[str, Any]:
        route = snapshot if snapshot is not None else runtime('agent')
        provider = route.get('provider')
        tools = set(json.loads(state['tools']))
        paired = 'pairing_id' in state.keys()
        current = center.resolve(route, 'paired' if paired else 'md', grants=tools)
        available = current.available
        compatible = center.resolve(route, 'compat', grants=set(available)).available
        details = {name: {'title': item.title('zh-CN'), 'approval': item.spec.approval,
                          'requires': list(item.spec.requires), 'state': item.state,
                          'confirmation': item.confirmation, 'implementation': item.implementation}
                   for name, item in current.entries.items() if not item.reason}
        # A new route or policy requires fresh consent in the document client.
        public = disclosure(route)
        binding = [state['revision'], provider, route.get('connection'), route.get('base_url'), route['model']]
        extra = {}
        if paired:
            extra['service_protocol'] = SERVICE_PROTOCOL
            extra['dispatch'] = AppPolicy.describe(current, route, tools)
            if not route.get('offline') and route.get('tools_verified',True):
                extra['dispatch']['proposals']=1
                extra['dispatch']['bili_proposal']=1
                extra['dispatch']['media_tools'] = list(MEDIA_TOOLS)
            if service.native_reviews:
                extra['dispatch']['native_review'] = 1
                extra['dispatch']['chat_review'] = 1
                extra['dispatch']['inline_review'] = 1
                extra['dispatch']['request_access'] = 1
                extra['dispatch']['session_review'] = 1
            for name, row in details.items():
                if hub_review(name):
                    row.update(confirmation='each', review_at='hub')
                    row['requires'] = sorted(set(row['requires'] + dependencies(name)))
            binding.extend([state['generation'], state['client_id'], extra, route.get('routing')])
        if public:
            cloud = route.get('review') or {}
            binding.extend([public, cloud.get('id'), cloud.get('base_url')])
        route_id = digest([binding, details, compatible])
        return {**public, 'route_id': route_id, 'provider': provider, 'model': route['model'],
                'loopback': urlsplit(route.get('base_url') or '').hostname in LOOPBACK,
                'configured': (provider == 'ollama' or bool(route.get('api_key')))
                              and route.get('hybrid', {}).get('inference') != 'unavailable',
                'tools': available, 'compat_tools': sorted(compatible), 'tool_info': details, **extra}

    def overview() -> JSONResponse:
        state = link()
        recent = db.query('SELECT r.created_at, m.model, m.status, m.cost, m.currency FROM md_requests r '
                          'JOIN messages m ON m.id = r.message_id WHERE r.generation=? '
                          'ORDER BY r.created_at DESC LIMIT 8', (state['generation'],))
        snapshot = runtime('agent')
        items = center.resolve(snapshot, 'md', grants=set(catalog))
        return JSONResponse({'enabled': bool(state['verifier']), 'revision': state['revision'],
                             'tools': json.loads(state['tools']), 'route': describe(state, snapshot),
                             'catalog': [{**item.public('zh-CN'), 'offline': name in OFFLINE, 'public': name in PUBLIC}
                                         for name, item in items.entries.items()],
                             'host_catalog': [row for row in host_tools.settings_rows(snapshot)
                                              if not row['name'].startswith('host_app_')],
                             'recent': [dict(r) for r in recent]}, headers=HEADERS)

    @router.get('/api/settings/md')
    async def settings(request: Request) -> JSONResponse:
        settings_page(request)
        await refresh()
        return overview()

    def check_tools(names):
        tools = set(names)
        if len(tools) != len(names):
            raise HTTPException(422, '工具不能重复')
        if not tools <= catalog.keys() | host_grants or any(
                not set(catalog[t].requires) <= tools for t in tools if t in catalog):
            raise HTTPException(422, '工具不存在或未选择所需的依赖')
        if 'host_browser_click' in tools and 'host_browser_read' not in tools:
            raise HTTPException(422, '访问宿主页面链接需要授权内置浏览器读取')

    def validate_app(names):
        check_app_grants(center, names, host_grants, check_tools)

    pairings.mount(router, local_only, settings_page, validate_app, invalidate,
                   lambda: sum(len(j.reviews) for j in active.values()) + len(notices()), service.count)

    @router.get('/api/settings/clients/catalog')
    async def permissions(request: Request):
        settings_page(request)
        await refresh()
        route = runtime('agent')
        return JSONResponse({'tools': app_catalog(center, route), 'model': route['model'],
                             'profiles': common.PROFILES}, headers=HEADERS)

    @router.get('/api/settings/clients/reviews')
    async def pending(request: Request):
        settings_page(request)
        saved = service.native_reviews.saved.public(grant_rows()) if service.native_reviews else []
        return JSONResponse({'reviews': approval_rows(active), 'suggestions': notices(),
                             'remembered_apps': saved}, headers=HEADERS)

    @router.post('/api/settings/clients/{pairing_id}/launches/{uid}/revoke')
    async def forget_launch(pairing_id: str, uid: str, request: Request):
        settings_page(request)
        row = pairings.find(pairing_id)
        manager = service.native_reviews
        if not manager or not row or not manager.saved.revoke(manager.saved.scope(row), uid):
            raise host_conflict('review_inactive')
        return JSONResponse({'ok': True}, headers=HEADERS)

    @router.post('/api/settings/clients/{pairing_id}/dismiss')
    async def dismiss(pairing_id: str, request: Request):
        settings_page(request)
        suggestions.pop(pairing_id, None)
        return JSONResponse({'ok': True}, headers=HEADERS)

    @router.post('/api/settings/clients/reviews/{key}/{approval_id}')
    async def review(key: str, approval_id: str, request: Request):
        settings_page(request)
        body = await read_body(request, AppDecision)
        job = active.get(key)
        if job and approval_id in job.reviews and job.reviews[approval_id].tool=='app_permission':
            raise HTTPException(403,'请在已配对应用内确认权限')
        if job and job.policy and job.policy.popup and job.policy.popup.provisional:
            raise HTTPException(403, '请在本机弹窗中确认此临时请求')
        if not job or not job.policy or approval_id not in job.reviews:
            raise host_conflict('review_inactive')
        if not job.policy.current():
            job.turn.cancel()
            raise host_conflict('review_inactive')
        try:
            card = job.cards.get(approval_id)
            # Serialize the web decision with native mouse-up, including the fade-out.
            with card.lock if card else nullcontext():
                if card and (card.committed is not None or card.stop.is_set()):
                    raise host_conflict('review_inactive')
                decision = job.turn.decide(approval_id, body.approved, target_index=body.target_index)
                if card and decision is not None:
                    card.stop.set()
        except ValueError:
            raise HTTPException(422, '请选择当前审批卡中的一个目标') from None
        if decision is None:
            raise host_conflict('review_inactive')
        job.reviews.pop(approval_id, None)
        job.drop_card(approval_id)
        if task := job.dialogs.pop(approval_id, None):
            task.cancel()
        log.approval_decided(job.turn.message_id, approval_id, body.approved)
        return {'ok': True, 'decision': decision}

    @router.put('/api/settings/md')
    async def configure(request: Request) -> JSONResponse:
        settings_page(request)
        await refresh()
        change = await read_body(request, LinkChange)
        check_tools(change.tools)
        tools = set(change.tools)
        with db.transaction() as conn:
            state = conn.execute('SELECT * FROM md_link WHERE singleton=1').fetchone()
            if change.revision != state['revision']:
                raise HTTPException(409, '接入设置有变化，请刷新')
            verifier = (change.verifier or state['verifier']) if change.enabled else None
            if change.enabled and (not verifier or verifier == hashlib.sha256(b'').hexdigest()):
                raise HTTPException(422, '请创建接入密钥')
            generation = uuid.uuid4().hex if verifier != state['verifier'] else state['generation']
            conn.execute('UPDATE md_link SET revision=revision+1, verifier=?, generation=?, tools=? WHERE singleton=1',
                         (verifier, generation, json.dumps(sorted(tools) if change.enabled else [])))
        invalidate(state['generation'])
        return overview()

    def memory_for(request):
        state = authorize(request)
        if memory is None or 'pairing_id' not in state.keys():
            raise HTTPException(403,'Independent host pairing required')
        return memory.bind(state['client_id'],state['pairing_id'],runtime('agent'))

    @router.get('/api/v1/host/team/memory')
    async def memory_status(request: Request):
        return JSONResponse(memory_for(request).status(),headers=HEADERS)

    @router.post('/api/v1/host/team/memory')
    async def change_memory(request: Request):
        authorize(request)
        change=await read_body(request,MemoryControl)
        memo=memory_for(request)
        if change.action=="clear":
            result=await asyncio.to_thread(memo.clear)
        else:
            result=await asyncio.to_thread(memo.set_enabled,change.action=="enable")
        return JSONResponse(result,headers=HEADERS)

    @router.get('/api/v1/host/capabilities')
    @router.get('/api/v1/md/capabilities')
    async def capabilities(request: Request) -> JSONResponse:
        authorize(request)
        await refresh()
        state = authorize(request)
        snapshot = runtime('agent')
        route = describe(state, snapshot)
        return JSONResponse({'version': 1, 'protocol': PROTOCOL_VERSION, 'team_protocol': TEAM_PROTOCOL, **route,
                             'host_protocol': dict(host_tools.discovery(set(json.loads(state['tools'])), snapshot,
                                                                     paired='pairing_id' in state.keys()),
                                                   studio_markdown=int('pairing_id' in state.keys()
                                                                       and state['client_id'] == 'castorice-md'
                                                                       and host_tools.studio_route(snapshot)),
                                                   media_agent=int('pairing_id' in state.keys()),
                                                   series_session=int('pairing_id' in state.keys()),
                                                   ai_tools=2 if 'pairing_id' in state.keys() and not host_tools.reason('app.actions.invoke', snapshot) else 0,
                                                   setting_once=int('pairing_id' in state.keys()
                                                                    and state['client_id'] == 'castorice-md'
                                                                    and not host_tools.reason('app.settings.set', snapshot))),
                             'limits': {'body_bytes': MAX_BODY, 'context_count': MAX_CONTEXTS,
                                        'messages': MAX_MESSAGES, 'text_chars': MAX_TEXT, 'per_item_chars': 64_000},
                             'events': list(EVENT_TYPES), 'event_schema': event_schema(),
                             'request_schema': MDRequest.model_json_schema()}, headers=HEADERS)

    @router.post('/api/v1/host/negotiate')
    @router.post('/api/v1/md/negotiate')
    async def negotiate(request: Request):
        authorize(request)
        offer = await read_body(request, Offer)
        await refresh()
        state = authorize(request)
        if any(k.startswith('app.') for k in offer.capabilities) and 'pairing_id' not in state.keys():
            raise HTTPException(403, {'code': 'independent_pairing_required'})
        if 'client_id' in state.keys() and state['client_id'] != offer.client_id:
            raise HTTPException(403, {'code': 'client_mismatch'})
        route = runtime('agent')
        if offer.studio_markdown and not host_tools.studio_allowed(offer, route):
            raise HTTPException(403, {'code': 'studio_document_scope'})
        if not offer.studio_markdown and offer.setting_once is not None and (
                'pairing_id' not in state.keys() or state['client_id'] != 'castorice-md'
                or host_tools.grant(offer.capabilities[0]) in json.loads(state['tools'])
                or host_tools.reason(offer.capabilities[0], route)):
            raise HTTPException(403, {'code': 'setting_once_unavailable'})
        if offer.route_id != describe(state, route)['route_id']:
            raise host_conflict('route_changed')
        if db.query('SELECT 1 FROM md_requests WHERE request_id=?', (offer.request_id,)):
            raise host_conflict('request_used')
        accepted, rejected = host_tools.negotiate(offer, set(json.loads(state['tools'])), route)
        agreement = namespace_for(state).issue(offer, state['generation'], accepted)
        return JSONResponse({'version': VERSION, 'request_id': offer.request_id, 'route_id': offer.route_id,
                             'host': agreement.binding.model_dump() if accepted else None,
                             'accepted': accepted, 'rejected': rejected, 'ttl_seconds': TTL,
                             'replaces': {host_tools.CATALOG[k].replaces: k for k in accepted
                                          if host_tools.CATALOG[k].replaces}}, headers=HEADERS)

    def lookup(request_id: str, state: sqlite3.Row) -> sqlite3.Row:
        rows = db.query('SELECT r.message_id, m.conversation_id FROM md_requests r '
                        'LEFT JOIN messages m ON m.id = r.message_id WHERE r.request_id=? AND r.generation=?',
                        (request_id, state['generation']))
        if not rows:
            raise HTTPException(404, '找不到对应请求')
        if not rows[0]['conversation_id']:
            raise HTTPException(410, '记录已删除，原任务不会自动重做')
        return rows[0]

    mount_profiles(router, profiles, settings_page, authorize)
    service.mount(router, authorize, settings_page, pairings, active, runtime, refresh)
    mount_team(router, authorize, lookup, active, log)

    def running(request_id: str, state: sqlite3.Row) -> Any:
        lookup(request_id, state)
        if request_id not in active:
            raise HTTPException(409, '任务已经结束')
        return active[request_id].turn

    @router.get('/api/v1/host/turns/{request_id}')
    @router.get('/api/v1/md/turns/{request_id}')
    async def result(request: Request, request_id: str) -> JSONResponse:
        row = lookup(request_id, authorize(request))
        data = log.conversation(row['conversation_id'], message_id=row['message_id'])
        if not data or not data['messages']:
            raise HTTPException(410, '记录已删除')
        message = data['messages'][0]
        message['approvals'] = [a for a in message['approvals'] if not hub_review(a['tool'])]
        return JSONResponse({'request_id': request_id, 'message': message,
                             'tasks': log.message_tasks(row['message_id'])}, headers=HEADERS)

    @router.post('/api/v1/host/turns/{request_id}/reviews/{ref}/layout')
    async def place_card(request: Request, request_id: str, ref: str):
        # A ref locates a pending surface. It is never a decision credential.
        state = authorize(request)
        if 'pairing_id' not in state.keys() or not service.native_reviews:
            raise HTTPException(403,'Independent application pairing required')
        layout = await read_body(request, Layout)
        job = active.get(request_id)
        if (not job or not job.policy or not job.policy.popup or job.generation!=state['generation']
                or job.policy.pairing_id!=state['pairing_id'] or not job.policy.current()):
            raise host_conflict('review_inactive')
        slot = next((s for s in job.cards.values() if s.ref==ref),None)
        if not slot or slot.step!=layout.step_id:
            raise host_conflict('review_inactive')
        if not await service.native_reviews.same_peer(request,slot.window):
            raise HTTPException(403,{'code':'review_peer_mismatch'})
        if active.get(request_id) is not job or not job.policy.current():
            raise host_conflict('review_inactive')
        response = slot.update(layout)
        if response is None:
            raise host_conflict('review_layout_stale')
        return JSONResponse(response,headers=HEADERS)

    @router.post('/api/v1/host/turns/{request_id}/cancel')
    @router.post('/api/v1/md/turns/{request_id}/cancel')
    async def cancel(request: Request, request_id: str) -> dict[str, bool]:
        lookup(request_id, authorize(request))
        if job := active.get(request_id):
            if job.channel:
                job.channel.close()
            job.dismiss()
            job.turn.cancel()
        return {'ok': True, 'active': bool(job)}

    @router.post('/api/v1/host/turns/{request_id}/steer')
    @router.post('/api/v1/md/turns/{request_id}/steer')
    async def steer(request: Request, request_id: str) -> dict[str, bool]:
        authorize(request)
        body = await read_body(request, Steering)
        turn = running(request_id, authorize(request))
        channel = active[request_id].channel
        if channel and (channel.agreement.offer.setting_once is not None or channel.agreement.offer.studio_markdown):
            # One proposal, one original message. A follow-up must negotiate anew.
            return {'queued': False}
        return {'queued': turn.steer(body.text)}

    @router.post('/api/v1/host/turns/{request_id}/approvals/{approval_id}')
    @router.post('/api/v1/md/turns/{request_id}/approvals/{approval_id}')
    async def approve(request: Request, request_id: str, approval_id: str) -> dict[str, Any]:
        authorize(request)
        body = await read_body(request, Decision)
        turn = running(request_id, authorize(request))
        job = active[request_id]
        if approval_id in job.reviews:
            raise HTTPException(403, {'code': 'review_in_hub'})
        if job.policy and approval_id not in job.client_approvals:
            raise HTTPException(409, '审批已经失效或已处理')
        try:
            decision = turn.decide(approval_id, body.approved, body.scope)
        except ValueError:
            raise HTTPException(400, '这项审批不提供所选的允许方式') from None
        if decision is None:
            raise HTTPException(409, '审批已经失效或已处理')
        job.client_approvals.discard(approval_id)
        if not body.approved and approval_id in job.web_approvals:
            # Stop before a follow-up model call can open a native desktop prompt.
            turn.cancel()
        job.web_approvals.discard(approval_id)
        log.approval_decided(turn.message_id, approval_id, body.approved)
        return {'ok': True, 'decision': decision}

    def channel_for(request_id):
        job = active.get(request_id)
        if not job or not job.channel:
            raise host_conflict('host_call_inactive')
        return job.channel

    @router.post('/api/v1/host/turns/{request_id}/calls/{call_id}/claim')
    @router.post('/api/v1/md/turns/{request_id}/calls/{call_id}/claim')
    async def claim(request: Request, request_id: str, call_id: str):
        authorize(request)
        binding = await read_body(request, Binding)
        lookup(request_id, authorize(request))
        return JSONResponse(channel_for(request_id).claim(call_id, binding), headers=HEADERS)

    @router.post('/api/v1/host/turns/{request_id}/calls/{call_id}/result')
    @router.post('/api/v1/md/turns/{request_id}/calls/{call_id}/result')
    async def receive(request: Request, request_id: str, call_id: str):
        authorize(request)
        body = await read_body(request, Receipt)
        state = authorize(request)
        lookup(request_id, state)
        negotiations = namespace_for(state)
        if negotiations.acknowledged(request_id, call_id, body):
            return {'ok': True, 'duplicate': True}
        channel_for(request_id).finish(call_id, body)
        negotiations.remember(request_id, call_id, body)
        return {'ok': True, 'duplicate': False}

    def conflict(key: str, generation: str, fingerprint: str, location: str) -> None:
        found = db.query('SELECT generation, fingerprint FROM md_requests WHERE request_id=?', (key,))
        if not found:
            return
        same = found[0]['generation'] == generation and found[0]['fingerprint'] == fingerprint
        raise HTTPException(409, {'code': 'duplicate' if same else 'id_conflict', 'request_id': key},
                            headers={'Location': location} if same else None)

    async def start(request: Request, body: MDRequest, state: sqlite3.Row,
                    chat: ChatRequest | None = None) -> StreamingResponse | JSONResponse:
        key = body.request_id
        location = ('/api/v1/host/turns/' if request.url.path.startswith('/api/v1/host/') else '/api/v1/md/turns/') + key
        namespace = 'chat' if chat else 'md'
        excluded = {'request_id'} if body.host else {'request_id', 'host'}
        if not body.team:
            excluded.add('team')
        elif chat or 'pairing_id' not in state.keys() or not request.url.path.startswith('/api/v1/host/'):
            raise HTTPException(403, {'code': 'independent_pairing_required'})
        if not body.coding:
            excluded.add('coding')
        elif chat or 'pairing_id' not in state.keys() or not request.url.path.startswith('/api/v1/host/'):
            raise HTTPException(403, {'code': 'independent_pairing_required'})
        if body.dispatch == 'explicit':
            excluded.add('dispatch')
        if not body.request_access:
            excluded.add('request_access')
        elif not body.inline_review or not body.proposals:
            raise HTTPException(422,{'code':'inline_review_required'})
        if not body.media_tools:
            excluded.add('media_tools')
        elif (not body.proposals or body.dispatch != 'auto'
              or len(set(body.media_tools)) != len(body.media_tools)
              or ('tools' in body.model_fields_set and not body.tools)):
            raise HTTPException(422, {'code': 'invalid_proposal_scope'})
        if not body.bili_proposal:
            excluded.add('bili_proposal')
        elif not body.proposals or body.dispatch != 'auto':
            raise HTTPException(422,{'code':'invalid_proposal_scope'})
        if not body.proposals:
            excluded.add('proposals')
        elif chat or 'pairing_id' not in state.keys() or body.host or body.context:
            raise HTTPException(422,{'code':'invalid_proposal_scope'})
        if not body.history_budget:
            excluded.add('history_budget')
        if not body.history_rounds:
            excluded.add('history_rounds')
        if not body.login_id:
            excluded.add('login_id')
        elif not body.inline_review:
            raise HTTPException(422,{'code':'inline_review_required'})
        if not body.inline_review:
            excluded.add('inline_review')
        if not body.review_surface:
            if body.inline_review:
                raise HTTPException(422,{'code':'chat_review_required'})
            excluded.add('review_surface')
        elif chat or 'pairing_id' not in state.keys() or not service.native_reviews:
            raise HTTPException(403,{'code':'chat_review_unavailable'})
        if not body.owner_window:
            excluded.add('owner_window')
        fingerprint = digest([namespace, body.model_dump(exclude=excluded), chat.model if chat else None])
        # An omitted auto scope is distinguishable from an intentionally empty list.
        omitted = body.dispatch == 'auto' and 'tools' not in body.model_fields_set
        if omitted:
            fingerprint = digest([fingerprint, 'auto-omitted'])
        generation = state['generation']
        conflict(key, generation, fingerprint, location)
        await refresh()
        state = authorize(request)
        snapshot = dict(runtime('agent'))
        route = describe(state, snapshot)
        if body.route_id != route['route_id']:
            raise HTTPException(409, {'code': 'route_changed'})
        if not set(body.media_tools).issubset(route.get('dispatch', {}).get('media_tools', ())):
            raise HTTPException(422, {'code': 'unavailable_media_tool'})
        allowed = set(route['tools'])
        selected = list(body.tools)
        policy = None
        if not chat and 'pairing_id' in state.keys():
            def authorized():
                now = pairings.find(state['pairing_id'])
                if not now or now['generation'] != generation or now['revision'] != state['revision']:
                    return False
                latest = runtime('agent')
                return all(latest.get(k) == snapshot.get(k) for k in (
                    'provider', 'model', 'base_url', 'mode', 'offline', 'routing', 'review'))
            popup = None
            if service.native_reviews and (body.review_surface or body.dispatch == 'auto' or any(hub_review(n) for n in selected)):
                popup = await service.native_reviews.bind(request, body.owner_window, state, authorized)
            if body.review_surface:
                if not body.owner_window or not popup or not popup.live():
                    raise host_conflict('chat_review_window_unavailable')
                popup.chat = True
            auto = body.dispatch == 'auto'
            grants = set(json.loads(state['tools']))
            if body.coding and body.coding.mode == 'project':
                if not {'run_host_code', 'list_folder', 'read_file'} <= (allowed & grants):
                    raise HTTPException(403, {'code': 'project_grants_required'})
            notice, direct = None, ''
            if auto:
                dispatch = route['dispatch']
                allowed = set(dispatch['auto_tools'])
                # Do not infer an action from a document, host operation or earlier conversation.
                intent = None if body.context or body.host else common.intent(body.messages[-1].content)
                if (body.bili_proposal and dispatch.get('bili_proposal') == 1 and omitted
                        and (common.official_account(body.messages[-1].content) or common.video_query(body.messages[-1].content))):
                    # A native proposal has no web-search or browser permission requirement.
                    intent = None
                if intent and intent.app and (
                        ('request_radio' in body.media_tools and re.search(r'电台|電台|播客', intent.app))
                        or ('request_bili_live' in body.media_tools and '直播' in intent.app)):
                    # Do not preempt the model with a desktop launch for a media title.
                    intent = None
                if omitted and dispatch['common_defaults'] and intent:
                    selected = [name for name in dispatch['common_tools'] if name in intent.needs]
                if intent and (omitted or selected) and not any(
                        name.startswith(('mcp_', 'ext_')) for name in selected):
                    notice = common.check(intent, grants, allowed, selected, body.lang)
                    if (not notice and intent.app and 'launch_app' in selected
                            and (popup or omitted or len(selected) > 1 or '桌面' in body.messages[-1].content)):
                        direct = intent.app
                    elif (notice and popup and omitted and intent.app and notice.reason in
                          ('permission_required', 'not_selected') and popup.live()):
                        # Do not widen the client's tool list. The only proposed action
                        # below is a direct launch behind a separate owner decision.
                        popup.provisional = True
                        direct = intent.app
            elif (popup and not body.host and not body.context and 'launch_app' in selected
                  and set(selected) <= {'launch_app', 'search_apps'}):
                intent = common.intent(body.messages[-1].content)
                if intent:
                    direct = intent.app
            if body.request_access and notice and notice.reason in ('permission_required','not_selected') and not direct:
                # A negotiated native card can ask during the turn; don't stop at a settings hint.
                notice=None
            # Privileged actions only receive the latest instruction. An ordinary
            # follow-up should not lose its history because launch_app was offered.
            if (body.history_rounds and len(body.messages)>1 and auto and not body.host
                    and not body.context and not intent and not direct and not notice):
                selected=[name for name in selected if not hub_review(name)]
            policy = AppPolicy(state['client_id'], state['pairing_id'], auto, frozenset(selected),
                               SETUP_GRANT in grants, authorized, notice, direct, popup,
                               proposals=body.proposals and route['dispatch'].get('proposals')==1,
                               bili_proposal=body.bili_proposal,
                               media_tools=tuple(body.media_tools),
                               request_access=body.request_access, granted=frozenset(grants), coding=body.coding, team=body.team,
                               coding_owner=digest([state['pairing_id'], generation, body.space_id, body.session_id]))
        elif body.dispatch != 'explicit':
            raise HTTPException(403, {'code': 'independent_pairing_required'})
        if not set(selected) <= allowed:
            raise HTTPException(403, '工具未授权或与当前模型不兼容')
        negotiations = namespace_for(state)
        agreement = negotiations.require(body, generation)
        if agreement and agreement.offer.ai_tools and (
                body.dispatch != 'explicit' or 'tools' not in body.model_fields_set or body.tools
                or body.context or len(body.messages) != 1 or body.messages[0].role != 'user'
                or host_tools.reason('app.actions.invoke', snapshot)):
            raise HTTPException(403, {'code': 'ai_catalog_scope'})
        if agreement and agreement.offer.studio_markdown:
            offer = agreement.offer
            if ('pairing_id' not in state.keys() or state['client_id'] != 'castorice-md'
                    or not host_tools.studio_allowed(offer, snapshot)
                    or tuple(offer.capabilities) != tuple(agreement.accepted)
                    or (offer.studio_markdown == 'comments' and 'host_app_actions_invoke' not in json.loads(state['tools']))
                    or body.dispatch != 'explicit' or 'tools' not in body.model_fields_set or body.tools
                    or body.context or body.history_budget or body.history_rounds or body.coding or body.team
                    or len(body.messages) != 1 or body.messages[0].role != 'user'):
                raise HTTPException(403, {'code': 'studio_document_scope'})
        if agreement and not agreement.offer.studio_markdown and agreement.offer.setting_once is not None and (
                body.dispatch != 'explicit' or 'tools' not in body.model_fields_set or body.tools
                or body.context or len(body.messages) != 1 or body.messages[0].role != 'user'
                or host_tools.reason(agreement.accepted[0], snapshot)):
            raise HTTPException(403, {'code': 'setting_once_scope'})
        if agreement and chat:
            raise HTTPException(403, 'Host tools require a paired turn')
        def current():
            state_now = pairings.find(state['pairing_id']) if 'pairing_id' in state.keys() else link()
            return bool(state_now and state_now['generation'] == generation
                        and describe(state_now)['route_id'] == body.route_id)
        channel = Channel(agreement, current) if agreement else None
        identity = [generation, namespace, body.space_id, body.session_id, body.route_id]
        if agreement:
            identity.extend([agreement.offer.client_id, agreement.offer.instance_id])
            if agreement.offer.setting_once is not None or agreement.offer.ai_tools is not None or agreement.offer.studio_markdown:
                # Keep cached session state out of temporary, single-message writes.
                identity.append(agreement.binding.agreement_id)
        session = 'md_' + digest(identity)
        req = TurnRequest(messages=[m.model_dump() for m in body.messages], tools=selected,
                          conversation_id=session, thinking=body.thinking, lang=body.lang)
        turn, prompt, files, model = await prepare(req, sources=tuple(c.source() for c in body.context),
                                                   allowed=allowed, route_snapshot=snapshot, compatibility=chat is not None,
                                                   channel=channel, app_policy=policy)
        # Loading a provider may have yielded to another start, a settings update or revocation.
        if describe(authorize(request))['route_id'] != body.route_id:
            raise HTTPException(409, {'code': 'route_changed'})
        conflict(key, generation, fingerprint, location)
        negotiations.require(body, generation)
        if any(job.turn.conversation_id == session for job in active.values()):
            raise HTTPException(409, {'code': 'session_busy'})
        try:
            record = log.start_turn(conversation_id=session, message_id=turn.message_id, prompt=prompt,
                                    files=files, model=model, md_receipt=(key, generation, fingerprint))
        except sqlite3.IntegrityError:
            conflict(key, generation, fingerprint, location)
            raise
        if policy and policy.notice and policy.notice.reason == 'permission_required' and not turn.direct_launch:
            suggestions[policy.pairing_id] = dict(generation=generation, revision=state['revision'],
                                                   tools=policy.notice.tools, until=time.monotonic() + 300)
        if agreement:
            negotiations.offers.pop(agreement.binding.agreement_id, None)
        job = active[key] = Running(turn, record, run_events(turn, record, external=True), generation,
                                    Timeline(key, turn.message_id), channel, policy)
        headers = {**HEADERS, 'X-Request-Id': key, 'Location': location}

        remembered_tools=set()
        async def finish() -> None:
            try:
                await job.close()
            finally:
                job.timeline.finish()
                active.pop(key, None)
                if remembered_tools and policy and policy.current():
                    from .pairing import Update
                    names=sorted(set(json.loads(state['tools']))|remembered_tools)
                    if len(names)<=64:
                        try:
                            validate_app(names)
                            pairings.change(policy.pairing_id,Update(revision=state['revision'],tools=names),invalidate)
                        except HTTPException:
                            # A newer owner decision takes precedence. Never retry with a new revision.
                            pass

        async def prompt_owner(event):
            # Web review and native dialog race for the same single-use approval.
            aid = event.approval_id
            try:
                slot = job.cards.get(aid)
                if slot:
                    choice = await policy.popup.chat_choice(slot)
                    if slot.failure:
                        job.card_errors.add(event.step_id)
                else:
                    choice = await policy.popup.ask(event)
                if not choice or active.get(key) is not job or job.reviews.get(aid) is not event:
                    return
                if not policy.current():
                    job.turn.cancel()
                    return
                mode, index = choice
                login_grant = mode=='session' and slot and slot.session_key and event.tool in ('cloud_inference','cloud_tool')
                grant_name = slot.tool_grant if mode=='always' and slot and event.tool=='app_permission' else ''
                approved = mode=='once' or bool(login_grant) or bool(grant_name) or (mode=='always' and event.tool=='launch_app')
                if approved and event.tool == 'launch_app':
                    policy.popup.native_approved = True
                answer = job.turn.decide(aid, approved, scope='always' if mode == 'always' and event.tool=='launch_app' else None,
                                         target_index=index)
                if answer is not None:
                    if grant_name:
                        remembered_tools.add(grant_name)
                    if login_grant:
                        cache=policy.popup.manager.cloud_sessions
                        if len(cache)>=128:
                            cache.pop(next(iter(cache)))
                        cache[slot.session_key]=True
                    job.reviews.pop(aid, None)
                    log.approval_decided(job.turn.message_id, aid, approved)
            except Exception:
                if job.reviews.get(aid) is event:
                    job.turn.decide(aid, False)
                    job.reviews.pop(aid, None)
            finally:
                job.drop_card(aid)
                job.dialogs.pop(aid, None)

        async def stream() -> AsyncIterator[str]:
            async for event in job.events:
                job.timeline.observe(event)
                cloud_card = (event.type=='approval.required' and body.inline_review and
                              event.tool in ('cloud_inference','cloud_export','cloud_tool'))
                if event.type == 'approval.required' and policy and (hub_review(event.tool) or cloud_card):
                    # The application gets progress, never the approval ID or target choices.
                    job.reviews[event.approval_id] = event
                    if policy.popup and policy.popup.chat and (event.tool == 'launch_app' or body.inline_review):
                        if cloud_card:
                            destination = (getattr(job.turn,'_cloud_destination','') if event.tool!='cloud_tool'
                                           else event.arguments_summary.split('\n',1)[0])
                            slot = policy.popup.cloud_card(event,destination)
                            if slot and body.login_id:
                                config=getattr(service,'configuration',None)
                                rev=config.value.get('revision',0) if config else 0
                                scope=policy.popup.cloud_scope(body,job.turn,event,rev)
                                slot.session_key=scope
                                slot.history_rounds=body.history_rounds
                                slot.history_budget=body.history_budget
                                if (scope and scope in policy.popup.manager.cloud_sessions
                                        and policy.current() and policy.popup.live()):
                                    answer=job.turn.decide(event.approval_id,True)
                                    if answer is not None:
                                        job.reviews.pop(event.approval_id,None)
                                        log.approval_decided(job.turn.message_id,event.approval_id,True)
                                        continue
                        elif event.tool=='launch_app':
                            slot = policy.popup.card(event)
                        else:
                            slot = policy.popup.action_card(event)
                            if event.tool=='app_permission':
                                name=job.turn.asking_access.get(event.step_id)
                                if name in job.turn.requestable and name not in policy.granted and not name.startswith('ext_'):
                                    names=sorted(set(policy.granted)|remembered_tools|{name})
                                    if len(names)<=64:
                                        try:
                                            validate_app(names)
                                        except HTTPException:
                                            pass
                                        else:
                                            slot.tool_grant=name
                                            slot.remember=True
                        if not slot:
                            job.card_errors.add(event.step_id)
                            job.turn.decide(event.approval_id, False)
                            job.reviews.pop(event.approval_id,None)
                            continue
                        job.cards[event.approval_id] = slot
                        job.dialogs[event.approval_id] = asyncio.create_task(prompt_owner(event))
                        yield encode_sse(StepProgress(
                            step_id=event.step_id,review_at='hub',review_surface='chat',review_ref=slot.ref,
                            review_height_dip=slot.height,review_kind=event.tool if body.inline_review else None,
                            detail=('请在本条消息中确认发送内容。' if cloud_card else '请在本条消息中确认操作。')
                            if body.lang=='zh-CN' else 'Review this request in the chat.'))
                        continue
                    if policy.popup:
                        job.dialogs[event.approval_id] = asyncio.create_task(prompt_owner(event))
                    if policy.popup and event.tool in ('launch_app','search_apps','open_url','open_folder',
                                                       'close_app','mcp_browser','mcp_displays'):
                        msg = ('请在应用窗口上的 Castorice Hub 弹窗确认操作。' if body.lang=='zh-CN'
                               else 'Review the Castorice Hub dialog over your application.')
                    else:
                        msg = ('请在 Castorice Agent → 应用接入 中确认操作' if body.lang=='zh-CN'
                               else 'Review this action in Castorice Agent → Application access')
                    yield encode_sse(StepProgress(step_id=event.step_id, review_at='hub', detail=msg))
                    continue
                if event.type == 'step.end' and event.step_id in job.card_errors:
                    job.card_errors.discard(event.step_id)
                    yield encode_sse(StepProgress(step_id=event.step_id, detail=(
                        '审批卡未能显示，已拒绝此次操作。请回到聊天中的审批区，检查窗口后重新发起。'
                        if body.lang=='zh-CN' else 'Review card unavailable. Request denied. Return to the chat and retry.')))
                if event.type == 'step.end' and job.reviews:
                    for aid, review in list(job.reviews.items()):
                        if review.step_id == event.step_id:
                            job.reviews.pop(aid, None)
                            job.drop_card(aid)
                            if task := job.dialogs.pop(aid, None):
                                task.cancel()
                if event.type == 'approval.required' and policy:
                    job.client_approvals.add(event.approval_id)
                    if policy.client_id == 'castorice-md' and event.tool in ('web_search', 'web_extract'):
                        job.web_approvals.add(event.approval_id)
                if event.type == 'approval.required' and event.choices and 'session' in event.choices:
                    # Studio cannot grant persistent access to a folder in the parent application.
                    event = event.model_copy(update={'choices': ['session']})
                elif event.type == 'approval.required' and event.choices == ['once']:
                    # Paired v1 clients show "Allow once" for a plain approval (no scope).
                    event = event.model_copy(update={'choices': None})
                yield encode_sse(event)
                if channel and event.type == 'step.progress' and (call := channel.event_for(event.step_id)):
                    yield encode_sse(call)

        if chat is None:
            return ManagedStream(stream(), headers, finish)

        response = ChatResult(chat.model, turn.message_id)
        chunks = response.collect(job.events)
        if chat.stream:
            return ManagedStream(chunks, headers, finish)
        try:
            async for _ in chunks:
                if await request.is_disconnected():
                    raise HTTPException(499, '客户端已断开连接')
            return JSONResponse(response.response(), status_code=502 if response.error else 200, headers=headers)
        finally:
            await finish()

    @router.post('/api/v1/host/turns')
    @router.post('/api/v1/md/turns')
    async def new_turn(request: Request) -> StreamingResponse:
        state = authorize(request)
        body = await read_body(request, MDRequest)
        return await start(request, body, state)

    @router.get('/api/v1/models')
    async def models(request: Request) -> JSONResponse:
        authorize(request)
        return JSONResponse({'object': 'list', 'data': [
            {'id': name, 'object': 'model', 'created': 0, 'owned_by': 'castorice'} for name in MODELS
        ]}, headers=HEADERS)

    @router.post('/api/v1/chat/completions', response_model=None)
    async def chat_completions(request: Request) -> StreamingResponse | JSONResponse:
        authorize(request)
        await refresh()
        state = authorize(request)
        chat = await read_body(request, ChatRequest)
        key = request.headers.get('idempotency-key')
        if key is not None and not re.fullmatch('[a-zA-Z0-9_-]{16,96}', key):
            raise HTTPException(422, 'Idempotency-Key 格式无效')
        route = describe(state)
        turn = chat.as_turn(key or uuid.uuid4().hex, route['route_id'], set(route['compat_tools']))
        return await start(request, turn, state, chat)

    return router
