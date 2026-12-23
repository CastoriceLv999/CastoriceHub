"""Provider-independent navigation over one approved host playback snapshot."""
from typing import Literal
import re
from pydantic import Field
from .md_protocol import StrictBody
from .browser_intent import normalized


class Position(StrictBody):
    season: int = Field(ge=0, le=99)
    episode: int = Field(ge=0, le=999)
    part: Literal['', '上', '中', '下'] = ''


class SeriesSession(StrictBody):
    title: str = Field(min_length=1, max_length=96, pattern=r'^[^\r\n]+$')
    kind: Literal['movie', 'series', 'variety']
    provider: Literal['mango', 'youku', 'yangshipin', 'iqiyi', 'tencent']
    current: Position
    target: Position | None = None
    seasons: list[int] = Field(default_factory=list, max_length=99)
    episodes: list[int] = Field(default_factory=list, max_length=999)
    elapsed: int | None = Field(default=None, ge=0, le=86400)


READ = {'get_seasons', 'get_episodes', 'get_sessions'}
READ_TERMS = {'有哪些季':'get_seasons','有哪几季':'get_seasons','查看季列表':'get_seasons',
              '查看选集':'get_episodes','查看剧集':'get_episodes','查看集数':'get_episodes',
              '有哪些集':'get_episodes','有哪些期':'get_episodes','选集':'get_episodes',
              '看到哪了':'get_sessions','看到哪一集了':'get_sessions','当前播放会话':'get_sessions'}


def intent(q):
    if not q.isprintable() or len(q) > 40:
        return ''
    q = re.sub(r'\s+', '', q.strip(' 。！!')).removesuffix('吧')
    q = re.sub(r'^(?:请)?(?:帮我|给我)?', '', q)
    if q in READ_TERMS:
        return READ_TERMS[q]
    q = re.sub('^(?:播放|打开|换到|切换到|切到|换成|换|看|继续看|接着看)', '', q)
    if re.fullmatch('[上下]一?[集期案季]', q):
        return ('next' if q.startswith('下') else 'previous') + ('_season' if q.endswith('季') else '_episode')
    if re.fullmatch(r'(?:第?[0-9一二三四五六七八九十两零〇]{1,3}季)?(?:第?[0-9一二三四五六七八九十两零〇]{1,3}[集期案])?(?:[上中下](?:篇|半部|半集)?)?',q) and q and len(q)>1:
        return 'select'
    return ''


def verify(q, session):
    """Compute independently of the host, including first-episode boundaries."""
    op = intent(q)
    if not op or op in READ or session.kind == 'movie' or not session.target:
        return False
    old = session.current
    s, e, p = old.season, old.episode, ''
    if op.endswith('_episode'):
        if e < 1:
            return False
        e += 1 if op == 'next_episode' else -1
    elif op.endswith('_season'):
        s = max(1, s) + (1 if op == 'next_season' else -1)
        if s < 1:
            return False
        e = 1
    else:
        text = normalized(q)
        season = re.search(r'(\d+)季', text)
        episode = re.search(r'(\d+)[集期案]', text)
        part = re.search(r'([上中下])(?:篇|半部|半集)?(?:吧)?$',text)
        if not (season or episode or part):
            return False
        if season:
            s, e = int(season[1]), 1
            if s < 1:
                return False
        if episode:
            e = int(episode[1])
        if part:
            p = part[1]
    return e > 0 and (s,e,p) == (session.target.season,session.target.episode,session.target.part)


def describe(op, session):
    title = '《' + session.title + '》'
    if op == 'get_sessions':
        c = session.current
        where = (f'第{c.season}季' if c.season else '') + (f'第{c.episode}集' if c.episode else '') + c.part
        elapsed = session.elapsed
        clock = '' if elapsed is None else f' · {elapsed//60}:{elapsed%60:02d}'
        return title + where + clock
    numbers = session.seasons if op == 'get_seasons' else session.episodes
    unit = '季' if op == 'get_seasons' else '期' if session.kind == 'variety' else '集'
    ids = sorted({n for n in numbers if 0 < n <= (99 if unit == '季' else 999)})
    if not ids:
        return title + '暂无已核实的分' + unit + '信息。'
    spans = []
    for n in ids:
        if spans and spans[-1][1] + 1 == n:
            spans[-1][1] = n
        else:
            spans.append([n,n])
    return title + '当前目录可见第' + '、'.join(str(a) if a == b else f'{a}–{b}' for a,b in spans) + unit + '。'
