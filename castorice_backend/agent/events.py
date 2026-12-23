"""Event protocol v1.

The agent streams one typed event per Server-Sent Event: `event: <type>` and a JSON `data` line
whose `type` field repeats the event type. `event_schema()` is the JSON schema the frontend
validates against. Fields may be added within version 1; renaming or removing one needs version 2.

A turn always starts with `message.start` and ends with `usage` then `message.end`. Each tool
call is a step: `step.start`, any `step.progress` or `approval.required`, then `step.end`.
`citation` and `artifact` events come just before the `step.end` that lists their ids.
"""
from __future__ import annotations

from typing import Annotated, Any, Literal, Union

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

PROTOCOL_VERSION = 1

MessageStatus = Literal['completed', 'incomplete', 'cancelled', 'failed']
"""`incomplete`: a limit (steps, budget) stopped the turn; `failed`: an error did; the `error` event says which."""
StepStatus = Literal['completed', 'failed', 'declined', 'cancelled']
ErrorCode = Literal['max_steps', 'budget_exceeded', 'tool_failed', 'rate_limited', 'model_error', 'internal']


class _Event(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)


class MessageStart(_Event):
    type: Literal['message.start'] = 'message.start'
    message_id: str
    protocol: int = PROTOCOL_VERSION
    conversation_id: str | None = None
    """Send it with the next turn of the conversation: 'once' approvals carry over, and the turns are stored together."""
    skills: list[dict[str, str]] | None = Field(default=None, exclude_if=lambda value: value is None)


class MessageEnd(_Event):
    type: Literal['message.end'] = 'message.end'
    message_id: str
    status: MessageStatus


class TextDelta(_Event):
    type: Literal['text.delta'] = 'text.delta'
    text: str


class ReasoningDelta(_Event):
    type: Literal['reasoning.delta'] = 'reasoning.delta'
    text: str


class StepStart(_Event):
    type: Literal['step.start'] = 'step.start'
    step_id: str
    tool: str
    label: str
    input: dict[str, Any] | None = None
    """What the step was asked to do (search queries, code, arguments), for the expanded step view."""


class StepProgress(_Event):
    type: Literal['step.progress'] = 'step.progress'
    step_id: str
    progress: float | None = None
    """From 0 to 1 when the tool knows it."""
    detail: str = ''
    review_at: Literal['hub'] | None = Field(default=None, exclude_if=lambda value: value is None)
    review_surface: Literal['chat'] | None = Field(default=None, exclude_if=lambda value: value is None)
    review_kind: str | None = Field(default=None, exclude_if=lambda value: value is None)
    review_ref: str | None = Field(default=None, exclude_if=lambda value: value is None)
    review_height_dip: int | None = Field(default=None, exclude_if=lambda value: value is None)


class StepEnd(_Event):
    type: Literal['step.end'] = 'step.end'
    step_id: str
    status: StepStatus
    summary: str
    citations: list[str] = Field(default_factory=list)
    """Ids of the `citation` events for this step."""
    artifacts: list[str] = Field(default_factory=list)
    """Ids of the `artifact` events for this step."""
    input: dict[str, Any] | None = None
    """The step's final input; built-in tools may only report all of it when they finish."""
    output: Any = None
    """The tool's result, for the expanded step view."""


class CostEstimate(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)
    amount: float
    currency: str = 'CNY'


class ApprovalRequired(_Event):
    type: Literal['approval.required'] = 'approval.required'
    approval_id: str
    step_id: str
    tool: str
    arguments_summary: str
    cost_estimate: CostEstimate | None = None
    choices: list[Literal['always', 'session', 'once']] | None = None
    """The approved scope can be permanent, limited to the conversation, or a single operation."""
    targets: list[str] | None = None
    """Mutually exclusive local targets. Approving one requires its zero-based index."""


class Citation(_Event):
    type: Literal['citation'] = 'citation'
    id: str
    source_type: Literal['web', 'document', 'memory']
    title: str = ''
    url: str | None = None
    file_id: str | None = None
    page: int | None = None
    quote: str | None = None


class Artifact(_Event):
    type: Literal['artifact'] = 'artifact'
    artifact_id: str
    kind: Literal['image', 'video', 'chart', 'table', 'code', 'report']
    uri: str
    title: str = ''


class Usage(_Event):
    type: Literal['usage'] = 'usage'
    input_tokens: int = 0
    output_tokens: int = 0
    cost: float | None = None
    """In `currency`, including DashScope tool fees and paid function tools (their estimates);
    `None` when there are no prices for the model."""
    currency: str | None = None
    requests: int = 0
    """Model requests in this turn."""
    tool_requests: dict[str, int] = Field(default_factory=dict)
    """Built-in tool requests DashScope reported, by tool name; DashScope bills them per request."""
    cache_read_tokens: int = 0
    reasoning_tokens: int = 0


class Error(_Event):
    type: Literal['error'] = 'error'
    code: ErrorCode
    message: str
    retryable: bool = False


Event = Annotated[
    Union[
        MessageStart, MessageEnd, TextDelta, ReasoningDelta, StepStart, StepProgress, StepEnd,
        ApprovalRequired, Citation, Artifact, Usage, Error,
    ],
    Field(discriminator='type'),
]
EVENT_ADAPTER: TypeAdapter[Event] = TypeAdapter(Event)
EVENT_TYPES: tuple[str, ...] = tuple(
    cls.model_fields['type'].default
    for cls in (MessageStart, MessageEnd, TextDelta, ReasoningDelta, StepStart, StepProgress, StepEnd,
                ApprovalRequired, Citation, Artifact, Usage, Error)
)


def encode_sse(event: _Event) -> str:
    """One Server-Sent Event. JSON is compact and keeps non-ASCII text as is."""
    return f'event: {event.type}\ndata: {event.model_dump_json()}\n\n'


def event_schema() -> dict[str, Any]:
    return EVENT_ADAPTER.json_schema()
