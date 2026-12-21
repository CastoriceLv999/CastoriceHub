"""Tool registry.

A tool is one of two kinds:
- A DashScope built-in tool, which DashScope runs inside a model response. `native` names it.
- A function tool, which the engine runs here. `handler(context, arguments)` receives arguments
  validated against `parameters`, a Pydantic model whose JSON schema the model sees.

Every tool also declares:
- timeline labels (section 8.4);
- a risk level and an approval policy;
- an optional cost estimate;
- a renderer that turns its result into a step summary, citations and artifacts.

The DashScope tools are here; the tools that run on this computer are in local_tools.py, charts.py
and files.py. This module does not import Pydantic AI, so tool code does not depend on the engine.
"""
from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Literal, Protocol
from urllib.parse import urlsplit

from pydantic import BaseModel

from .text import DEFAULT_LANGUAGE, text

Risk = Literal['local', 'low', 'paid']
Approval = Literal['auto', 'once', 'always']
"""`auto`: never ask. `once`: ask the first time in a conversation. `always`: ask every time."""

MAX_IMAGES = 12

SavePermission = Callable[[], bool | None]
ApprovalHook = SavePermission | tuple[SavePermission, ...]
"""One save hook for a simple approval, or one per selectable destination."""


@dataclass(frozen=True)
class Attachment:
    """A file the user attached to the turn. The model sees the list and passes `file_id` to tools."""

    file_id: str
    filename: str
    kind: Literal['image', 'document']
    url: str | None = None
    """Where the page opens the file, such as /uploads/<stored name>; citations of it carry it."""


class ToolContext(Protocol):
    """What a function tool's handler can use while it runs."""

    call_id: str
    """Also the step id on the timeline."""
    lang: str
    message_id: str
    user_prompt: str
    """The latest user's own message, excluding tool results and attachment instructions."""
    attachments: Sequence[Attachment]

    async def progress(self, progress: float | None = None, detail: str = '') -> None:
        """Report progress on the step timeline (`step.progress`)."""

    turn_state: dict[str, Any]
    """Kept for the rest of the turn and shared by all tools, such as what the user declined."""
    session_state: dict[str, Any]
    """Kept for the rest of the conversation while the backend runs, such as what the user allowed
    "for this session"."""

    def charge(self, amount: Decimal) -> None:
        """Record money the tool has spent, in CNY like the prices. It counts toward the turn's cost
        and the cost caps whether or not the tool then succeeds, and replaces the tool's cost estimate."""

    def cite(self, source: Source) -> str:
        """The citation id ('c3') of a source the tool's output uses. Put it in the output next to what
        the source says, so the model can cite it in the answer (see `ToolSpec.cites`); the step lists
        the source as a citation once it succeeds. A source cited twice keeps its id."""

    async def approve(self, summary: str, *, choices: Sequence[str] = (),
                      always: ApprovalHook | None = None, targets: Sequence[str] = ()) -> str:
        """Ask the user before doing something the tool's approval policy does not cover, and wait.
        `summary` is what the approval card shows. The tool's timeout stops while the user decides.
        Raises `ToolDeclined` if the user says no or does not answer in time.

        A plain approval returns 'once'. The 'always' choice needs a fallback of 'session' or 'once'.
        If saving fails, the fallback applies. With `targets`, the selected target's hook alone can
        save a grant and the tool receives its index as text instead of the decision scope."""


class ToolError(Exception):
    """A failure the user can understand. The message goes to the step summary and to the model."""


class ToolDeclined(Exception):
    """The user said no to `ToolContext.approve()`. The step ends as declined, which is not a failure."""


@dataclass(frozen=True)
class CostEstimate:
    amount: Decimal
    currency: str = 'CNY'


@dataclass(frozen=True)
class Source:
    """Where a step's information came from; becomes a `citation` event."""

    source_type: Literal['web', 'document', 'memory']
    title: str = ''
    url: str | None = None
    file_id: str | None = None
    page: int | None = None
    quote: str | None = None


@dataclass(frozen=True)
class Media:
    """Something a step made or found that the UI shows as a card; becomes an `artifact` event."""

    kind: Literal['image', 'video', 'chart', 'table', 'code', 'report']
    uri: str
    title: str = ''


@dataclass(frozen=True)
class Rendered:
    """A step's result as the timeline shows it."""

    summary: str
    sources: tuple[Source, ...] = ()
    media: tuple[Media, ...] = ()
    output: Any = None
    failed: bool = False


Renderer = Callable[[Any, Mapping[str, Any], str], Rendered]
"""(tool output, tool input, language) -> Rendered."""


@dataclass(frozen=True)
class ToolSpec:
    name: str
    labels: Mapping[str, str]
    """Step label while the tool runs, by language: '正在联网搜索' / 'Searching the web'."""
    titles: Mapping[str, str] = field(default_factory=dict)
    """The tool's name in messages to the user, by language: '联网搜索' / 'Web search'."""
    risk: Risk = 'low'
    approval: Approval = 'auto'
    description: str = ''
    """Tells the model when to use a function tool."""
    native: str | None = None
    parameters: type[BaseModel] | None = None
    handler: Callable[[ToolContext, Any], Awaitable[Any]] | None = None
    render: Renderer | None = None
    estimate_cost: Callable[[Any], CostEstimate | None] | None = None
    """The cost of one call with these arguments. Shown when asking for approval, checked against the
    cost caps before the call, and added to the turn's cost after it succeeds, unless the handler
    reported what it actually spent with `context.charge()`."""
    timeout: float | None = None
    """Overrides the turn's tool timeout for this function tool."""
    requires: tuple[str, ...] = ()
    """Tools that must be offered with this one."""
    needs_image: bool = False
    """Offered only when the user attached an image."""
    needs_document: bool = False
    """Offered only when the user attached a document."""
    default: bool = True
    """Offered when the request does not name its tools."""
    instructions: Callable[[str], str | None] | None = None
    """(language) -> a note added to the model's instructions when the tool is offered, read at the
    start of each turn; tools that return the same note add it once."""
    cites: bool = False
    """Its results give each source a citation id (`ToolContext.cite`). When such a tool is offered, the
    model is told to put the ids in its answer, which the page shows as links to the sources."""
    approval_preview: Callable[[Any, str], str] | None = None
    """For per-call approvals that need an exact, unabridged review, including executable source."""
    ready: Callable[[], bool] | None = None
    """Optional side-effect-free local prerequisite check. Handlers still recheck before use."""

    def __post_init__(self) -> None:
        if self.approval_preview and self.approval != 'always':
            raise ValueError('An exact preview needs per-call approval.')
        if (self.native is None) == (self.handler is None):
            raise ValueError(f'Tool {self.name!r} needs exactly one of `native` or `handler`.')
        if self.handler is not None and self.parameters is None:
            raise ValueError(f'Function tool {self.name!r} needs a `parameters` model.')

    def label(self, lang: str) -> str:
        return self.labels.get(lang) or self.labels.get(DEFAULT_LANGUAGE) or self.name

    def title(self, lang: str) -> str:
        return self.titles.get(lang) or self.titles.get(DEFAULT_LANGUAGE) or self.name

    def rendered(self, output: Any, arguments: Mapping[str, Any], lang: str) -> Rendered:
        if self.render is not None:
            return self.render(output, arguments, lang)
        return Rendered(summary=text(lang, 'step.done'), output=output)


class ToolRegistry:
    def __init__(self, tools: Iterable[ToolSpec] = ()) -> None:
        self._tools: dict[str, ToolSpec] = {}
        for tool in tools:
            self.add(tool)

    def add(self, tool: ToolSpec) -> None:
        if tool.name in self._tools:
            raise ValueError(f'Tool {tool.name!r} is already registered.')
        for name in tool.requires:
            if name not in self._tools:
                raise ValueError(f'Tool {tool.name!r} requires {name!r}; register that first.')
        self._tools[tool.name] = tool

    def get(self, name: str) -> ToolSpec | None:
        return self._tools.get(name)

    def __iter__(self):
        return iter(self._tools.values())

    def select(self, names: Sequence[str] | None, *, has_image: bool = False, has_document: bool = False) -> list[ToolSpec]:
        """The tools offered in one turn. `None` means the default set.

        Raises `KeyError` for an unknown name, and `ValueError('image')` or `ValueError('document')`
        when a named tool needs an attachment of that kind and none is attached.
        """
        def missing(tool: ToolSpec) -> str | None:
            if tool.needs_image and not has_image:
                return 'image'
            if tool.needs_document and not has_document:
                return 'document'
            return None

        if names is None:
            chosen = [tool.name for tool in self._tools.values() if tool.default and missing(tool) is None]
        else:
            unknown = [name for name in names if name not in self._tools]
            if unknown:
                raise KeyError(', '.join(unknown))
            for name in names:
                kind = missing(self._tools[name])
                if kind is not None:
                    raise ValueError(kind)
            chosen = list(names)
        ordered: list[str] = []
        for name in chosen:
            for needed in (*self._tools[name].requires, name):
                if needed not in ordered:
                    ordered.append(needed)
        return [self._tools[name] for name in ordered]


# ---------------------------------------------------------------- DashScope built-in tools
def _site(url: str) -> str:
    return urlsplit(url).netloc or url


_PAGE_NUMBER = re.compile(r'\d{5,}')


def page_key(url: str) -> str:
    """Search results sometimes list one page twice, with different junk in its query string. A path
    that holds a long number, such as an article id, names its page, so the query string is left out.
    Other links are one page only when identical: on sites such as `baijiahao.baidu.com/s?id=...` the
    query string is what tells the articles apart."""
    parts = urlsplit(url)
    return parts.netloc.lower() + parts.path if _PAGE_NUMBER.search(parts.path) else url


def web_sources(entries: Any) -> tuple[Source, ...]:
    """web_search lists what it read as `action.sources`: [{"type": "url", "url": ...}], sometimes with a title.
    Links to the same page (`page_key`) become one source, which keeps the shortest of them."""
    sources: dict[str, Source] = {}
    for entry in entries if isinstance(entries, list) else []:
        url = entry.get('url') if isinstance(entry, dict) else entry if isinstance(entry, str) else None
        if not isinstance(url, str) or not url:
            continue
        title = entry.get('title') if isinstance(entry, dict) else None
        known = sources.get(key := page_key(url))
        if known is None or len(url) < len(known.url):
            sources[key] = Source('web', title=title or (known.title if known else _site(url)), url=url)
    return tuple(sources.values())


def _render_web_search(output: Any, arguments: Mapping[str, Any], lang: str) -> Rendered:
    sources = web_sources(output)
    summary = text(lang, 'web_search.found', count=len(sources)) if sources else text(lang, 'web_search.none')
    return Rendered(summary, sources=sources, output=output)


def _render_web_extract(output: Any, arguments: Mapping[str, Any], lang: str) -> Rendered:
    urls = [url for url in arguments.get('urls') or [] if isinstance(url, str)]
    sources = tuple(Source('web', title=_site(url), url=url) for url in dict.fromkeys(urls))
    return Rendered(text(lang, 'web_extract.read', count=len(sources)), sources=sources, output=output)


def _render_code(output: Any, arguments: Mapping[str, Any], lang: str) -> Rendered:
    return Rendered(text(lang, 'run_code.done'), output=output)


def _render_images(output: Any, arguments: Mapping[str, Any], lang: str) -> Rendered:
    """Image search results: [{"title": ..., "url": <image URL>}]."""
    images: dict[str, Media] = {}
    for entry in output if isinstance(output, list) else []:
        if isinstance(entry, dict) and isinstance(entry.get('url'), str) and entry['url'] not in images:
            images[entry['url']] = Media('image', uri=entry['url'], title=entry.get('title') or '')
    media = tuple(images.values())[:MAX_IMAGES]
    summary = text(lang, 'images.found', count=len(media)) if media else text(lang, 'images.none')
    return Rendered(summary, media=media, output=output)


BUILTIN_TOOLS: tuple[ToolSpec, ...] = (
    ToolSpec('web_search', {'zh-CN': '正在联网搜索', 'en-US': 'Searching the web'},
             {'zh-CN': '联网搜索', 'en-US': 'Web search'}, native='web_search', render=_render_web_search),
    # DashScope reads pages with web_extractor together with web_search, as the old agent mode did.
    ToolSpec('web_extract', {'zh-CN': '正在读取网页', 'en-US': 'Reading web page'},
             {'zh-CN': '网页读取', 'en-US': 'Web page reading'}, native='web_extractor',
             render=_render_web_extract, requires=('web_search',)),
    ToolSpec('run_code', {'zh-CN': '正在运行代码', 'en-US': 'Running code'},
             {'zh-CN': '代码运行', 'en-US': 'Code execution'}, native='code_interpreter', render=_render_code),
    ToolSpec('search_images', {'zh-CN': '正在搜索图片', 'en-US': 'Searching images'},
             {'zh-CN': '图片搜索', 'en-US': 'Image search'}, native='web_search_image', render=_render_images),
    ToolSpec('find_similar_image', {'zh-CN': '正在以图搜图', 'en-US': 'Finding similar images'},
             {'zh-CN': '以图搜图', 'en-US': 'Similar image search'}, native='image_search',
             render=_render_images, needs_image=True),
)


def default_registry() -> ToolRegistry:
    return ToolRegistry(BUILTIN_TOOLS)
