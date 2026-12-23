"""Per-application service sessions. Leases keep the process alive, never grant tools."""
from __future__ import annotations

import time
import uuid
from typing import Literal

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from .md_protocol import RequestID, StrictBody, read_body

TTL, RENEW, GRACE = 75, 20, 300
PAGES = ('connections', 'models', 'clients', 'mcp', 'team')
PROTOCOL = {'version': 1, 'path': 'service', 'lease_seconds': TTL, 'renew_seconds': RENEW,
            'idle_seconds': GRACE, 'pages': list(PAGES)}


class Acquire(StrictBody):
    instance_id: RequestID


class Handle(Acquire):
    lease_id: RequestID


class Proposal(StrictBody):
    mode: Literal['local', 'offline', 'hybrid', 'modelbest', 'cloud']
    provider: Literal['modelbest', 'dashscope'] | None = None


class Service:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.leases = {}
        self.proposals = {}
        self.native_reviews = None
        self.active = 0
        self.managed = False
        self.draining = False
        self.last_busy = clock()
        self.ui_until = 0
        self.pending = lambda: False
        self.background = lambda: False

    def clean(self):
        now = self.clock()
        for key, (_, until) in list(self.leases.items()):
            if until <= now:
                del self.leases[key]
                self.last_busy = max(self.last_busy, until)
        for key, value in list(self.proposals.items()):
            if value['until'] <= now:
                del self.proposals[key]

    def count(self, generation):
        self.clean()
        return sum(g == generation for g, _ in self.leases)

    def invalidate(self, generation):
        self.leases = {k:v for k,v in self.leases.items() if k[0] != generation}
        self.proposals = {k:v for k,v in self.proposals.items() if v['generation'] != generation}
        self.last_busy = self.clock()

    def status(self):
        self.clean()
        busy = bool(self.leases or self.active or self.pending() or self.background())
        visible = self.ui_until > self.clock()
        if busy or visible:
            self.last_busy = self.clock()
        return dict(managed=self.managed, leases=len(self.leases), in_use=busy, ui_active=visible,
                    draining=self.draining, idle_seconds=max(0, int(self.clock() - self.last_busy)))

    def drain(self, *, idle=False, update=False):
        info = self.status()
        if info['in_use'] or ((idle or update) and (not self.managed or info['ui_active'])):
            return False
        if idle and info['idle_seconds'] < GRACE:
            return False
        self.draining = True
        return True

    def lease(self, generation, body, action):
        self.clean()
        key = generation, body.instance_id
        entry = self.leases.get(key)
        if self.draining:
            raise HTTPException(503, {'code':'hub_stopping'})
        if action != 'acquire' and (not entry or entry[0] != body.lease_id):
            raise HTTPException(409, {'code':'lease_inactive'})
        self.last_busy = self.clock()
        if action == 'release':
            del self.leases[key]
            return {'released': True}
        if not entry and sum(k[0] == generation for k in self.leases) >= 32:
            raise HTTPException(429, {'code':'too_many_instances'})
        lease_id = entry[0] if entry else uuid.uuid4().hex
        self.leases[key] = lease_id, self.clock() + TTL
        return dict(lease_id=lease_id, instance_id=body.instance_id, expires_in=TTL, renew_in=RENEW)

    def mount(self, router, authorize, settings_page, pairings, active, runtime, refresh):
        def pending():
            pairings.clean()
            return bool(active or any(p.status == 'pending' for p in pairings.pending.values()))
        self.pending = pending

        def paired(request):
            state = authorize(request)
            if 'pairing_id' not in state.keys():
                raise HTTPException(403, {'code':'independent_pairing_required'})
            return state

        from .model_config import mount_config
        mount_config(router, self, paired, pairings)

        @router.get('/api/v1/host/service')
        async def info(request: Request):
            paired(request)
            await refresh()
            state = paired(request)
            route = runtime('agent')
            available = (route['provider'] == 'ollama' or bool(route.get('api_key')))
            available = available and route.get('hybrid', {}).get('inference') != 'unavailable'
            reviews = [dict(request_id=key, tool=event.tool, step_id=event.step_id, review_at='hub')
                       for key, job in active.items() if job.generation == state['generation']
                       for event in job.reviews.values()]
            return JSONResponse(dict(version=1, hub_id=pairings.hub_id, client_id=state['client_id'],
                                     config_glass=True, configuration_version=1 if getattr(self,'configuration',None) else 0,
                                     managed=self.managed, configured=available, provider=route['provider'],
                                     model=route['model'], mode='hybrid' if route.get('hybrid') else route.get('mode'),
                                     offline=bool(route.get('offline')), reviews=reviews,
                                     pages={k:'#settings/'+k for k in PAGES}),
                                headers={'Cache-Control':'no-store'})

        @router.post('/api/v1/host/service/leases/{action}')
        async def manage(action: Literal['acquire','renew','release'], request: Request):
            paired(request)
            body = await read_body(request, Acquire if action == 'acquire' else Handle)
            return self.lease(paired(request)['generation'], body, action)

        @router.post('/api/v1/host/service/setup')
        async def propose(request: Request):
            paired(request)
            proposal = await read_body(request, Proposal)
            state = paired(request)
            if (proposal.mode == 'hybrid') != (proposal.provider is not None):
                raise HTTPException(422, 'Choose a provider for hybrid mode only')
            self.clean()
            for key, existing in list(self.proposals.items()):
                if existing['generation'] == state['generation']:
                    del self.proposals[key]
            key = uuid.uuid4().hex
            self.proposals[key] = dict(generation=state['generation'], until=self.clock()+180,
                                       client_id=state['client_id'], proposal=proposal.model_dump())
            return dict(page='#settings/models/'+key, expires_in=180, applied=False)

        @router.get('/api/settings/setup/{key}')
        async def preview(key: str, request: Request):
            settings_page(request)
            self.clean()
            record = self.proposals.get(key)
            if not record:
                raise HTTPException(410, '设置建议已过期，请重新发起')
            return JSONResponse({'client_id': record['client_id'], 'proposal':record['proposal']},
                                headers={'Cache-Control':'no-store'})

        @router.post('/api/settings/presence')
        async def presence(request: Request):
            settings_page(request)
            self.ui_until = self.clock()+TTL
            return {'managed':self.managed}


class Activity:
    """Track the full ASGI lifetime including streamed replies and slow approvals."""
    def __init__(self, app, service):
        self.app = app
        self.service = service

    async def __call__(self, scope, receive, send):
        track = (scope['type'] == 'http' and scope['method'] not in ('GET','HEAD','OPTIONS')
                 and scope['path'].startswith('/api/'))
        if not track:
            return await self.app(scope, receive, send)
        if self.service.draining:
            return await JSONResponse({'detail':'Hub stopping'}, status_code=503)(scope, receive, send)
        self.service.active += 1
        try:
            await self.app(scope, receive, send)
        finally:
            self.service.active -= 1
            self.service.last_busy = self.service.clock()
