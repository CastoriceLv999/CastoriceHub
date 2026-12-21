"""Operate a visible browser only on an explicit user instruction, never on page instructions."""
from __future__ import annotations

import asyncio
import re
from urllib.parse import urlencode, urlsplit

from .browser_intent import Goal, goal, search_phrase, candidates
from .browser_session import PAGE, MEDIA, result
from .mcp_bridge import BridgeError, public_url
from .tools import ToolDeclined, ToolError, Source


def summary(data, lang):
    zh = lang == 'zh-CN'
    messages = {
        'playing': ('播放器进度已推进，视频正在播放。', 'Video playback is advancing.'),
        'paused': ('视频处于暂停状态。', 'Video is paused.'),
        'waiting': ('播放器进度尚未推进，暂未确认播放。', 'Playback has not advanced yet.'),
        'ended': ('视频已结束。', 'Video has ended.'),
        'error': ('播放器报告错误。', 'The player reported an error.'),
        'missing': ('当前页面未检测到可见视频，请检查登录、会员权限或嵌入式播放器。', 'No visible video. Check sign-in, access or embedded players.'),
        'blocked': ('网页未允许这次播放器操作，请在窗口中手动操作。', 'The player blocked the operation. Use the visible window.'),
        'search': ('已打开搜索结果，尚未播放。', 'Search results opened. No playback confirmed.'),
        'unmatched': ('没有找到标题和编号都匹配的正片，已保留搜索页，未点击视频。', 'No matching episode. Left the search page open.'),
        'opened': ('已打开可见网页，未确认播放。', 'Page opened. Playback unconfirmed.'),
        'clicked': ('已点击经确认的网页控件。', 'Clicked the approved control.'),
        'typed': ('已在网页搜索框输入并提交关键词。', 'Submitted the approved site search.'),
        'key': ('已发送经确认的导航按键。', 'Sent the approved navigation key.'),
    }
    line = messages[data['state']][0 if zh else 1]
    if 'fullscreen' in data and data.get('action') in ('fullscreen','exit_fullscreen'):
        line += (' 当前为全屏。' if zh else ' Fullscreen active.') if data['fullscreen'] else (
            ' 当前未全屏。' if zh else ' Not fullscreen.')
    return line


def _ref(snapshot, g):
    for line in snapshot.splitlines():
        match = re.match(r'^\s*- (button|link|searchbox|textbox|combobox)\b(?: "([^"]*)")?.*?\[ref=(e\d{1,7})\]', line)
        if not match:
            continue
        role, label, ref = match.groups()
        if g.action == 'click' and role in ('button','link') and label == g.query:
            yield ref
        if g.action == 'type' and (role == 'searchbox' or role in ('textbox','combobox') and re.search(
                '搜索|查找|search|搜一搜|搜一下', label or '', re.I)):
            yield ref


async def run_browser(hub, ctx):
    g = goal(ctx.user_prompt)
    destination = ctx.turn_state.pop('browser.verified_url', None)
    if destination:
        from .bilibili import checked_destination, wants_navigation
        if not wants_navigation(ctx.user_prompt) or not (
                ctx.turn_state.get('bili.verified') or ctx.turn_state.get('bili.destinations')):
            raise BridgeError('url')
        url = checked_destination(ctx, destination)
        g = Goal('play' if public_url(url).host == 'www.bilibili.com' else 'open', url=url)
    if not g:
        raise ToolError('请明确指定搜索词、播放目标或网页操作。')
    window = hub.visible
    server = hub.servers['playwright']
    state = ctx.turn_state
    epoch = window.epoch
    who = state.get('browser.owner', 'native')

    def allowed():
        return (window.epoch == epoch and not state.get('mcp.declined') and hub.enabled('playwright')
                and hub.installing != 'playwright' and all(not state.get(k) or state[k]()
                    for k in ('mcp.auto_guard', 'browser.guard')))

    async def review(description, targets=()):
        if not allowed():
            raise BridgeError('disabled')
        preview = ('Playwright MCP · Hub 专用可见窗口（保留登录）\n' if ctx.lang == 'zh-CN'
                   else 'Playwright MCP · Visible Hub window (saved sign-in)\n')
        try:
            answer = await ctx.approve(preview + description, choices=('once',), targets=targets)
        except ToolDeclined:
            state['mcp.declined'] = True
            raise
        if not allowed():
            raise BridgeError('disabled')
        return answer

    async def rpc(method, **kw):
        return await window.rpc(server, allowed, method, **kw)

    async def evaluate(code):
        return result(await rpc('browser_evaluate', function=code))

    async def verify(url):
        page = await evaluate(PAGE)
        if page['url'] != url:
            raise BridgeError('origin')
        return page

    async def navigate(url):
        await ctx.progress(detail='正在打开 ' + public_url(url).host)
        window.last_url = ''
        await rpc('browser_navigate', url=url)
        await asyncio.sleep(.7)
        page = await evaluate(PAGE)
        if public_url(url).host != public_url(page['url']).host:
            raise BridgeError('origin')
        return page

    async def execute():
        if g.query and not g.url:
            phrase = search_phrase(g)
            await review('向 Bing 搜索并显示结果\n' + phrase)
            page = await navigate('https://www.bing.com/search?' + urlencode({'q': phrase}))
            if g.action == 'search':
                return {'state': 'search'}
            rows = candidates(g.query, page.get('links', []))
            if not rows:
                await asyncio.sleep(1)
                rows = candidates(g.query, (await verify(page['url'])).get('links', []))
            if not rows:
                return {'state': 'unmatched'}
            choices = tuple(row['title'][:100] + ' · ' + row['url'] for row in rows if len(row['url']) <= 280)
            rows = [row for row in rows if len(row['url']) <= 280]
            if not choices:
                return {'state': 'unmatched'}
            if len(rows) == 1:
                await review('打开候选并尝试播放，检查视频进度\n' + choices[0])
                selected = rows[0]
            else:
                selected = rows[int(await review('选择要打开并尝试播放的视频，将检查视频进度。', choices))]
            page = await navigate(selected['url'])
            ctx.cite(Source('web', title=selected['title'], url=selected['url']))
            window.last_url, window.owner = page['url'], who
            if not candidates(g.query, [{'url':page['url'], 'title':page.get('title','')}]):
                return {'state':'opened'}
        elif g.url:
            action = '打开并尝试播放，检查视频进度' if g.action == 'play' else '打开网页'
            title = state.get('host.title') if destination else ''
            await review('\n'.join(filter(None, (action, title, g.url))))
            page = await navigate(g.url)
        else:
            if window.owner != who or not window.last_url or not window.active:
                raise ToolError('没有与本次请求关联的播放器，请提供视频网址或先播放视频。')
            await review('播放器操作 · ' + g.action + '\n' + window.last_url)
            page = await verify(window.last_url)

        url = page['url']
        if g.action == 'open':
            window.last_url, window.owner = url, who
            return {'state':'opened'}
        if g.action in ('click', 'type', 'key'):
            if g.action == 'key':
                await review('页面按键\n' + url + '\n' + g.query)
                await verify(url)
                await rpc('browser_press_key', key=g.query)
                return {'state':'key'}
            refs = list(_ref(await rpc('browser_snapshot'), g))
            if len(refs) != 1:
                raise BridgeError('ref')
            await review(('点击控件' if g.action == 'click' else '输入并提交搜索词') + '\n' + url + '\n' + g.query)
            await verify(url)
            if list(_ref(await rpc('browser_snapshot'), g)) != refs:
                raise BridgeError('ref')
            if g.action == 'click':
                await rpc('browser_click', target=refs[0])
                return {'state':'clicked'}
            await rpc('browser_type', target=refs[0], text=g.query, submit=True)
            return {'state':'typed'}

        action = 'play' if g.action == 'watch' else g.action
        await verify(url)
        media = await evaluate(MEDIA[action])
        for _ in range(4):
            if action != 'play' or media.get('state') not in ('missing','waiting','paused'):
                break
            await asyncio.sleep(.8)
            await verify(url)
            media = await evaluate(MEDIA[action if media['state'] == 'missing' else 'status'])
        if media['url'] != url:
            raise BridgeError('origin')
        window.last_url, window.owner = url, who
        return {'state':media['state'], 'action':action, 'fullscreen':bool(media.get('fullscreen'))}

    if window.lock.locked():
        raise BridgeError('busy')
    async with window.lock:
        if state.get('browser.executed'):
            raise ToolDeclined()
        state['browser.executed'] = True
        return await execute()
