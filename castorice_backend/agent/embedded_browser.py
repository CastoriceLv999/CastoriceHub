"""Local browser navigation. The system browser and an explicitly requested host are separate tools."""
from __future__ import annotations

import asyncio
import os
import re
import threading
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field

from .bilibili import checked_destination
from .text import text
from .tools import Rendered, ToolContext, ToolDeclined, ToolError, ToolSpec


@dataclass(frozen=True)
class BrowserWindow:
    handle: int
    pid: int
    executable: str
    title: str

    @property
    def label(self) -> str:
        title = ''.join(c for c in self.title if not unicodedata.category(c).startswith('C'))
        return f'{title[:180]}\n{self.executable} (PID {self.pid}, #{self.handle})'


class BrowserFailure(Exception):
    """A stable reason code, never a UI dump, tool arguments or browser history."""


class OpenUrl(BaseModel):
    model_config = ConfigDict(extra='forbid')
    url: str = Field(min_length=1, max_length=1200, description='Complete http or https page URL, including scheme.')


_CODE = r'(?<![a-z0-9])(?:vs|visual\s*studio)\s*code(?![a-z0-9])'
_CODE_HOST = re.compile(
    rf'(?:在|用|通过|切到)\s*{_CODE}\s*(?:中|里|内|的)?\s*(?:打开|访问|播放|浏览|导航|查看|看)'
    rf'|{_CODE}\s*(?:中|里|内|的)?\s*(?:内置|集成)?浏览器'
    rf'|{_CODE}\s*(?:中|里|内)\s*(?:打开|访问|播放|查看)'
    rf'|\b(?:in|inside|using|with)\s+(?:the\s+)?{_CODE}\b'
    rf'|{_CODE}\s+(?:integrated\s+)?browser\b', re.I)
_NEGATIVE = re.compile(r'不要|不用|不想|无需|避免|别用|别在|禁止|不使用|不需要|\b(?:not|without|never|avoid|don.t)\b', re.I)


def browser_for_prompt(prompt: str) -> str | None:
    """Choose from the current user message only. A URL, tool result or earlier turn cannot select Code."""
    message = re.sub(r'https?://\S+', ' ', unicodedata.normalize('NFKC', prompt), flags=re.I)
    if _CODE_HOST.search(message) and not _NEGATIVE.search(message):
        return 'open_in_app_browser'
    if re.search(r'(?:内置|集成|应用内)浏览器|(?:integrated|embedded|in-app) browser', message, re.I):
        # An unspecified embedded browser is not permission to send a page to a different app.
        return None
    return 'open_url'


def page_url(value: str) -> str:
    """Check both URL parsers. Show and navigate the same ASCII URL, including its actual host."""
    try:
        if (any(c.isspace() or unicodedata.category(c).startswith('C') for c in value)
                or '\\' in value or re.search(r'%(?:0[ad]|00)', value, re.I)):
            raise ValueError
        parts = urlsplit(value)
        if (parts.scheme not in ('http', 'https') or not parts.hostname or '@' in parts.netloc
                or '%' in parts.netloc or parts.port == 0):
            raise ValueError
        url = httpx.URL(value)
        if not url.host or url.userinfo or url.scheme != parts.scheme or len(str(url)) > 1200:
            raise ValueError
        return str(url)
    except (ValueError, httpx.InvalidURL, UnicodeError):
        raise BrowserFailure('url') from None


def _reserve(context: ToolContext, raw: str) -> str:
    if context.turn_state.get('browser.declined'):
        raise ToolDeclined()
    try:
        url = checked_destination(context, page_url(raw))
    except BrowserFailure:
        raise ToolError(text(context.lang, 'browser.url')) from None
    seen = context.turn_state.setdefault('browser.urls', set())
    if url in seen:
        raise ToolError(text(context.lang, 'browser.repeat'))
    seen.add(url)
    return url


def _approval(context: ToolContext, key: str, url: str, **kwargs: str) -> str:
    request = text(context.lang, key, url=url, **kwargs)
    match = context.turn_state.get('bili.destinations', {}).get(url)
    if match:
        return f'{match}\n\n{request}'
    upload = context.turn_state.get('bili.verified')
    return f'{upload.summary(context.lang)}\n\n{request}' if upload else request


def _open_default(url: str) -> None:
    # A validated HTTP(S) URL is passed as data to the Windows protocol handler.
    os.startfile(url, 'open')


def default_browser_tool(open_page: Callable[[str], None] = _open_default) -> ToolSpec:
    async def handler(context: ToolContext, args: OpenUrl) -> dict:
        url = _reserve(context, args.url)
        try:
            await context.approve(_approval(context, 'browser.default_ask', url), choices=('once',))
        except ToolDeclined:
            context.turn_state['browser.declined'] = True
            raise
        try:
            await asyncio.to_thread(open_page, url)
        except (OSError, ValueError, NotImplementedError):
            raise ToolError(text(context.lang, 'browser.default_failed')) from None
        return {'browser': 'system_default', 'url': url, 'status': 'requested'}

    def render(output: dict, arguments: dict, lang: str) -> Rendered:
        return Rendered(text(lang, 'browser.default_requested'), output=output)

    return ToolSpec('open_url', {'zh-CN': '正在用默认浏览器打开网页', 'en-US': 'Opening in the default browser'},
                    {'zh-CN': '用默认浏览器打开', 'en-US': 'Open in default browser'}, risk='local',
                    description=('Open a web page or video URL in the system default browser after confirmation. '
                                 'Use only when the user asks to open, watch or play it. Cannot confirm playback.'),
                    parameters=OpenUrl, handler=handler, render=render,
                    instructions=lambda lang: text(lang, 'browser.default_instructions'))


def embedded_browser_tool(discover: Callable[[], list[BrowserWindow]],
                          navigate: Callable[[BrowserWindow, str, threading.Event], bool]) -> ToolSpec:
    """A successful adapter result means the address was seen in the host, never proof of playback."""
    lock = threading.Lock()

    def dispatch(window: BrowserWindow, url: str, stop: threading.Event) -> bool:
        if not lock.acquire(blocking=False):
            raise BrowserFailure('busy')
        try:
            return navigate(window, url, stop)
        finally:
            lock.release()

    async def handler(context: ToolContext, args: OpenUrl) -> dict:
        url = _reserve(context, args.url)
        try:
            windows = await asyncio.to_thread(discover)
            if not windows:
                raise BrowserFailure('missing')
            if len(windows) > 8:
                raise BrowserFailure('many')
            if len(windows) == 1:
                window = windows[0]
                await context.approve(_approval(context, 'browser.ask', url, target=window.label), choices=('once',))
            else:
                index = await context.approve(_approval(context, 'browser.choose', url), choices=('once',),
                                              targets=[item.label for item in windows])
                window = windows[int(index)]
            await context.progress(detail=text(context.lang, 'browser.switch'))
            stop = threading.Event()
            try:
                verified = await asyncio.to_thread(dispatch, window, url, stop)
            finally:
                stop.set()
        except ToolDeclined:
            context.turn_state['browser.declined'] = True
            raise
        except BrowserFailure as failure:
            raise ToolError(text(context.lang, 'browser.' + str(failure))) from None
        except (OSError, ImportError, RuntimeError):
            raise ToolError(text(context.lang, 'browser.unavailable')) from None
        return {'browser': 'VS Code', 'url': url, 'status': 'address_verified' if verified else 'requested'}

    def render(output: dict, arguments: dict, lang: str) -> Rendered:
        return Rendered(text(lang, 'browser.' + output['status']), output=output)

    return ToolSpec('open_in_app_browser', {'zh-CN': '正在打开 VS Code 内置浏览器', 'en-US': 'Opening in VS Code'},
                    {'zh-CN': '在 VS Code 内置浏览器中打开', 'en-US': 'Open in VS Code browser'}, risk='local', default=False,
                    description=('Open an HTTP(S) page in a new integrated browser tab in an existing VS Code window. '
                                 'Use only on an explicit request to open a web page, after finding its exact URL. '
                                 'Asks for confirmation. Cannot play media, click page contents or use an external browser.'),
                    parameters=OpenUrl, handler=handler, render=render, timeout=30,
                    instructions=lambda lang: text(lang, 'browser.instructions'))
