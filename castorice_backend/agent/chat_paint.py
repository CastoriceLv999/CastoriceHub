"""Draw the narrow Hub approval surface in memory. No document pixels are read."""

from __future__ import annotations

from functools import lru_cache
import os
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont


@lru_cache(maxsize=48)
def font(px, bold):
    folder = Path(os.environ.get('WINDIR', r'C:\Windows')) / 'Fonts'
    for name in (
        ('msyhbd.ttc', 'msyh.ttc', 'simhei.ttf', 'segoeuib.ttf')
        if bold
        else ('msyh.ttc', 'simhei.ttf', 'segoeui.ttf')
    ):
        try:
            return ImageFont.truetype(str(folder / name), px)
        except OSError:
            pass
    raise OSError('No system font available')


def paint(view, pixel_width, scale, theme, hover='', opacity=255):
    """Return a premultiplied-ready RGBA image and a pixel hit map."""
    slot = view.slot
    width = pixel_width / scale
    height = view.height
    dark = theme == 'dark'
    fg, muted = ('#F5F7FF', '#C6D5F5') if dark else ('#152843', '#415984')
    soft = '#445781' if dark else '#D6E5FF'
    top, bottom = (
        ((49, 66, 101, 248), (26, 36, 61, 245)) if dark else ((247, 251, 255, 250), (224, 234, 252, 248))
    )
    factor = max(1, round(2 / scale))
    s = factor * scale

    def p(x):
        return round(x * s)

    def rect(x, y, w, h):
        return (p(x), p(y), p(x + w) - 1, p(y + h) - 1)

    size = (pixel_width * factor, round(height * scale) * factor)
    image = Image.new('RGBA', size)
    gradient = Image.new('RGBA', (1, size[1]))
    gradient.putdata(
        [tuple(round(a + (b - a) * y / size[1]) for a, b in zip(top, bottom)) for y in range(size[1])]
    )
    mask = Image.new('L', size)
    ImageDraw.Draw(mask).rounded_rectangle(rect(0, 0, width, height), p(16), fill=255)
    image.paste(gradient.resize(size), (0, 0), mask)
    d = ImageDraw.Draw(image)
    d.rounded_rectangle(rect(0, 0, width, height), p(16), outline='#819AC5' if dark else '#A0BCE6', width=p(1))
    hits = {}

    def box(x, y, w, h, r, fill, outline=None):
        d.rounded_rectangle(rect(x, y, w, h), p(r), fill=fill, outline=outline, width=max(1, p(1)))

    def line(points, color=muted, weight=1.4):
        d.line([(p(x), p(y)) for x, y in points], fill=color, width=max(1, p(weight)), joint='curve')

    def text(x, y, label, sz=13, color=fg, bold=False, center=False, limit=None):
        face = font(p(sz), bold)
        if limit is not None and face.getlength(label) > p(limit):
            low, high = 0, len(label)
            while high - low > 1:
                mid = (low + high) // 2
                if face.getlength(label[:mid] + '…') > p(limit):
                    high = mid
                else:
                    low = mid
            label = label[:low] + '…'
        d.text((p(x), p(y)), label, font=face, fill=color, anchor='mm' if center else 'lm')

    def hit(key, x, y, w, h):
        hits[key] = (round(x * scale), round(y * scale), round((x + w) * scale), round((y + h) * scale))

    def btn(key, x, y, w, h, label, fill=None, edge=None, sz=13):
        hit(key, x, y, w, h)
        if hover == key:
            fill = soft
        if fill or edge:
            box(x, y, w, h, 9, fill, edge)
        text(x + w / 2, y + h / 2, label, sz, fg, True, True)

    multi = len(slot.targets) > 1
    selected = slot.targets[view.index or 0]
    name = selected[0] if not multi or view.index is not None else '请选择启动目标'
    box(14, 14, 42, 42, 12, '#516DA3' if dark else '#D0DEFA', '#91ACE2')
    # Small outlined window and outward launch arrow.
    line([(38, 29), (26, 29), (26, 44), (42, 44), (42, 36)], fg, 1.8)
    line([(33, 37), (45, 25), (38, 25)], fg, 1.8)
    line([(45, 25), (45, 32)], fg, 1.8)
    text(66, 23, '请求启动应用' if not slot.provisional else '申请授权并启动', 12, muted)
    text(66, 45, name, 16, fg, True, limit=width - 169)
    if not multi or view.index is not None:
        btn('detail', width - 98, 20, 54, 31, '收起' if view.detail else '详情', sz=12)
    hit('close', width - 41, 20, 30, 30)
    if hover == 'close':
        box(width - 41, 20, 30, 30, 8, soft)
    line([(width - 31, 30), (width - 21, 40)])
    line([(width - 31, 40), (width - 21, 30)])
    y = 64
    if multi:
        page = (view.index or 0) // 2 if view.detail else view.page
        page = min(page, (len(slot.targets) - 1) // 2)
        for pos, (title, path) in enumerate(slot.targets[page * 2 : page * 2 + 2]):
            idx = page * 2 + pos
            key = f'candidate:{idx}'
            yy = y + pos * 40
            hit(key, 14, yy, width - 28, 38)
            if view.index == idx or hover == key:
                box(14, yy, width - 28, 38, 7, soft)
            text(21, yy + 11, ('● ' if idx == view.index else '○ ') + title, 12, fg, True, limit=width - 43)
            text(36, yy + 28, path, 11, muted, limit=width - 61)
        if len(slot.targets) > 2 and not view.detail:
            if page:
                btn('prev', 14, y + 81, 60, 28, '上一页', sz=12)
            text(width / 2, y + 95, f'{page + 1} / {(len(slot.targets) + 1) // 2}', 12, muted, center=True)
            if (page + 1) * 2 < len(slot.targets):
                btn('next', width - 74, y + 81, 60, 28, '下一页', sz=12)
        y += 116

    if view.detail:
        # Wrap every character, including unbroken paths. Paginate without eliding.
        flow = []
        face = font(p(12), False)
        for value in (slot.footer, '目标路径  ' + selected[1]):
            current = ''
            for char in value:
                if current and face.getlength(current + char) > p(width - 34):
                    flow.append(current)
                    current = ''
                current += char
            flow.append(current)
        pages = (len(flow) + 3) // 4
        page = min(view.page, pages - 1)
        for i, t in enumerate(flow[page * 4 : page * 4 + 4]):
            text(16, y + 11 + i * 20, t, 12, muted)
        if pages > 1:
            if page:
                btn('prev', 14, y + 81, 60, 28, '上一页', sz=12)
            text(width / 2, y + 95, f'{page + 1} / {pages}', 12, muted, center=True)
            if page + 1 < pages:
                btn('next', width - 74, y + 81, 60, 28, '下一页', sz=12)
    elif view.menu:
        box(14, y, width - 28, 107, 12, '#26375A' if dark else '#F6FAFF', '#718BB6')
        for i, key in enumerate(('once', 'always')):
            yy = y + 5 + 48 * i
            hit(key, 19, yy, width - 38, 48)
            checked = view.always == bool(i)
            if checked or hover == key:
                box(19, yy, width - 38, 48, 9, soft)
            if checked:
                line([(29, yy + 23), (33, yy + 27), (40, yy + 18)], fg, 1.8)
            text(49, yy + 14, '始终允许该应用' if i else '仅允许本次', 13, fg, True)
            text(49, yy + 33, '只记住此配对和当前程序版本' if i else '下次仍需确认', 12, muted)

    y = height - 53
    line([(15, y - 13), (width - 15, y - 13)], '#586E92' if dark else '#B5CBEA', 1)
    line(
        [(16, y + 13), (22, y + 10), (28, y + 13), (27, y + 21), (22, y + 26), (17, y + 21), (16, y + 13)],
        muted,
    )
    text(34, y + 19, 'Hub', 12, muted, True)
    w = 147 if slot.remember else 111
    x = width - w - 14
    btn('deny', x - 72, y, 63, 38, '拒绝', edge='#7D96B9')
    disabled = multi and view.index is None or view.menu
    fill, edge = ('#725436', '#E5BC75') if dark else ('#FFE3BB', '#AE792E')
    if not view.always:
        fill, edge = ('#435B91', '#9AB9F7') if dark else ('#C9DBFF', '#6589D4')
    if disabled:
        fill, edge = ('#334364', '#53658B') if dark else ('#DFE6F2', '#B3C2D6')
    if hover == 'approve' and not disabled:
        fill = '#556CA3' if dark else '#AFCCFF'
    box(x, y, w, 38, 10, fill, edge)
    if not disabled:
        hit('approve', x, y, 111, 38)
    text(
        x + 55,
        y + 19,
        '始终允许该应用' if view.always else '仅允许本次',
        13,
        muted if disabled else fg,
        True,
        True,
    )
    if slot.remember:
        hit('menu', x + 111, y, 36, 38)
        line([(x + 111, y + 6), (x + 111, y + 32)], edge, 1)
        v = -1 if view.menu else 1
        line([(x + 124, y + 18 - 2 * v), (x + 129, y + 18 + 3 * v), (x + 134, y + 18 - 2 * v)], fg, 1.6)
    if factor > 1:
        image = image.resize((pixel_width, round(height * scale)), Image.Resampling.LANCZOS)
    if opacity < 255:
        image.putalpha(image.getchannel('A').point(lambda a: a * opacity // 255))
    return image, hits
