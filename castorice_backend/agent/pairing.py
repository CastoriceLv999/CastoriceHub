"""Loopback pairing for native clients. Only the local settings UI resolves pending requests."""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import time
import uuid
from collections import deque
from dataclasses import dataclass
from typing import Annotated

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import Field

from .md_protocol import Digest, Identifier, StrictBody, read_body

TTL = 180
POLL_SECONDS = 2
LIMIT = 8
ID = Annotated[str, Field(pattern=r'^[a-f0-9]{32}$')]
ClientID = Annotated[str, Field(pattern=r'^[a-z][a-z0-9_.-]{1,63}$')]
TOKEN = re.compile(r'cst1\.([0-9a-f]{32})\.([A-Za-z0-9_-]{43})')


class Start(StrictBody):
    hub_id: ID
    client_id: ClientID
    verifier: Digest
    tools: list[Identifier] = Field(default_factory=list, max_length=32)


class Poll(StrictBody):
    pairing_id: ID
    ticket: Annotated[str, Field(pattern=r'^[a-zA-Z0-9_-]{43}$')]


class Proof(StrictBody):
    pairing_id: ID
    nonce: Digest


class Review(StrictBody):
    code: Annotated[str, Field(pattern=r'^[0-9]{6}$')]
    approve: bool
    tools: list[Identifier] = Field(default_factory=list, max_length=32)


class Update(StrictBody):
    revision: int = Field(ge=1)
    tools: list[Identifier] = Field(max_length=32)


class Revoke(StrictBody):
    revision: int = Field(ge=1)


@dataclass
class Pending:
    start: Start
    ticket: str
    code: str
    expires: float
    status: str = 'pending'
    polled: float = 0


def _error(status, code):
    return HTTPException(status, {'code': code})


def _response(**data):
    return JSONResponse(data, headers={'Cache-Control': 'no-store'})


class Pairings:
    def __init__(self, db):
        self.db = db
        self.hub_id = db.query('SELECT hub_id FROM hub_identity')[0]['hub_id']
        self.pending: dict[str, Pending] = {}
        self.starts = deque()

    def find(self, key):
        rows = self.db.query('SELECT * FROM host_links WHERE pairing_id=?', (key,))
        return rows[0] if rows else None

    def authenticate(self, token):
        match = TOKEN.fullmatch(token)
        if not match:
            return None
        state = self.find(match[1])
        if state and hmac.compare_digest(state['verifier'], hashlib.sha256(match[2].encode()).hexdigest()):
            return state
        return None

    def clean(self):
        now = time.monotonic()
        for key, pending in list(self.pending.items()):
            if now >= pending.expires:
                self.pending.pop(key)
        while self.starts and self.starts[0] <= now - 60:
            self.starts.popleft()

    def begin(self, body):
        self.clean()
        if body.hub_id != self.hub_id:
            raise _error(409, 'hub_changed')
        if len(self.pending) >= LIMIT or len(self.starts) >= 12:
            raise _error(429, 'pairing_busy')
        if any(p.status == 'pending' and p.start.client_id == body.client_id for p in self.pending.values()):
            raise _error(409, 'pairing_pending')
        if self.db.query('SELECT 1 FROM host_links WHERE client_id=? OR verifier=?', (body.client_id, body.verifier)):
            raise _error(409, 'already_paired')
        code = f'{secrets.randbelow(1000000):06d}'
        while any(p.code == code for p in self.pending.values()):
            code = f'{secrets.randbelow(1000000):06d}'
        ticket = secrets.token_urlsafe(32)
        key = uuid.uuid4().hex
        self.starts.append(time.monotonic())
        self.pending[key] = Pending(body, ticket, code, time.monotonic() + TTL)
        return _response(pairing_id=key, code=code, ticket=ticket, expires_in=TTL, interval=POLL_SECONDS)

    def poll(self, body):
        self.clean()
        p = self.pending.get(body.pairing_id)
        if not p or not hmac.compare_digest(p.ticket, body.ticket):
            raise _error(410, 'pairing_expired')
        now = time.monotonic()
        if p.status == 'pending' and p.polled and now - p.polled < POLL_SECONDS:
            raise HTTPException(429, {'code': 'slow_down'}, headers={'Retry-After': str(POLL_SECONDS)})
        p.polled = now
        return _response(status=p.status, interval=POLL_SECONDS)

    def decide(self, key, body):
        self.clean()
        pending = self.pending.get(key)
        if not pending or pending.status != 'pending':
            raise _error(409, 'pairing_inactive')
        if not hmac.compare_digest(body.code, pending.code):
            raise _error(409, 'code_changed')
        if not set(body.tools) <= set(pending.start.tools):
            raise _error(403, 'unrequested_permission')
        if body.approve:
            with self.db.transaction() as conn:
                if conn.execute('SELECT 1 FROM host_links WHERE client_id=? OR verifier=?',
                                (pending.start.client_id, pending.start.verifier)).fetchone():
                    raise _error(409, 'already_paired')
                conn.execute('INSERT INTO host_links VALUES (?,?,?,?,?,?,?)',
                             (key, pending.start.client_id, pending.start.verifier, uuid.uuid4().hex, 1,
                              json.dumps(sorted(body.tools)), time.time()))
        pending.status = 'approved' if body.approve else 'denied'
        pending.expires = time.monotonic() + 60
        return _response(status=pending.status)

    def overview(self, count):
        self.clean()
        requests = [dict(pairing_id=key, client_id=p.start.client_id, code=p.code, tools=p.start.tools,
                         expires_in=max(0, int(p.expires - time.monotonic())))
                    for key, p in self.pending.items() if p.status == 'pending']
        links = self.db.query('SELECT l.pairing_id, l.client_id, l.revision, l.tools, l.created_at, l.generation, '
                              'MAX(r.created_at) AS last_request, COUNT(r.request_id) AS requests '
                              'FROM host_links l LEFT JOIN md_requests r ON r.generation=l.generation '
                              'GROUP BY l.pairing_id ORDER BY l.created_at DESC')
        return _response(hub_id=self.hub_id, pending=requests,
                         clients=[dict({k:row[k] for k in row.keys() if k != 'generation'},
                                       tools=json.loads(row['tools']), instances=count(row['generation'])) for row in links])

    def change(self, key, body, invalidate):
        with self.db.transaction() as conn:
            state = conn.execute('SELECT * FROM host_links WHERE pairing_id=?', (key,)).fetchone()
            if not state or state['revision'] != body.revision:
                raise _error(409, 'pairing_changed')
            if isinstance(body, Revoke):
                conn.execute('DELETE FROM host_links WHERE pairing_id=?', (key,))
                self.pending.pop(key, None)
            else:
                conn.execute('UPDATE host_links SET revision=revision+1, tools=? WHERE pairing_id=?',
                             (json.dumps(sorted(body.tools)), key))
        invalidate(state['generation'])
        return _response(ok=True)

    def mount(self, router, local_only, settings_page, check_tools, invalidate, review_count, count_instances):
        def native(request):
            local_only(request)
            if any(k in request.headers for k in ('origin', 'authorization', 'cookie', 'sec-fetch-site')):
                raise HTTPException(403, '仅允许本机原生客户端配对')

        @router.get('/api/v1/host/discovery')
        async def discover(request: Request):
            native(request)
            return _response(service='castorice-agent', hub_id=self.hub_id, pairing_version=1, protocol=1)

        @router.post('/api/v1/host/pairings/start')
        async def begin(request: Request):
            native(request)
            body = await read_body(request, Start)
            check_tools(body.tools)
            return self.begin(body)

        @router.post('/api/v1/host/pairings/status')
        async def poll(request: Request):
            native(request)
            return self.poll(await read_body(request, Poll))

        @router.post('/api/v1/host/pairings/proof')
        async def proof(request: Request):
            native(request)
            body = await read_body(request, Proof)
            state = self.find(body.pairing_id)
            if not state:
                raise _error(401, 'not_paired')
            message = f'castorice-hub-v1:{self.hub_id}:{body.pairing_id}:{body.nonce}'
            return _response(proof=hmac.digest(bytes.fromhex(state['verifier']), message.encode(), 'sha256').hex())

        @router.get('/api/settings/clients/count')
        async def count(request: Request):
            settings_page(request)
            self.clean()
            return _response(pending=sum(p.status == 'pending' for p in self.pending.values()), reviews=review_count())

        @router.get('/api/settings/clients')
        async def clients(request: Request):
            settings_page(request)
            return self.overview(count_instances)

        @router.post('/api/settings/clients/{key}/review')
        async def review(key: str, request: Request):
            settings_page(request)
            body = await read_body(request, Review)
            check_tools(body.tools)
            return self.decide(key, body)

        @router.put('/api/settings/clients/{key}')
        async def edit(key: str, request: Request):
            settings_page(request)
            body = await read_body(request, Update)
            check_tools(body.tools)
            return self.change(key, body, invalidate)

        @router.post('/api/settings/clients/{key}/revoke')
        async def revoke(key: str, request: Request):
            settings_page(request)
            return self.change(key, await read_body(request, Revoke), invalidate)
