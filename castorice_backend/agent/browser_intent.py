"""Small deterministic grammar shared by the chooser, paired clients and Playwright."""
from __future__ import annotations

from dataclasses import dataclass
import re
import unicodedata
from urllib.parse import urlsplit

from .mcp_bridge import public_url, BridgeError


@dataclass(frozen=True)
class Goal:
    action: str
    query: str = ''
    url: str = ''


def goal(prompt: str) -> Goal | None:
    raw = prompt.strip()
    if not raw or len(raw) > 1200 or not raw.isprintable():
        return None
    instruction = re.sub(r'https://[^\s，。；<>"]+', 'URL', raw, flags=re.I)
    if (len(instruction) > 320 or
            re.search(r'不要|禁止|不想|不用|别|不允许|不要联网|离线|本地|客户端|怎么|能否|能不能|如何|为什么|'
                      r'假如|如果|是否|[?？]|代码|脚本|密码|验证码|音乐|歌曲|B\s*站|哔哩哔哩|bilibili|'
                      r'\b(?:never|without|do not|how to|don.t)\b', instruction, re.I)):
        return None
    value = re.sub(r'^(?:(?:请|麻烦|帮我|替我|给我|我想|直接|一下|用(?:可见|内置)?浏览器|用\s*Playwright(?: MCP)?|please\b)\s*)+', '', raw, flags=re.I)
    value = value.strip(' 。！!')
    controls = {'暂停播放': 'pause', '暂停视频': 'pause', '继续播放': 'play', '恢复播放': 'play',
                '播放视频': 'play', '全屏播放': 'fullscreen', '视频全屏': 'fullscreen',
                '退出全屏': 'exit_fullscreen', '检查播放状态': 'status', '视频播放状态': 'status',
                'pause video': 'pause', 'resume video': 'play', 'video status': 'status'}
    controls.update({'暂停当前视频':'pause', '继续播放视频':'play', '恢复视频播放':'play',
                     '进入视频全屏':'fullscreen', '退出视频全屏':'exit_fullscreen',
                     '查询视频播放状态':'status', '检查视频播放状态':'status'})
    if value.lower() in controls:
        return Goal(controls[value.lower()])
    urls = re.findall(r'https://[^\s，。；<>"]+', value, re.I)
    if urls:
        if len(urls) != 1:
            return None
        try:
            url = str(public_url(urls[0]))
        except BridgeError:
            return None
        rest = value.replace(urls[0], '').strip(' ，,。')
        if re.fullmatch(r'(?:打开|访问)?\s*(?:并|然后)?(?:播放|观看)(?:该)?(?:视频|页面)?|play', rest, re.I):
            return Goal('play', url=url)
        match = re.fullmatch(r'(?:在|打开|访问)?[\s，,]*(?:并|然后)?(点击|搜索|按下)\s*(.{1,96})', rest)
        if match:
            verb, text = match.groups()
            text = text.strip(' “”"「」')
            if not text:
                return None
            if verb == '按下' and text not in ('ArrowDown', 'ArrowUp', 'PageDown', 'PageUp', 'Escape', 'Home', 'End'):
                return None
            return Goal({'点击': 'click', '搜索': 'type', '按下': 'key'}[verb], text, url)
        if re.fullmatch(r'打开|访问|open', rest, re.I):
            return Goal('open', url=url)
        return None
    match = re.fullmatch(r'(?:(?:搜索|搜|查找|找到|打开|找一下|找|search for)\s*(?:并且|并|然后|再|and)?)?'
                         r'\s*(?:播放|观看|play\b|watch\b)\s*(.{2,128})', value, re.I)
    if match:
        q = match[1].strip(' 《》“”「」"')
        if (not q or re.search(r'https?:|文件|列表|播放量|记录|视频号|\.mp[34]|[\\;；]|然后|并且|顺便|总结|下载|'
                               r'^[器量数]|^(?:当前|这个|上一个|下一集|下一个|上一集)$', q, re.I)):
            return None
        return Goal('watch', q)
    m = re.fullmatch(r'(?:在浏览器中|在网页上|网页|浏览器|打开浏览器)?搜索\s*(.{1,128})', value)
    if m:
        return Goal('search', m[1])
    return None


def automation(prompt):
    """Leave ordinary web search and opening URLs on the existing cheap paths."""
    g = goal(prompt)
    return g if g and (g.action not in ('open', 'search') or re.search('可见浏览器|网页上|浏览器中|playwright', prompt, re.I)) else None


def _number(m):
    n = m[1].translate(str.maketrans('零〇一二两三四五六七八九', '001223456789'))
    if '十' in n:
        a, _, b = n.partition('十')
        if a and not a.isdigit() or b and not b.isdigit():
            return m[0]
        n = str(int(a or 1) * 10 + int(b or 0))
    return str(int(n)) + m[2] if n.isdigit() else m[0]


def normalized(s):
    s = re.sub(r'[\W_]+', '', unicodedata.normalize('NFKC', s).casefold())
    return re.sub(r'第?([零〇一二两三四五六七八九十0-9]{1,4})([季集案件期部])', _number, s)


def _season(n):
    if n >= 100 or not n:
        return str(n)
    digits = '零一二三四五六七八九'
    return (digits[n] if n < 10 else (digits[n//10] if n >= 20 else '') + '十' + (digits[n%10] if n%10 else ''))


def search_phrase(g):
    if g.action != 'watch':
        return g.query
    parts = re.fullmatch(r'(.+?)(?:第)?(\d{1,3})季(?:第)?(\d{1,3})(案|集|期)([上中下]?)', normalized(g.query))
    if not parts:
        return g.query + ' 正片'
    title, season, episode, kind, part = parts.groups()
    suffix = ''
    if title in ('大侦探', '明星大侦探') and kind == '案':
        suffix = ' site:mgtv.com/b/'
    return f'{title} 第{_season(int(season))}季 "{int(episode):02d}{kind}"' + (f' {part}' if part else '') + suffix


def candidates(query, rows):
    """Return only supported title matches. Case, episode and issue are not interchangeable."""
    q = normalized(query)
    ids = re.findall(r'\d+[季集案期部]', q)
    title = re.sub(r'\d+[季集案期部]|正片|完整版|全集|视频|芒果tv|爱奇艺|优酷|腾讯视频|^(?:找|搜索)', '', q)
    if re.match(r'^在(?:芒果tv|爱奇艺|腾讯视频|优酷)', q):
        title = title.removeprefix('在')
    part = re.search(r'([上中下])(?:篇|半集|部)?$', title) if ids else None
    if part:
        title = title[:part.start()]
    if not title:
        return []
    result, seen = [], set()
    for row in rows[:120]:
        try:
            url = str(public_url(row['url']))
            label = row['title'].strip()[:180]
        except (KeyError, TypeError, ValueError, AttributeError, BridgeError):
            continue
        parsed = urlsplit(url)
        if (re.search(r'(?:^|/)(?:search|so|results|s)(?:/|$)', parsed.path, re.I)
                or re.search(r'(?:^|\.)(?:bing\.com|baidu\.com|google\.com|search\.[^.]+\.[a-z]+)$', parsed.hostname)
                or re.search(r'https?://|›', label)):
            continue
        name = normalized(label)
        if (not label.isprintable() or url in seen or title not in name
                or any(not re.search(r'(?<!\d)' + x, name) for x in ids)
                or part and part[1] not in name.split(ids[-1])[-1]
                or any(word in name and word not in q for word in
                       ('预告','花絮','解说','片段','混剪','剪辑','抢先看','合集','复盘','reaction','trailer','互动篇','轻量版','超前彩蛋','预览','抢先版','看点','幕后','高能片段'))):
            continue
        host = urlsplit(url).hostname
        platforms = {'芒果tv': 'mgtv.com', '爱奇艺': 'iqiyi.com', '腾讯视频': 'qq.com', '优酷': 'youku.com'}
        def same(domain):
            return host == domain or host.endswith('.' + domain)
        if (title in ('大侦探', '明星大侦探') and any(x.endswith('案') for x in ids)
                and not any(k in q for k in platforms) and not same('mgtv.com')):
            continue
        if any(k in q and not same(d) for k, d in platforms.items()):
            continue
        if same('mgtv.com') and not re.fullmatch(r'/b/\d+/\d+\.html', parsed.path):
            continue
        if same('mgtv.com'):
            # Keep the exact URL in the receipt. Ignore campaign parameters only for de-duplication.
            if parsed.path in seen:
                continue
            seen.add(parsed.path)
        seen.add(url)
        score = 5 * any(same(d) for d in platforms.values()) + 2 * ('正片' in name) + int('上' in name)
        result.append((score, {'url': url, 'title': label}))
    return [item for _, item in sorted(result, key=lambda pair: -pair[0])][:6]
