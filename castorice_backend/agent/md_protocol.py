"""Wire format for Castorice Studio. The caller supplies data, never tool definitions or a model URL."""
from __future__ import annotations

import hashlib
import json
from typing import Annotated, Any, Literal, Self

from fastapi import HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from .tools import Source
from .coding import CodingRequest
from .team_request import TeamOptions

MAX_BODY = 2 * 1024 * 1024
MAX_TEXT = 128_000
MAX_CONTEXTS = 32
MAX_MESSAGES = 100
Identifier = Annotated[str, Field(pattern=r'^[A-Za-z0-9_.-]{1,96}$')]
RequestID = Annotated[str, Field(pattern=r'^[A-Za-z0-9_-]{16,96}$')]
Digest = Annotated[str, Field(pattern=r'^[0-9a-f]{64}$')]


def client_label(client_id: str) -> str:
    """Display only. Authentication and tool policy use the exact paired ID."""
    return "Castorice Studio" if client_id == "castorice-md" else client_id


def digest(value: Any) -> str:
    wire = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(wire.encode()).hexdigest()


async def read_body[T: BaseModel](request: Request, schema: type[T]) -> T:
    """Authenticate before parsing. Avoid echoing note contents in validation errors."""
    if request.headers.get('content-type', '').split(';')[0].strip().lower() != 'application/json':
        raise HTTPException(415, '请使用 application/json')
    data = bytearray()
    async for part in request.stream():
        if len(data) + len(part) > MAX_BODY:
            raise HTTPException(413, '请求超过 2 MiB，请缩短历史或摘录')
        data.extend(part)
    try:
        return schema.model_validate_json(data, strict=True)
    except ValidationError as exc:
        issue = exc.errors(include_input=False, include_context=False, include_url=False)[0]
        path = '.'.join(map(str, issue['loc'])) if issue['type'] != 'extra_forbidden' else ''
        raise HTTPException(422, {'code': 'invalid_request', 'field': path, 'reason': issue['type']}) from None


class StrictBody(BaseModel):
    model_config = ConfigDict(extra='forbid')


class LinkChange(StrictBody):
    revision: int = Field(ge=0)
    enabled: bool
    verifier: Digest | None = None
    tools: list[Identifier] = Field(default_factory=list, max_length=32)


class Message(StrictBody):
    role: Literal['user', 'assistant']
    content: str = Field(min_length=1, max_length=64_000)


class Excerpt(StrictBody):
    id: Identifier
    title: str = Field(min_length=1, max_length=240)
    text: str = Field(min_length=1, max_length=64_000)
    page: int | None = Field(None, ge=1, le=1_000_000)

    def source(self) -> tuple[Source, str]:
        return Source('document', title=self.title, file_id='md:' + self.id, page=self.page), self.text


class Binding(StrictBody):
    agreement_id: RequestID
    instance_id: RequestID
    scope_id: Identifier
    revision: int = Field(ge=0, le=2**53 - 1)


class MDRequest(StrictBody):
    coding: CodingRequest | None = None
    team: TeamOptions | None = None
    request_id: RequestID
    route_id: Digest
    space_id: Identifier
    session_id: Identifier
    host: Binding | None = None
    review_surface: Literal['chat'] | None = None
    inline_review: bool = Field(default=False,strict=True)
    proposals: bool = Field(default=False,strict=True)
    bili_proposal: bool = Field(default=False,strict=True)
    media_tools: list[Identifier] = Field(default_factory=list, max_length=16)
    request_access: bool = Field(default=False,strict=True)
    login_id: RequestID | None = None
    history_rounds: Literal[0,3,6,12,24,49] = 0
    history_budget: Literal[0,4096,8192,16384,32768] = 0
    owner_window: int = Field(default=0, ge=0, le=2**53-1, strict=True)
    dispatch: Literal['explicit', 'auto'] = 'explicit'
    messages: list[Message] = Field(min_length=1, max_length=MAX_MESSAGES)
    context: list[Excerpt] = Field(default_factory=list, max_length=MAX_CONTEXTS)
    tools: list[Identifier] = Field(default_factory=list, max_length=32)
    thinking: bool = True
    lang: Literal['zh-CN', 'en-US'] = 'zh-CN'

    @model_validator(mode='after')
    def check_turn(self) -> Self:
        if self.team and self.team.mode != 'off' and (
                'tools' not in self.model_fields_set or
                self.dispatch != 'explicit' or self.context or self.host or self.proposals or self.login_id
                or self.history_rounds or self.history_budget or self.request_access or self.media_tools
                or self.bili_proposal or len(self.messages) != 1 or self.tools and not self.coding):
            raise ValueError('Team work requires a single explicit task without inherited context')
        if self.coding and (self.dispatch != 'explicit' or self.tools != [self.coding.runner]
                or len(self.messages) != 1 or self.context or self.host or self.proposals or self.login_id
                or self.history_rounds or self.history_budget or self.request_access or self.media_tools
                or self.bili_proposal):
            raise ValueError('Coding requires a fresh explicit turn with only the selected runtime')
        if len(set(self.tools)) != len(self.tools):
            raise ValueError('Duplicate tool selection')
        if self.messages[-1].role != 'user' or any(not m.content.strip() for m in self.messages):
            raise ValueError('Expected a final user question and non-empty messages')
        if len({c.id for c in self.context}) != len(self.context) or any(not c.text.strip() for c in self.context):
            raise ValueError('Expected distinct source ids and non-empty excerpts')
        if sum(len(m.content) for m in self.messages) + sum(len(c.text) for c in self.context) > MAX_TEXT:
            raise ValueError('Reduce messages or context')
        return self


class Decision(StrictBody):
    approved: bool
    scope: Literal['session'] | None = None


class Steering(StrictBody):
    text: str = Field(min_length=1, max_length=8_000)


class MemoryControl(StrictBody):
    action: Literal["enable", "disable", "clear"]
