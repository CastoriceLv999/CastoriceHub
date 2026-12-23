"""Typed, opt-in host video commands. No model-supplied destinations or player handles."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import re
import time
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, model_validator

from .bilibili import Upload
from .browser_intent import normalized
from .md_protocol import Identifier, StrictBody


Provider = Literal['bilibili', 'mango', 'tencent', 'iqiyi', 'youku', 'yangshipin', 'web']
CONTROL = {'pause': 'video.control', 'play': 'video.control', 'status': 'video.status',
           'fullscreen': 'video.fullscreen', 'exit_fullscreen': 'video.fullscreen'}


class Player(StrictBody):
    id: Identifier
    visible: bool
    providers: list[Provider] = Field(min_length=1, max_length=6)

    @model_validator(mode='after')
    def unique(self):
        if len(self.providers) != len(set(self.providers)):
            raise ValueError('Duplicate provider')
        return self


def provider(url):
    parsed = urlsplit(url)
    host = parsed.hostname
    if (parsed.scheme == 'https' and parsed.netloc == 'www.yangshipin.cn' and parsed.path == '/video'
            and re.fullmatch(r'vid=[A-Za-z0-9]{6,32}&cid=[A-Za-z0-9]{6,32}', parsed.query)):
        return 'yangshipin'
    for domain, path, name in (
        (('www.bilibili.com', 'bilibili.com', 'm.bilibili.com'), r'/video/BV1[A-Za-z0-9]{9}/?', 'bilibili'),
        (('www.mgtv.com',), r'/b/\d+/\d+\.html', 'mango'),
        (('v.qq.com',), r'/x/(?:cover|page)/[\w/-]+\.html', 'tencent'),
        (('www.iqiyi.com',), r'/v_[\w-]+\.html', 'iqiyi'),
        (('v.youku.com',), r'/v_show/id_[\w=-]+\.html', 'youku'),
    ):
        if host in domain and re.fullmatch(path, parsed.path):
            return name
    return 'web'


def handles(player, url):
    return bool(player and player.visible and provider(url) in player.providers)


def is_series(query):
    return bool(re.search(r'\d+[季案集期]', normalized(query)))


def supports_query(player, query):
    q = normalized(query)
    for marker, name in (('芒果', 'mango'), ('大侦探','mango'), ('腾讯视频','tencent'),
                         ('优酷','youku'), ('爱奇艺','iqiyi')):
        if marker in q:
            return name in player.providers
    return True


def search_only(g):
    return bool(g and g.action == 'search' and (is_series(g.query) or re.search('视频|电影|影视', g.query))
                and not re.search('播放|打开|下载|点击|然后|并且', g.query))


def request_key(g):
    if not g:
        return ''
    if g.url:
        return 'video.play' if g.action in ('play', 'open') and provider(g.url) != 'web' else ''
    if g.action == 'watch':
        return 'video.play'
    return CONTROL.get(g.action, '')


class LatestQuery(StrictBody):
    name: str = Field(min_length=1, max_length=48)


class LatestUpload(LatestQuery):
    uid: int = Field(ge=1, le=2**53 - 1)
    title: str = Field(min_length=1, max_length=240)
    bvid: str = Field(pattern=r'^BV1[A-Za-z0-9]{9}$')
    published_unix: int = Field(gt=0)
    verified: Literal[True]
    latest: Literal[True]

    def upload(self, expected):
        if (expected != self.name or self.published_unix > time.time() or not self.title.isprintable()
                or not self.title.strip() or self.name == '原神' and self.uid != 401742377):
            raise ValueError('Unverified publisher or date')
        published = datetime.fromtimestamp(self.published_unix, timezone(timedelta(hours=8)))
        return Upload(self.name, self.uid, self.title, self.bvid, published.strftime('%Y-%m-%d %H:%M'))


class Session(StrictBody):
    player_id: Identifier


class VideoControl(Session):
    action: Literal['play', 'pause']


class Fullscreen(Session):
    enabled: bool
