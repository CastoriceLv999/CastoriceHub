"""Reviewed host adapters. The client can advertise IDs, never tool code, schemas or prompts."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Annotated, Literal

from pydantic import AfterValidator, Field

from .browser_intent import goal
from .bilibili import OfficialSearch, VideoSearch
from . import video_session as video
from .host_protocol import Channel, HostCall, Offer, Receipt, TTL, VERSION
from .mcp_bridge import BridgeError, public_url
from .mcp_tools import supplied_urls
from .md_protocol import Identifier, StrictBody
from .planning import validate_local
from .text import text
from .tools import Rendered, Source, ToolError, ToolSpec


def _url(value):
    try:
        return str(public_url(value))
    except BridgeError:
        raise ValueError('Expected public HTTPS') from None


def _plain(value):
    if not value.strip() or not value.isprintable():
        raise ValueError('Empty or invisible text')
    return value


Url = Annotated[str, Field(max_length=1200), AfterValidator(_url)]
Title = Annotated[str, Field(max_length=200), AfterValidator(_plain)]


class Empty(StrictBody):
    pass


class Target(StrictBody):
    url: Url


class Search(StrictBody):
    query: Title


class Link(Target):
    title: Title


class Results(StrictBody):
    sources: list[Link] = Field(max_length=10)


class Page(Link):
    text: str = Field(min_length=1, max_length=12000)
    links: list[Link] = Field(default_factory=list, max_length=12)


class Click(StrictBody):
    ref: Identifier


class Follow(Target):
    page: Url
    title: Title


class Opened(Target):
    visible: Literal[True]
    playback: Literal['unknown', 'playing', 'paused'] = 'unknown'


class MediaAction(StrictBody):
    action: Literal['play','pause','status','fullscreen','exit_fullscreen']
    url: Url | None = None


class MediaReceipt(Opened):
    playback: Literal['unknown','playing','paused','waiting','blocked','missing','ended','error']
    before_ms: int = Field(ge=0, le=2**53-1)
    after_ms: int = Field(ge=0, le=2**53-1)
    fullscreen: bool


class PlayVideo(Target):
    player_id: Identifier


class PlayerReceipt(MediaReceipt):
    player_id: Identifier
    advertising: bool


class Interaction(Target):
    action: Literal['click','type','key']
    text: Annotated[str, Field(max_length=96), AfterValidator(_plain)]


class Selection(StrictBody):
    title: Title
    text: str = Field(min_length=1, max_length=12000)


class Proposal(StrictBody):
    replacement: str = Field(min_length=1, max_length=1400)


class Preview(StrictBody):
    shown: Literal[True]


class Control(StrictBody):
    action: Literal['play', 'pause', 'previous', 'next']


class Playback(StrictBody):
    state: Literal['playing', 'paused', 'stopped']
    title: Title | None = None


@dataclass(frozen=True)
class Capability:
    zh: str
    en: str
    params: type[StrictBody]
    output: type[StrictBody]
    description: str
    visible: bool = False
    replaces: str = ''


CATALOG = {
    'video.latest': Capability('查询官方最新投稿', 'Resolve official upload', video.LatestQuery, video.LatestUpload,
        'Return the latest verified official Bilibili upload without opening it.'),
    'video.search': Capability('搜索视频', 'Search videos', Search, Results,
        'Return matching public video titles and links without playing.'),
    'video.series': Capability('查找剧集', 'Resolve episodes', Search, Results,
        'Return matching public episodes without playing. Preserve season, case, episode and part.'),
    'video.play': Capability('在应用播放器播放', 'Play in host player', PlayVideo, PlayerReceipt,
        'Play exactly one approved destination in the specified visible player.', True),
    'video.status': Capability('检查视频进度', 'Inspect video progress', video.Session, PlayerReceipt,
        'Sample the current player without starting playback.', True),
    'video.control': Capability('控制视频播放', 'Control video playback', video.VideoControl, PlayerReceipt,
        'Pause or resume the current visible player.', True),
    'video.fullscreen': Capability('切换视频全屏', 'Change video fullscreen', video.Fullscreen, PlayerReceipt,
        'Change fullscreen state in the current visible player.', True),
    'browser.open': Capability('内置浏览器打开', 'Open in host browser', Target, Opened,
        'Open a supplied or verified public HTTPS URL in the visible client browser. Opening is not proof of playback.',
        True, replaces='open_url'),
    'browser.search': Capability('内置浏览器搜索', 'Search in host browser', Search, Results,
        'Search the public web in the client browser using a short non-sensitive query.', replaces='web_search'),
    'browser.read': Capability('内置浏览器读取', 'Read in host browser', Target, Page,
        'Read a public page in the client browser using an exact user URL or a returned link.', replaces='web_extract'),
    'browser.click': Capability('内置浏览器访问链接', 'Follow host link', Click, Opened,
        'Follow a same-site link by its exact ref from the latest browser read. Do not guess refs.', True),
    'browser.media': Capability('内置浏览器视频控制', 'Control visible video', MediaAction, MediaReceipt,
        'Perform only an explicitly requested video action in the current visible page and sample playback.', True),
    'browser.interact': Capability('内置浏览器网页操作', 'Interact with a visible page', Interaction, Opened,
        'Perform the exact user-requested search submission, labelled click or navigation key on a supplied URL.', True),
    'document.selection': Capability('读取当前选区', 'Read selection', Empty, Selection,
        'Read only the current pinned document selection. Prefer supplied evidence when sufficient.'),
    'document.propose': Capability('预览选区修改', 'Preview selection edit', Proposal, Preview,
        'Show a replacement preview for the pinned selection. Never commit edits.'),
    'music.status': Capability('查询播放状态', 'Read music status', Empty, Playback,
        'Read the current playback state and track from the client music player.'),
    'music.control': Capability('控制音乐播放', 'Control playback', Control, Playback,
        'Perform one explicitly requested play, pause, previous or next action in the client player.'),
}


def grant(key):
    return 'host_' + key.replace('.', '_')


def reason(key, route):
    if not validate_local(route):
        return 'model'
    if route.get('offline') and not key.startswith('document.'):
        return 'offline'
    return ''


def settings_rows(route):
    return [dict(name=grant(k), title=v.zh, requires=['host_browser_read'] if k == 'browser.click' else [],
                 approval='always', local=True,
                 available=not reason(k, route), reason=reason(k, route) or None, host=True)
            for k, v in CATALOG.items()]


def discovery(grants, route):
    return dict(versions=[VERSION], ttl_seconds=TTL, event='host.call',
                offer_schema=Offer.model_json_schema(), call_schema=HostCall.model_json_schema(),
                result_schema=Receipt.model_json_schema(),
                operations={k: dict(title=v.zh, tool=grant(k), visible=v.visible, replaces=v.replaces or None,
                                    granted=grant(k) in grants, blocked=reason(k, route) or None,
                                    arguments=(Follow if k == 'browser.click' else v.params).model_json_schema(),
                                    output=v.output.model_json_schema()) for k, v in CATALOG.items()})


def negotiate(offer, grants, route):
    accepted, rejected = [], {}
    for key in offer.capabilities:
        spec = CATALOG.get(key)
        if not spec:
            rejected[key] = 'unsupported'
        elif grant(key) not in grants:
            rejected[key] = 'not_granted'
        elif block := reason(key, route):
            rejected[key] = block
        elif key.startswith('video.') and spec.visible and (not offer.player or not offer.player.visible):
            rejected[key] = 'player_unavailable'
        elif key.startswith('browser.') and (offer.browser == 'none' or spec.visible and offer.browser != 'visible'):
            rejected[key] = 'browser_unavailable'
        else:
            accepted.append(key)
    if 'browser.click' in accepted and 'browser.read' not in accepted:
        accepted.remove('browser.click')
        rejected['browser.click'] = 'requires_browser_read'
    return accepted, rejected


@dataclass(frozen=True, kw_only=True)
class ClientTool(ToolSpec):
    capability: str
    player: video.Player | None = None


def direct_navigation(prompt):
    """Only unambiguous, single-URL imperative requests can skip the model."""
    match = re.fullmatch(
        r'(?:(?:请|帮我|麻烦|直接|用|使用|在|当前应用|应用|的|内置浏览器|中|里|\s)*打开|'
        r'(?:please\s+)?open(?:\s+in\s+(?:the\s+)?(?:embedded|built-in)\s+browser)?)'
        r'\s*(https://[^\s<>"，。！？；]+)\s*[。！]?', prompt.strip(), re.I)
    if not match:
        return None
    try:
        return _url(match[1])
    except ValueError:
        return None


def _arguments(channel, key, context, params):
    if key.startswith('video.'):
        # Only the direct dispatcher can mint the exact one-use command for this turn.
        if context.turn_state.pop('video.command', None) != (key, params.model_dump()):
            raise ToolError(text(context.lang, 'host.target'))
        player = channel.agreement.offer.player
        if CATALOG[key].visible and (not player or not player.visible or player.id != params.player_id):
            raise ToolError(text(context.lang, 'host.target'))
        if key == 'video.play' and not video.handles(player, params.url):
            raise ToolError(text(context.lang, 'host.target'))
    if key in ('browser.media', 'browser.interact'):
        g = goal(channel.question)
        if not g:
            raise ToolError(text(context.lang, 'host.target'))
        if key == 'browser.interact':
            if (g.url, g.query, g.action) != (params.url, params.text, params.action):
                raise ToolError(text(context.lang, 'host.target'))
        else:
            expected = 'play' if g.action == 'watch' else g.action
            url = context.turn_state.get('host.opened') if g.action == 'watch' else g.url
            if params.action != expected or (g.action == 'watch' and not url) or params.url != (url or None):
                raise ToolError(text(context.lang, 'host.target'))
    if isinstance(params, Target):
        allowed = set(channel.urls)
        for raw in [*supplied_urls(channel.question), *context.turn_state.get('bili.destinations', {}),
                    *context.turn_state.get('host.web_sources', ())]:
            try:
                allowed.add(_url(raw))
                allowed.add(_url(raw.rstrip('.,);')))
            except ValueError:
                continue
        if params.url not in allowed:
            raise ToolError(text(context.lang, 'host.target'))
    if key == 'browser.click':
        if params.ref not in channel.links:
            raise ToolError(text(context.lang, 'host.target'))
        return channel.links[params.ref]
    return params.model_dump()


def _adapter(channel: Channel, key):
    spec = CATALOG[key]
    labels = {'zh-CN': spec.zh, 'en-US': spec.en}
    offer = channel.agreement.offer

    async def handler(context, params):
        args = _arguments(channel, key, context, params)
        preview = text(context.lang, 'host.review', client=offer.client_id, scope=offer.scope_id,
                       task=labels[context.lang], mode=offer.browser if key.startswith('browser.') else '-')
        body = json.dumps(args, ensure_ascii=False, separators=(',', ':'))
        if len(preview) + len(body) > 1950:
            raise ToolError(text(context.lang, 'host.large'))
        if key in ('browser.open', 'video.play') and context.turn_state.get('host.title'):
            preview += '\n' + context.turn_state['host.title']
        if args:
            preview += '\n' + body
        if len(preview) > 1950:
            raise ToolError(text(context.lang, 'host.large'))

        def validate(value):
            result = spec.output.model_validate(value, strict=True)
            if isinstance(result, video.LatestUpload):
                result.upload(args['name'])
            if isinstance(result, PlayerReceipt):
                if result.player_id != args['player_id'] or not video.handles(offer.player, result.url):
                    raise ValueError('Player changed')
                if result.advertising and result.playback == 'playing':
                    raise ValueError('An ad is not playback evidence')
            if isinstance(result, MediaReceipt) and result.playback == 'playing' and result.after_ms <= result.before_ms:
                raise ValueError('Playback did not advance')
            if isinstance(result, Target) and args.get('url') and result.url != args['url']:
                raise ValueError('Destination changed')
            return result

        try:
            call_id, result = await channel.invoke(context, key, args, validate, preview)
        finally:
            if channel.stopped or channel.closed:
                context.turn_state['host.stopped'] = True
        data = result.model_dump()
        if isinstance(result, video.LatestUpload):
            upload = result.upload(args['name'])
            context.turn_state['bili.verified'] = upload
            channel.urls.add(upload.url)
            data['digest'] = upload.summary(context.lang)
            for label, url in ((upload.name, upload.listing), (upload.title, upload.url)):
                context.cite(Source('web', title=label, url=url))
        elif isinstance(result, Results):
            context.turn_state['host.search'] = data['sources']
            for link in data['sources']:
                channel.urls.add(link['url'])
                link['cite'] = context.cite(Source('web', title=link['title'], url=link['url']))
        elif isinstance(result, Page):
            channel.links.clear()
            data['cite'] = context.cite(Source('web', title=result.title, url=result.url))
            for i, link in enumerate(data['links']):
                channel.urls.add(link['url'])
                if public_url(link['url']).host == public_url(result.url).host:
                    ref = f'link_{call_id}_{i}'
                    channel.links[ref] = dict(page=result.url, **link)
                    link['ref'] = ref
        elif isinstance(result, Selection):
            data['cite'] = context.cite(Source('document', title=result.title))
        elif isinstance(result, Opened):
            if key == 'browser.open':
                context.turn_state['host.opened'] = result.url
            channel.links.clear()
        return {'call_id': call_id, 'capability': key, **data}

    def render(data, args, lang):
        # Keep document text and private playback metadata out of the expanded step receipt.
        receipt = {k: data[k] for k in ('capability', 'call_id', 'visible', 'playback', 'state', 'shown', 'fullscreen') if k in data}
        label = text(lang, 'host.done', task=labels[lang])
        if key == 'video.latest':
            label = data['digest']
        elif key.startswith('video.') and data.get('visible'):
            from .browser_control import summary
            action = 'fullscreen' if key == 'video.fullscreen' else ''
            state = data['playback']
            if data['advertising']:
                label = '正在播放广告，尚未确认正片。' if lang == 'zh-CN' else 'Advertisement detected. Content not confirmed.'
            elif state == 'unknown':
                label = '宿主尚未确认播放状态。' if lang == 'zh-CN' else 'Player status unconfirmed.'
            else:
                label = summary(dict(action=action, state=state, fullscreen=data['fullscreen']), lang)
            return Rendered(label, output={**receipt, 'advertising':data['advertising']})
        elif data.get('visible'):
            label = text(lang, 'host.visible')
        if data.get('playback') == 'playing':
            label += text(lang, 'host.playing')
        return Rendered(label, output=receipt)

    return ClientTool(grant(key), labels, labels, capability=key, parameters=spec.params, player=offer.player,
                      description=spec.description, handler=handler, render=render, default=False,
                      risk='local', timeout=105, cites=spec.output in (Results, Page, Selection, video.LatestUpload),
                      instructions=lambda lang: text(lang, 'host.note'))


def bind(channel, selected, question):
    """Replace colliding generic tools. Never start a second provider after a host failure."""
    channel.question = question
    replaced = {CATALOG[key].replaces for key in channel.agreement.accepted}
    protected = any(isinstance(t, (OfficialSearch, VideoSearch)) for t in selected)
    retained = [t for t in selected if t.name not in replaced or isinstance(t, (OfficialSearch, VideoSearch))]
    return [*retained, *(_adapter(channel, key) for key in channel.agreement.accepted
                         if not (protected and key == 'browser.search'))]
