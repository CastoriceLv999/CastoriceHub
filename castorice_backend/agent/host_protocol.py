"""Paired client capability negotiation. A declaration never supplies a handler or grants permission."""
from __future__ import annotations

import asyncio
import hashlib
import secrets
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Callable, Literal

from fastapi import HTTPException
from pydantic import Field, StrictFloat, StrictInt, model_validator

from .video_session import Player
from .md_protocol import Binding, Digest, Identifier, RequestID, StrictBody, digest
from .tools import ToolDeclined, ToolError
from .text import text

VERSION = 1
TTL = 180
MAX_OFFERS = 128
TIMEOUT = 90
MAX_CALLS = 12


class SettingOnce(StrictBody):
    key: Identifier
    value: StrictFloat | StrictInt | None = Field(default=None, allow_inf_nan=False)


class ToolEntry(StrictBody):
    name: Identifier
    description: str = Field(min_length=1, max_length=480)
    parameters: dict = Field(max_length=12)


class ToolCatalog(StrictBody):
    version: Literal[2]
    refs: list[Digest] = Field(min_length=1, max_length=6)
    entries: dict[Digest, str] = Field(max_length=6)

    @model_validator(mode='after')
    def check_entries(self):
        keys = set(self.refs)
        if len(keys) != len(self.refs) or not self.entries.keys() <= keys:
            raise ValueError('invalid catalog delta')
        if sum(len(v.encode()) for v in self.entries.values()) > 16000:
            raise ValueError('catalog too large')
        for key, raw in self.entries.items():
            if hashlib.sha256(raw.encode()).hexdigest() != key:
                raise ValueError('catalog digest mismatch')
            entry = ToolEntry.model_validate_json(raw)
            if (not entry.name.startswith('ext_') or entry.parameters.get('type') != 'object'
                    or entry.parameters.get('additionalProperties') is not False):
                raise ValueError('expected a closed extension schema')
        return self


class Offer(StrictBody):
    studio_markdown: Literal['setting', 'comments'] | None = None
    ai_tools: ToolCatalog | None = None
    setting_once: SettingOnce | None = None
    versions: list[int] = Field(min_length=1, max_length=8)
    client_id: Identifier
    instance_id: RequestID
    scope_id: Identifier
    revision: int = Field(ge=0, le=2**53 - 1)
    request_id: RequestID
    route_id: Digest
    space_id: Identifier
    session_id: Identifier
    capabilities: list[Identifier] = Field(max_length=32)
    browser: Literal['none', 'visible', 'background'] = 'none'
    player: Player | None = None

    @model_validator(mode='after')
    def unique(self):
        if self.studio_markdown:
            is_setting = self.studio_markdown == 'setting'
            if (self.client_id != 'castorice-md' or self.ai_tools or self.player or self.revision
                    or self.browser != 'none' or is_setting != (self.setting_once is not None)
                    or self.capabilities != ['app.settings.set' if is_setting else 'app.actions.invoke']):
                raise ValueError('Studio requires a dedicated single-operation request')
        if self.ai_tools and (self.setting_once or self.player or self.revision or self.browser != 'none'
                              or self.capabilities != ['app.actions.list', 'app.actions.invoke']):
            raise ValueError('mixed dynamic tool scope')
        if self.setting_once is not None:
            proposal = self.setting_once
            reset = self.capabilities == ['app.settings.reset']
            if (self.client_id != 'castorice-md' or self.browser != 'none' or self.player or self.revision
                    or (reset and (proposal.key != 'ambient-theme' or 'value' in proposal.model_fields_set))
                    or (not reset and (self.capabilities != ['app.settings.set'] or proposal.value is None
                                        or (proposal.key == 'ambient-theme' and proposal.value == 0)))):
                raise ValueError('Expected exactly one Studio setting proposal')
        if len(set(self.capabilities)) != len(self.capabilities) or len(set(self.versions)) != len(self.versions):
            raise ValueError('Duplicate entries')
        return self


class Receipt(Binding):
    permit: RequestID
    status: Literal['completed', 'declined', 'unavailable', 'failed', 'unknown']
    output: dict = Field(default_factory=dict, max_length=12)


class HostCall(StrictBody):
    type: Literal['host.call'] = 'host.call'
    version: Literal[1] = VERSION
    request_id: RequestID
    step_id: str
    call_id: RequestID
    capability: Identifier
    binding: Binding
    timeout_seconds: int


def conflict(code):
    return HTTPException(409, {'code': code})


@dataclass(frozen=True)
class Agreement:
    offer: Offer
    binding: Binding
    generation: str
    accepted: tuple[str, ...]
    expires: float


class Negotiations:
    """Single-worker, bounded, short-lived agreements. Durable request receipts stay in md_requests."""
    def __init__(self):
        self.offers = OrderedDict()
        self.receipts = OrderedDict()
        self.catalogs = OrderedDict()

    def clear(self):
        self.offers.clear()
        self.receipts.clear()
        self.catalogs.clear()

    def issue(self, offer, generation, accepted):
        if VERSION not in offer.versions:
            raise conflict('unsupported_host_version')
        binding = Binding(agreement_id=uuid.uuid4().hex, instance_id=offer.instance_id,
                          scope_id=offer.scope_id, revision=offer.revision)
        now = time.monotonic()
        if offer.ai_tools is not None:
            if list(accepted) != offer.capabilities:
                raise HTTPException(403, {'code': 'ai_catalog_not_granted'})
            # Per pairing, process, route, space and session. Each agreement
            # gets its own complete snapshot even when the cache is evicted.
            scope = (generation, offer.client_id, offer.instance_id, offer.route_id,
                     offer.space_id, offer.session_id)
            catalog = offer.ai_tools
            expiry, cached = self.catalogs.get(scope, (0, {}))
            available = {**(cached if expiry > now else {}), **catalog.entries}
            if any(key not in available for key in catalog.refs):
                raise conflict('ai_catalog_miss')
            entries = {key: available[key] for key in catalog.refs}
            if (sum(len(v.encode()) for v in entries.values()) > 16000 or
                    len({ToolEntry.model_validate_json(v).name for v in entries.values()}) != len(entries)):
                raise conflict('invalid_catalog')
            offer = offer.model_copy(update={'ai_tools': catalog.model_copy(update={'entries': entries})})
            self.catalogs[scope] = (now + TTL, entries)
            self.catalogs.move_to_end(scope)
            while len(self.catalogs) > 16:
                self.catalogs.popitem(last=False)
        for key, old in list(self.offers.items()):
            if old.expires <= now or old.offer.request_id == offer.request_id:
                self.offers.pop(key)
        while len(self.offers) >= MAX_OFFERS:
            self.offers.popitem(last=False)
        agreement = Agreement(offer, binding, generation, tuple(accepted), now + TTL)
        self.offers[binding.agreement_id] = agreement
        return agreement

    def require(self, request, generation):
        if not request.host:
            return None
        agreement = self.offers.get(request.host.agreement_id)
        if (not agreement or agreement.expires <= time.monotonic() or agreement.generation != generation
                or request.host != agreement.binding or not agreement.accepted
                or any(getattr(request, k) != getattr(agreement.offer, k)
                       for k in ('space_id', 'session_id', 'route_id', 'request_id'))):
            raise conflict('host_agreement_changed')
        return agreement

    def acknowledged(self, request_id, call_id, receipt):
        old = self.receipts.get((request_id, call_id))
        if not old or old[0] < time.monotonic():
            return False
        if old[1] != digest(receipt.model_dump()):
            raise conflict('host_result_conflict')
        return True

    def remember(self, request_id, call_id, receipt):
        while len(self.receipts) >= MAX_OFFERS * 4:
            self.receipts.popitem(last=False)
        self.receipts[(request_id, call_id)] = (time.monotonic() + TTL, digest(receipt.model_dump()))


@dataclass
class Pending:
    event: HostCall
    args: dict
    validator: Callable
    future: asyncio.Future
    expires: float
    sent: bool = False
    permit: str = ''


@dataclass
class Channel:
    agreement: Agreement
    current: Callable[[], bool]
    timeout: float = TIMEOUT
    question: str = ''
    pending: Pending | None = None
    closed: bool = False
    stopped: bool = False
    seen: set = field(default_factory=set)
    urls: set = field(default_factory=set)
    links: dict = field(default_factory=dict)

    def close(self):
        self.closed = True
        if self.pending and not self.pending.future.done():
            self.pending.future.cancel()

    def check(self, call_id, body):
        item = self.pending
        if (self.closed or not self.current() or not item or not item.sent or item.future.done()
                or item.expires <= time.monotonic() or item.event.call_id != call_id
                or any(getattr(body, k) != v for k, v in self.agreement.binding.model_dump().items())):
            raise conflict('host_call_inactive')
        return item

    def event_for(self, step_id):
        item = self.pending
        if (item and not item.sent and not item.future.done() and item.expires > time.monotonic()
                and item.event.step_id == step_id and not self.closed and self.current()):
            item.sent = True
            return item.event
        return None

    def claim(self, call_id, body):
        item = self.check(call_id, body)
        if item.permit:
            raise conflict('host_already_claimed')
        item.permit = secrets.token_urlsafe(24)
        return {'permit': item.permit, 'capability': item.event.capability,
                'arguments': item.args, 'browser': self.agreement.offer.browser}

    def finish(self, call_id, body):
        item = self.check(call_id, body)
        if not item.permit or not secrets.compare_digest(item.permit, body.permit):
            raise conflict('host_permit_invalid')
        try:
            if body.status != 'completed' and body.output:
                raise ValueError
            result = item.validator(body.output) if body.status == 'completed' else None
        except (ValueError, TypeError):
            raise HTTPException(422, {'code': 'host_output_invalid'}) from None
        item.future.set_result((body.status, result))

    async def invoke(self, context, capability, args, validator, preview):
        if self.stopped or self.closed or not self.current() or capability not in self.agreement.accepted:
            raise ToolDeclined()
        if self.agreement.offer.studio_markdown and self.seen:
            raise ToolDeclined()
        proposal = self.agreement.offer.setting_once
        if proposal is not None and (self.seen or self.agreement.accepted != (capability,)
                                     or args != proposal.model_dump(exclude_none=True)):
            self.stopped = True
            raise ToolDeclined()
        # Host calls run sequentially. Never dispatch the same operation twice, even after uncertain delivery.
        signature = digest([capability, args])
        if self.pending or signature in self.seen or len(self.seen) >= MAX_CALLS:
            raise ToolError(text(context.lang, 'host.repeat'))
        self.seen.add(signature)
        try:
            await context.approve(preview, choices=('once',))
        except ToolDeclined:
            self.stopped = True
            raise
        if self.closed or not self.current():
            self.stopped = True
            raise ToolError(text(context.lang, 'host.changed'))
        event = HostCall(request_id=self.agreement.offer.request_id, call_id=uuid.uuid4().hex,
                         step_id=context.call_id, capability=capability, binding=self.agreement.binding,
                         timeout_seconds=max(1, int(self.timeout)))
        item = self.pending = Pending(event, args, validator, asyncio.get_running_loop().create_future(),
                                      time.monotonic() + self.timeout)
        try:
            await context.progress(detail=text(context.lang, 'host.wait'))
            async with asyncio.timeout(self.timeout):
                status, result = await item.future
            if not self.current() or self.closed:
                raise ToolError(text(context.lang, 'host.changed'))
            if status == 'declined':
                raise ToolDeclined()
            if status != 'completed':
                raise ToolError(text(context.lang, 'host.' + status))
            return event.call_id, result
        except TimeoutError:
            self.stopped = True
            raise ToolError(text(context.lang, 'host.unknown' if item.permit else 'host.unavailable')) from None
        except (ToolError, ToolDeclined, asyncio.CancelledError):
            self.stopped = True
            raise
        finally:
            self.pending = None
            if not item.future.done():
                item.future.cancel()
