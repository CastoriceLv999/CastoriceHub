"""Search public Bilibili pages and verify upload ownership before navigation."""
from __future__ import annotations

import asyncio
import json
import re
import time
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from html import unescape

import httpx

from .text import text
from .tools import Rendered, Source, ToolContext, ToolError, ToolSpec
from .web_search import SearchWeb

_SITE = r'(?:b站|哔哩哔哩|bilibili)'
_OFFICIAL = r'官方(?:账号|帐号|号|账户|UP主)?'
_NAME = r'[「《“"]?([\w·: -]{1,48}?)[」》”"]?'
_LATEST = r'(?:最新(?:发布|上传|投稿)?(?:的)?(?:一条|一期|一个|一部)?|最近(?:发布|上传|投稿)的)(?:视频|投稿)'
_HOST = r'(?:(?:在|用|通过)(?:VSCode|VisualStudioCode|系统默认|默认)(?:内置|集成)?(?:浏览器)?(?:中|里)?)?'
_ACTION = r'(?:(?:打开|播放|查找|搜索|查询|看看|找到|观看|搜|查|看|找)(?:一下)?(?:并|然后)?){0,3}'
_REQUEST = re.compile(
    rf'(?:请问|请|麻烦)?(?:帮我|帮忙|给我|替我|我想)?{_HOST}{_ACTION}'
    rf'(?:在?{_SITE}上?的?{_NAME}的?{_OFFICIAL}'
    rf'|{_NAME}(?:在|的)?{_SITE}上?的?{_OFFICIAL}|{_NAME}的?{_OFFICIAL}(?:在|的)?{_SITE}上?)'
    rf'(?:发布|上传)?的?{_LATEST}(?:是什么|是哪(?:条|个|一条|一个)|的链接)?[吧吗呢]?[?。!]*', re.I)
_UID_LINK = re.compile(r'(?:https:)?//space\.bilibili\.com/(?:zh-Hans/)?([1-9]\d{0,18})/?')
_STATE = re.compile(r'window\.__INITIAL_STATE__\s*=\s*')
_CST = timezone(timedelta(hours=8))


def _key(value: str) -> str:
    return unicodedata.normalize('NFKC', value).casefold().strip()


def official_account(prompt: str) -> str | None:
    """Only specialize a single, explicit request. Never send the model's query or the whole turn to the site."""
    if len(prompt) > 180:
        return None
    value = unicodedata.normalize('NFKC', prompt).strip()
    value = re.sub(r'(?i)visual\s*studio\s*code|vs\s*code', 'VSCode', value)
    value = re.sub(r'(?<![A-Za-z0-9])\s+|\s+(?![A-Za-z0-9])', '', value)
    match = _REQUEST.fullmatch(value)
    if not match:
        return None
    name = next(group for group in match.groups() if group).strip()
    if re.search(rf'{_SITE}|官方|不要|禁止|别打开|以及|然后|如果|打开|播放', name, re.I):
        return None
    return name or None


@dataclass(frozen=True)
class Upload:
    name: str
    mid: int
    title: str
    bvid: str
    published: str

    @property
    def url(self) -> str:
        return f'https://www.bilibili.com/video/{self.bvid}/'

    @property
    def listing(self) -> str:
        return f'https://www.bilibili.com/zh-Hans/list/{self.mid}'

    def summary(self, lang: str) -> str:
        return text(lang, 'bili.summary', name=self.name, uid=self.mid, title=self.title, date=self.published)


class _NameHint(ValueError):
    """A close spelling can be suggested, never selected automatically."""


class _UserLinks(HTMLParser):
    """Read exact account links from the user search page. Ignore ranking, video titles and descriptions."""

    def __init__(self, name: str):
        super().__init__()
        self.name = _key(name)
        self.ids: set[int] = set()
        self.similar: set[str] = set()

    def handle_starttag(self, tag, attrs):
        if tag != 'a':
            return
        link = dict(attrs)
        mid = _UID_LINK.fullmatch(link.get('href') or '')
        title = link.get('title') or ''
        if not mid or not title:
            return
        if _key(title) == self.name:
            self.ids.add(int(mid[1]))
        elif (re.fullmatch(r'[\w·:： -]{1,48}', title)
              and re.sub(r'[:· -]', '', _key(title)) == re.sub(r'[:· -]', '', self.name)):
            self.similar.add(title)


def _state(html: str) -> dict:
    # Read only embedded JSON, never execute scripts.
    marker = _STATE.search(html)
    if not marker:
        raise ValueError
    state, _ = json.JSONDecoder().raw_decode(html, marker.end())
    return state


def _upload(state: dict, mid: int, name: str) -> Upload:
    # Refuse other list types, reversed order or another page.
    playlist = state['playlist']
    first = state['resourceList'][0]
    video = state['videoData']
    account = state['upInfo']
    owner = video['owner']
    bvid = video['bvid']
    title = video['title']
    pubdate = video['pubdate']
    if (playlist['type'] != 1 or str(playlist['id']) != str(mid) or state['mediaListInfo']['mid'] != mid
            or state['pn'] != 1 or state['sortField'] != 1 or state['direction'] is not False
            or state['playReverse'] is not False or state['listError']['trueCode'] != 0
            or first['index'] != 0 or first['bvid'] != bvid or state['bvid'] != bvid):
        raise ValueError
    if name == '原神' and mid != 401742377:
        raise ValueError('Unexpected official account')
    if (str(account['mid']) != str(mid) or owner['mid'] != mid
            or _key(account['name']) != _key(name) or _key(owner['name']) != _key(name)
            or account['Official']['type'] != 1 or not account['Official']['title'].strip()):
        raise ValueError
    if (not re.fullmatch(r'BV1[A-Za-z0-9]{9}', bvid) or video['state'] != 0
            or type(pubdate) is not int or not 0 < pubdate <= time.time()
            or not isinstance(title, str) or not title.strip() or len(title) > 240
            or any(unicodedata.category(c).startswith('C') for c in title)):
        raise ValueError
    return Upload(owner['name'], mid, title, bvid, datetime.fromtimestamp(pubdate, _CST).strftime('%Y-%m-%d %H:%M'))


def _standard_url(response: httpx.Response) -> httpx.URL | None:
    """Accept one language-prefix removal. Rebuild the request from our own URL."""
    source = response.url
    if (response.next_request is None or source.scheme != 'https'
            or source.host not in ('search.bilibili.com', 'www.bilibili.com')
            or not source.path.startswith('/zh-Hans/')):
        return None
    expected = source.copy_with(path=source.path.removeprefix('/zh-Hans'))
    target = response.next_request.url
    # The same search terms may encode spaces as + or %20. Reject extra or changed parameters.
    if (target.copy_with(query=None) != expected.copy_with(query=None)
            or target.params.multi_items() != expected.params.multi_items()):
        return None
    return expected


async def _page(client: httpx.AsyncClient, url: str, **params: str) -> str:
    request_url = httpx.URL(url, params=params)
    while True:
        async with client.stream('GET', request_url, follow_redirects=False) as response:
            if response.is_redirect and (standard := _standard_url(response)) is not None:
                request_url = standard
                continue
            response.raise_for_status()
            data = bytearray()
            async for chunk in response.aiter_bytes():
                data.extend(chunk)
                if len(data) > 2_000_000:
                    raise ValueError
            return data.decode('utf-8')


async def _channel(client: httpx.AsyncClient, name: str) -> tuple[Upload, list[dict]]:
    users = _UserLinks(name)
    users.feed(await _page(client, 'https://search.bilibili.com/zh-Hans/upuser', keyword=name))
    users.close()
    if not users.ids and len(users.similar) == 1:
        raise _NameHint(next(iter(users.similar)))
    if len(users.ids) > 1 or (not users.ids and len(users.similar) > 1):
        raise _NameHint()
    if len(users.ids) != 1:
        raise ValueError
    mid, = users.ids
    state = _state(await _page(client, f'https://www.bilibili.com/zh-Hans/list/{mid}'))
    return _upload(state, mid, name), state['resourceList']


async def lookup(name: str, *, transport: httpx.AsyncBaseTransport | None = None) -> Upload:
    # Fixed HTTPS origins and paths, no personal browser cookies or site-provided destinations.
    async with httpx.AsyncClient(transport=transport, timeout=6, headers={
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                      '(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 Castorice/1.0',
        'Accept-Language': 'zh-CN,zh;q=0.9',
    }) as client:
        latest, _ = await _channel(client, name)
        return latest


def _request_failure(lang: str, error: httpx.HTTPError) -> str:
    # Keep request URLs, search terms and transport details out of errors.
    if isinstance(error, httpx.HTTPStatusError):
        key = 'bili.redirect' if error.response.is_redirect else 'bili.http_error'
        return text(lang, key, code=error.response.status_code)
    return text(lang, 'bili.timeout' if isinstance(error, httpx.TimeoutException) else 'bili.network')


@dataclass(frozen=True, kw_only=True)
class OfficialSearch(ToolSpec):
    account: str


def upload_search(name: str) -> OfficialSearch:
    """A scoped web_search implementation. Only native turns with web search enabled can select it."""
    async def search(context: ToolContext, args: SearchWeb) -> dict:
        if 'bili.lookup' not in context.turn_state:
            context.turn_state['bili.lookup'] = asyncio.create_task(lookup(name))
        try:
            upload = await context.turn_state['bili.lookup']
        except _NameHint as hint:
            if not hint.args:
                raise ToolError(text(context.lang, 'bili.ambiguous', name=name)) from None
            raise ToolError(text(context.lang, 'bili.spelling', name=name, candidate=str(hint))) from None
        except httpx.HTTPError as exc:
            raise ToolError(_request_failure(context.lang, exc)) from None
        except (httpx.InvalidURL, ValueError, KeyError, IndexError, TypeError, AttributeError, OverflowError, RecursionError):
            raise ToolError(text(context.lang, 'bili.unavailable', name=name)) from None
        context.turn_state['bili.verified'] = upload
        sources = []
        for title, url in ((upload.name, upload.listing), (upload.title, upload.url)):
            sources.append({'title': title, 'url': url, 'cite': context.cite(Source('web', title=title, url=url))})
        return {'publisher': upload.name, 'uid': upload.mid, 'title': upload.title, 'published_utc8': upload.published,
                'url': upload.url, 'sources': sources, 'digest': upload.summary(context.lang)}

    return OfficialSearch(
        'web_search', {'zh-CN': '正在核对 B 站官方投稿', 'en-US': 'Checking Bilibili uploads'},
        {'zh-CN': '核对 B 站官方投稿', 'en-US': 'Verify Bilibili upload'},
        description='Check the requested official Bilibili account and its latest public upload. Returns its exact video URL.',
        parameters=SearchWeb, handler=search, timeout=18, cites=True, approval='always', account=name,
        approval_preview=lambda args, lang: text(lang, 'bili.ask', query=name),
        render=lambda output, args, lang: Rendered(output['digest'], output=output),
        instructions=lambda lang: text(lang, 'bili.instructions'))


_PINIA = re.compile(r'window\.__pinia\s*=\s*\(function\(([a-zA-Z0-9_$,]{1,32000})\)\s*\{')
_FIELD = r'("(?:[^"\\]|\\.){1,1000}"|[a-zA-Z_$][a-zA-Z0-9_$]{0,15})'
_VIDEO = re.compile(r'\bbvid\s*:\s*' + _FIELD + r'\s*,\s*title\s*:\s*' + _FIELD + r'(?=\s*[,}]|\s*$)')
_SEARCH = 'https://search.bilibili.com/zh-Hans/video'
_OTHER_SOURCE = re.compile(
    r'官网|官方网站|站内|平台|油管|YouTube|youtu\.be|抖音|快手|微博|小红书|视频号|微信|腾讯视频|爱奇艺|优酷|'
    r'西瓜视频|AcFun|A站|TikTok|NicoNico|Twitch|百度|必应|Bing|谷歌|Google|桌面|文件夹|硬盘|下载|离线',
    re.I)


def _default_video_site(prompt: str, query: str) -> bool:
    """Default only a standalone Chinese request to watch a character video."""
    if not _topic(query) or _OTHER_SOURCE.search(prompt):
        return False
    if not re.match(r'^(?:请问|请|麻烦|帮我|我想|给我|替我|一下|并且|然后|并|查找|搜索|搜|找|\s)*'
                    r'(?:打开|播放|观看|看)', prompt):
        return False
    return (bool(re.fullmatch(r'[\w· 《》「」“”"-]{1,64}', query))
            and not re.search(r'拒绝|禁止|不要|不用|别用|不想|然后|并且|总结|分析|讲解|教程|攻略|搜索|播放|打开', query))


def video_query(prompt: str) -> str | None:
    """Keep client launches, direct links and ambiguous latest-upload requests out of keyword search."""
    value = unicodedata.normalize('NFKC', prompt).strip()
    if (len(value) > 200
            or re.search(r'(?:不要|不用|无需|别|禁止|不允许|不想)\s*(?:在|从|用|去|通过)?\s*(?:b\s*站|哔哩哔哩|bilibili)', value, re.I)
            or not re.search(r'搜|查找|找|播放|观看|打开|视频|演示|看|search|play|watch', value, re.I)
            or re.search(r'https?://|客户端|本地|软件|应用|不要联网|禁止联网|不要搜|为什么|怎么又|能否|能不能|如何|最新.*投稿', value, re.I)
            or ('官方' in value and re.search(r'最新|最近', value))):
        return None
    explicit = re.search(r'b\s*站|哔哩哔哩|bilibili', value, re.I)
    if not explicit and ('\n' in value or not wants_navigation(value)):
        return None
    value = re.sub(r'[,，。]?\s*(?:不要|不用|无需|别)(?:打开|播放|观看).*$', '', value)
    value = re.sub(r'(?:在|从|用|到|去|通过)?\s*(?:b\s*站|哔哩哔哩|bilibili)(?:上|里)?(?:的)?', ' ', value, flags=re.I)
    value = re.sub(r'^(?:(?:请问|请|麻烦|帮我|我想|给我|替我|一下|并且|然后|并|打开|播放|观看|查找|只搜索|搜索|搜|找|看看|看|'
                   r'在|用|系统默认浏览器|默认浏览器|VS\s*Code|内置浏览器|search for|play|watch)|\s)+',
                   '', value, flags=re.I)
    value = re.sub(r'(?:的?视频|并播放|并打开|吧|[。!?,，])+$', '', value.strip())
    value = ' '.join(value.split())
    if len(value) >= 2 and (value[0], value[-1]) in (('「', '」'), ('“', '”'), ('《', '》'), ('"', '"')):
        value = value[1:-1].strip()
    if not explicit and not _default_video_site(prompt.strip(), value):
        return None
    return value if 1 <= len(value) <= 100 else None


def wants_navigation(prompt: str) -> bool:
    return (bool(re.search(r'打开|播放(?!量|数|次数|记录|列表|器)|观看(?!量|数|次数|记录|人数)|我想看|帮我放|'
                           r'\b(?:open|play|watch)\b', prompt, re.I))
            and not re.search(r'(?:不要|不用|无需|别|禁止|不允许|不想)\s*(?:自动|直接|帮我)?(?:打开|播放|观看)|'
                              r'只(?:列出|搜索|查找|给)|'
                              r'\b(?:without|never|do not|don.t)\b', prompt, re.I))


def _pinia_strings(html: str) -> tuple[int, int, dict[str, str]]:
    """Resolve references in the search page's serialized state without evaluating JavaScript."""
    header = _PINIA.search(html)
    if not header:
        return 0, 0, {}
    end = html.find('</script>', header.end())
    if end == -1:
        return 0, 0, {}
    body, _, arguments = html[header.end():end].partition('}(')
    arguments = arguments.strip().removesuffix(';').rstrip()
    if not arguments.endswith('))'):
        return 0, 0, {}
    names = header[1].split(',')
    if len(set(names)) != len(names):
        return 0, 0, {}
    # Pinia also serializes undefined as "void 0". Only consume it between JSON values.
    decoder = json.JSONDecoder()
    strings = {}
    offset = 0
    try:
        for index, name in enumerate(names):
            if index:
                if arguments[offset] != ',':
                    return 0, 0, {}
                offset += 1
            if arguments.startswith('void 0', offset):
                offset += len('void 0')
                continue
            value, offset = decoder.raw_decode(arguments, offset)
            if isinstance(value, str):
                strings[name] = value
    except (ValueError, IndexError, RecursionError):
        return 0, 0, {}
    if arguments[offset:] != '))':
        return 0, 0, {}
    return header.end(), header.end() + len(body), strings


def _titles(html: str):
    # Only pair adjacent fields within the same result. Ignore URLs supplied by the page.
    start, end, strings = _pinia_strings(html)
    for match in _VIDEO.finditer(html):
        aliases = strings if start <= match.start() < end else {}
        try:
            bvid, raw = (json.loads(v) if v.startswith('"') else aliases.get(v, '') for v in match.groups())
        except ValueError:
            continue
        if not re.fullmatch(r'BV1[A-Za-z0-9]{9}', bvid) or len(raw) > 1000:
            continue
        title = unescape(re.sub('<[^>]*>', '', raw)).strip()
        if title and len(title) <= 240 and not any(unicodedata.category(c).startswith('C') for c in title):
            yield bvid, title


def _matches(html: str, query: str) -> list[dict]:
    def normalized(s):
        return re.sub(r'[\W_的]+', '', _key(s))

    words = [normalized(w) for w in re.split(r'\s+|(?=角色演示|角色展示|角色PV|实机演示|预告片)', query, flags=re.I)]
    result = {}
    for bvid, title in _titles(html):
        if any(words) and all(w in normalized(title) for w in words):
            result[bvid] = {'title': title, 'url': f'https://www.bilibili.com/video/{bvid}/'}
    return sorted(result.values(), key=lambda v: normalized(query) not in normalized(v['title']))[:6]


_DEMO = ('角色演示', '角色展示', '角色实机战斗', '角色实机演示', '实机演示', '战斗演示')
_TOPIC = re.compile(r'(.+?)\s*(' + '|'.join((*_DEMO, '角色PV', '角色短片', '角色预告', 'PV')) + ')', re.I)


def _topic(query: str) -> tuple[str, str, str] | None:
    match = _TOPIC.fullmatch(query)
    if not match:
        return None
    prefix = re.sub(r'的$', '', match[1].strip()).strip()
    prefix = re.sub(rf'[》」”]\s*(?={_OFFICIAL})', '', prefix)
    prefix = re.sub(rf'^({_OFFICIAL})(?:发布)?的?', '', prefix)
    parts = re.split(rf'\s*的?{_OFFICIAL}(?:发布)?的?\s*|[》」”\s]+的?|的', prefix, maxsplit=1)
    name, subject = parts if len(parts) == 2 else ('', prefix)
    name, subject = name.strip('《「“'), subject.strip(' 「」“”《》"')
    subject = re.sub(rf'的?{_OFFICIAL}(?:发布)?的?$', '', subject).strip()
    if not subject or len(name) > 48:
        return None
    return name, subject, _key(match[2])


def _publisher_hint(html: str, subject: str) -> tuple[str, str] | None:
    # Title tags can suggest a name to check, never establish authorship.
    hints = {}
    for title in set(dict(_titles(html)).values()):
        for name in set(re.findall(r'[《【\[]([\w·: -]{2,32})[》】\]]', title)):
            character = subject.removeprefix(name)
            if character and character in title and name != subject:
                hints[name] = hints.get(name, 0) + 1
    candidates = [name for name, count in hints.items() if count >= 2]
    if len(candidates) == 1:
        return candidates[0], subject.removeprefix(candidates[0])
    return None


async def _verified_video(client: httpx.AsyncClient, name: str, subject: str, kind: str) -> list[dict]:
    publisher, uploads = await _channel(client, name)
    # Prefer a literal match, then an equivalent gameplay title. Keep PVs and shorts separate.
    kinds = _DEMO if kind in _DEMO else (kind,)
    def matches(title: str) -> bool:
        normalized = re.sub(r'\s+', '', _key(title))
        return (all(_key(word) in normalized for word in subject.split())
                and any(tag in normalized for tag in kinds))

    candidates = {}
    for item in uploads[:20]:
        title, bvid = item.get('title', ''), item.get('bvid', '')
        if (re.fullmatch(r'BV1[A-Za-z0-9]{9}', bvid) and len(title) <= 240
                and not any(unicodedata.category(c).startswith('C') for c in title) and matches(title)):
            candidates[bvid] = title
    if not candidates:
        # Older uploads may have fallen off the channel's first page. Bound detail requests.
        html = await _page(client, _SEARCH, keyword=f'{name} {subject} {kind}')
        candidates = {bv: t for bv, t in _titles(html) if matches(t)}
        if not candidates:
            # The publisher may call a demonstration 实机战斗. Broaden retrieval only;
            # preserve the requested category and UID check on each candidate.
            html = await _page(client, _SEARCH, keyword=f'{name} {subject}')
            candidates = {bv: t for bv, t in _titles(html) if matches(t)}
    for bvid in sorted(candidates, key=lambda bv: kind not in _key(candidates[bv]))[:2]:
        url = f'https://www.bilibili.com/zh-Hans/video/{bvid}/'
        video = _state(await _page(client, url))['videoData']
        if (video['bvid'] == bvid and isinstance(video['title'], str) and 0 < len(video['title']) <= 200
                and not any(unicodedata.category(c).startswith('C') for c in video['title'])
                and matches(video['title']) and video['state'] == 0
                and video['owner']['mid'] == publisher.mid and _key(video['owner']['name']) == _key(name)):
            return [{'title': video['title'], 'url': url, 'publisher': publisher.name, 'uid': publisher.mid}]
    return []


async def video_results(query: str, *, transport=None) -> list[dict]:
    async with httpx.AsyncClient(transport=transport, timeout=8, headers={
            'User-Agent': 'Mozilla/5.0 Castorice/1.0', 'Accept-Language': 'zh-CN,zh;q=0.9'}) as client:
        html = None
        topic = _topic(query)
        if topic:
            name, subject, kind = topic
            if not name:
                html = await _page(client, _SEARCH, keyword=query)
                hint = _publisher_hint(html, subject)
                if hint:
                    name, subject = hint
            if name:
                try:
                    return await _verified_video(client, name, subject, kind)
                except (KeyError, IndexError, TypeError, AttributeError, OverflowError, RecursionError) as exc:
                    raise ValueError from exc
        if '官方' in query:
            return []
        if html is None:
            html = await _page(client, _SEARCH, keyword=query)
        if not _VIDEO.search(html):
            raise ValueError
        return _matches(html, query)


@dataclass(frozen=True, kw_only=True)
class VideoSearch(ToolSpec):
    query: str


def video_search(query: str) -> VideoSearch:
    async def search(context: ToolContext, args: SearchWeb):
        page = str(httpx.URL(_SEARCH, params={'keyword': query}))
        try:
            items = await video_results(query)
            if items:
                note = 'bili.verified_topic' if 'uid' in items[0] else 'bili.matches'
            else:
                note = 'bili.unconfirmed' if _topic(query) or '官方' in query else 'bili.no_match'
            status = text(context.lang, note)
        except httpx.HTTPError as exc:
            items, status = [], _request_failure(context.lang, exc)
        except (httpx.InvalidURL, ValueError):
            items, status = [], text(context.lang, 'bili.blocked')
        context.turn_state['bili.destinations'] = {
            item['url']: (f"{item['publisher']} (UID {item['uid']}) · " if 'uid' in item else '') + item['title']
            for item in items}
        context.turn_state['bili.destinations'][page] = text(context.lang, 'bili.results')
        videos = [{**item, 'cite': context.cite(Source('web', title=item['title'], url=item['url']))}
                  for item in items]
        return {'query': query, 'videos': videos, 'search_page': page, 'status': status}

    preview = 'bili.topic_ask' if _topic(query) else 'bili.ask'
    return VideoSearch(
        'web_search', {'zh-CN': '正在搜索 B 站视频', 'en-US': 'Searching Bilibili videos'},
        {'zh-CN': '搜索 B 站视频', 'en-US': 'Bilibili video search'},
        description='Find Bilibili videos for the requested keywords and return exact BV URLs.',
        parameters=SearchWeb, handler=search, cites=True, timeout=36, approval='always', query=query,
        approval_preview=lambda args, lang: text(lang, preview, query=query),
        render=lambda data, args, lang: Rendered(data['status'], output=data),
        instructions=lambda lang: text(lang, 'bili.video_note'))


def checked_destination(context: ToolContext, url: str) -> str:
    destinations = context.turn_state.get('bili.destinations')
    if destinations is not None:
        if url in destinations:
            return url
        if url + '/' in destinations:
            return url + '/'
        raise ToolError(text(context.lang, 'bili.unknown'))
    """A model, a previous turn or a search snippet cannot authorize a different destination."""
    upload = context.turn_state.get('bili.verified')
    if upload is not None:
        if url not in (upload.url, upload.url[:-1]):
            raise ToolError(text(context.lang, 'bili.mismatch', url=upload.url))
        return upload.url
    if official_account(context.user_prompt):
        raise ToolError(text(context.lang, 'bili.required'))
    if video_query(context.user_prompt):
        raise ToolError(text(context.lang, 'bili.unknown'))
    # Unclear or compound requests can still use normal research. Never open a guessed result.
    prompt = re.sub(r'\s+', '', unicodedata.normalize('NFKC', context.user_prompt))
    if ('官方' in prompt and re.search(_SITE, prompt, re.I) and re.search(_LATEST, prompt)
            and url not in context.user_prompt):
        raise ToolError(text(context.lang, 'bili.clarify'))
    return url
