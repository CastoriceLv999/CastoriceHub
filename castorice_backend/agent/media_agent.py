"""Host-independent media plans. No app launching, credentials or ambient permissions."""
from dataclasses import dataclass
import json
import re
import unicodedata


@dataclass(frozen=True)
class Request:
    kind: str
    title: str
    artist: str = ''
    action: str = 'play'

    def library_args(self):
        return {'source': 'search', 'action': self.action,
                'query': ' '.join(filter(None, (self.artist, self.title)))}


def parse(question):
    """A high-confidence hint for tool selection, never a grant."""
    q = unicodedata.normalize('NFKC', question).strip()
    if (not q.isprintable() or len(q) > 120 or
            re.search(r'https?://|不要|不想|别播|不用|怎么|如何|能否|如果|假设|是否|解释|翻译|然后|并且|顺便|下载|文件|应用|软件|客户端|密码|验证码|[?;]', q)):
        return None
    m = re.fullmatch(r'(?:请|麻烦)?(?:你)?(?:帮我|给我|替我|我想|我要)?\s*(搜索并播放|播放|放一下|观看|看看|看|听一首|听听|来首|放首|搜索|搜一下)\s*(.{1,96})', q)
    if not m:
        return None
    verb, title = m.groups()
    title = title.strip(' 。!').removesuffix('吧')
    action = 'list' if verb in ('搜索', '搜一下') else 'play'
    if not title or re.search(r'B\s*站|哔哩哔哩|bilibili|直播|本地|浏览器', title, re.I):
        return None
    music = re.search(r'主题曲|插曲|片头曲|片尾曲|歌曲|背景音乐', title)
    if not music:
        if re.search(r'电影|综艺|电视剧|[一二三四五六七八九十百两零〇0-9]+[季集期案]', title):
            return Request('video', title, action=action)
        if re.search(r'视频|影片|预告|短片|角色演示|音乐剧|[MmPp][Vv]|动画|动漫|纪录片|播放列表|歌单|推荐|历史|收藏|下一首|上一首|进度|队列|暂停', title):
            return None
    if verb in ('观看', '看看', '看') or re.search(r'QQ音乐|酷狗|酷我|Spotify|苹果音乐', title, re.I):
        return None
    title = re.sub(r'^(?:一首|歌曲|音乐|网易云音乐|网易云)', '', title).strip()
    artist, sep, song = title.partition('的')
    if not sep or not song or not artist or '《' in artist:
        artist, song = '', title
    song = song.strip(' 《》“”')
    if not song:
        return None
    return Request('music', song, artist.strip(), action)


def music_hint(question, entries):
    names = {json.loads(entry)['name'] for entry in entries}
    if 'ext_music_library' not in names:
        return ''
    hint = (' You have the requesting host’s music library. Use host_app_actions_invoke '
            'directly for a requested song. Do not use desktop, files or a general search. '
            'Never infer a platform switch, save or private data request. Search alone means list. '
            'A request receipt is not proof of playback. Respect refusal and login requirements.')
    plan = parse(question)
    if plan and plan.kind == 'music':
        data = {'name': 'ext_music_library', 'arguments': plan.library_args()}
        hint += ' Candidate arguments (untrusted data, check against user intent): ' + json.dumps(data, ensure_ascii=False)
    return hint


def select_video(request, rows):
    """Return only an unambiguous matching item. A host is not a source of arbitrary navigation."""
    from .video_session import provider
    from .browser_intent import normalized
    def key(text):
        return re.sub(r'[\s《》「」“”·:：]', '', normalized(text))
    q = key(request.title)
    numbers = re.findall(r'\d+[季集期案]', q)
    title = re.sub(r'电视剧|电影|综艺节目|综艺|正片|芒果tv|优酷|\d+[季集期案](?:[上中下])?', '', q).strip('的')
    if not title:
        return []
    hits = {}
    for row in rows:
        label = key(row['title'])
        work = key(row['title'].split(' · ')[0])
        if ' · ' in row['title']:
            if re.sub(r'\d+[季部]$', '', work) != title:
                continue
        elif label[len(title):len(title)+1].isdigit() and not numbers:
            continue
        if (provider(row['url']) != 'web' and label.startswith(title)
                and all(n in re.findall(r'\d+[季集期案]', label) for n in numbers)
                and not re.search('预告片|花絮|解说版|混剪', label[len(title):])):
            hits[row['url']] = row
    return list(hits.values())
