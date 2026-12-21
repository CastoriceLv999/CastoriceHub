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


def paint(view, pixel_width, scale, theme, hover='', opacity=255, icon_for=None):
    """Return a premultiplied-ready RGBA image and a pixel hit map."""
    slot = view.slot
    # Keep the protocol's original seat. Fully transparent pixels outside
    # the compact surface don't take part in Win32 hit testing.
    width = min(300, pixel_width / scale - 32)
    height = view.height
    dark = theme == 'dark'
    fg, muted = ('#FAFAFC', '#C2C5CF') if dark else ('#20232D', '#555D6D')
    soft = '#464955' if dark else '#E5E8EF'
    accent = '#C3CEFF' if dark else '#465992'
    warning = '#FFD191' if dark else '#865011'
    rule = (127, 132, 152, 104) if dark else (169, 177, 193, 108)
    top, bottom = (
        ((51, 53, 61, 185), (34, 37, 45, 198)) if dark else ((255, 255, 255, 218), (245, 246, 249, 205))
    )
    factor = max(1, round(3 / scale))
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
    ImageDraw.Draw(mask).rounded_rectangle(rect(0, 0, width, height), p(12), fill=255)
    image.paste(gradient.resize(size), (0, 0), mask)
    d = ImageDraw.Draw(image)
    d.rounded_rectangle(
        rect(0, 0, width, height),
        p(12),
        outline=(140, 145, 161, 94) if dark else (155, 165, 181, 85),
        width=p(1),
    )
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
        text(x + w / 2, y + h / 2, label, sz, fg if hover == key else muted, False, True)

    multi = len(slot.targets) > 1
    selected = slot.targets[view.index or 0]
    name = selected[0] if not multi or view.index is not None else '请选择启动目标'

    def draw_app(target, x, y, side):
        art = icon_for(target) if target and icon_for else None
        if art is not None:
            dim = p(side)
            image.alpha_composite(art.resize((dim, dim), Image.Resampling.LANCZOS), (p(x), p(y)))
            return
        # A small neutral window glyph is reserved for unresolved/missing icons.
        box(x, y, side, side, side * 0.28, soft)

        def stroke(points):
            line([(x + a * side / 40, y + b * side / 40) for a, b in points], muted, max(1.15, side / 24))

        stroke([(22, 11), (10, 11), (10, 30), (29, 30), (29, 19)])
        stroke([(18, 22), (30, 10), (23, 10)])
        stroke([(30, 10), (30, 17)])

    resolved = not multi or view.index is not None
    draw_app(selected if resolved else None, 12, 12, 31)
    text(52, 18, name, 14, fg, True, limit=width - 139 if resolved else width - 90)
    subtitle = '申请授权并启动' if slot.provisional else '请求启动应用'
    if not resolved:
        subtitle = f'找到 {len(slot.targets)} 个匹配应用'
    if view.always:
        subtitle = '仅此配对 · 当前版本'
    text(52, 36, subtitle, 11, warning if view.always else muted, limit=width - 137)
    if resolved:
        dx = width - 83
        hit('detail', dx, 13, 47, 28)
        if hover == 'detail':
            box(dx, 13, 47, 28, 7, soft)
        text(dx + 17, 27, '收起' if view.detail else '详情', 11, muted, center=True)
        v = -1 if view.detail else 1
        line([(dx + 32, 27 - 1.7 * v), (dx + 35.5, 27 + 1.7 * v), (dx + 39, 27 - 1.7 * v)], muted, 1.25)
    hit('close', width - 35, 13, 27, 28)
    if hover == 'close':
        box(width - 35, 13, 27, 28, 7, soft)
    line([(width - 25.5, 23), (width - 17.5, 31)], muted, 1.25)
    line([(width - 25.5, 31), (width - 17.5, 23)], muted, 1.25)
    y = 51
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
            draw_app((title, path), 21, yy + 6, 26)
            text(56, yy + 11, title, 12, fg, True, limit=width - 102)
            text(56, yy + 27, path, 11, muted, limit=width - 102)
            cx = width - 32
            d.ellipse(rect(cx - 7, yy + 12, 14, 14), outline=accent if view.index == idx else muted, width=p(1))
            if view.index == idx:
                d.ellipse(rect(cx - 4, yy + 15, 8, 8), fill=accent)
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
        for value in ('启动目标  ' + selected[0], '目标路径  ' + selected[1], slot.footer):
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
        mw = min(225, width - 24)
        mx = width - 12 - mw
        box(mx, y, mw, 82, 9, '#23262E' if dark else '#FFFFFF', rule)
        for i, key in enumerate(('once', 'always')):
            yy = y + 4 + 37 * i
            hit(key, mx + 4, yy, mw - 8, 37)
            checked = view.always == bool(i)
            if checked or hover == key:
                fill = soft if not checked else ('#373F54' if dark else '#EAF0FF')
                if checked and i:
                    fill = '#504133' if dark else '#FFF1DB'
                box(mx + 4, yy, mw - 8, 37, 6, fill)
            if checked:
                line(
                    [(mx + 12, yy + 18), (mx + 15, yy + 21), (mx + 22, yy + 14)], warning if i else accent, 1.55
                )
            text(mx + 30, yy + 11, '始终允许该应用' if i else '仅允许本次', 12, fg, True)
            text(
                mx + 30,
                yy + 26,
                '仅此配对和当前版本，可在 Hub 撤销' if i else '下次启动仍需确认',
                10,
                muted,
                limit=mw - 37,
            )

    y = height - 42
    line(
        [
            (13, y + 11),
            (19, y + 8),
            (25, y + 11),
            (24, y + 17),
            (22, y + 20),
            (19, y + 22),
            (16, y + 20),
            (14, y + 17),
            (13, y + 11),
        ],
        muted,
        1.2,
    )
    line([(16, y + 15), (18.5, y + 17), (22, y + 13)], muted, 1.15)
    w = 126 if slot.remember else 95
    x = width - w - 12
    brand = 'Castorice Hub' if x >= 162 else 'Hub'
    text(30, y + 15, brand, 11, muted)
    btn('deny', x - 57, y, 50, 31, '拒绝', sz=12)
    disabled = multi and view.index is None or view.menu
    fill, ink = ('#BCCAFA', '#1C2646') if dark else ('#495E9D', '#FFFFFF')
    if view.always:
        fill, ink = ('#F7C88B', '#402B12') if dark else ('#905516', '#FFFFFF')
    if disabled:
        fill, ink = ('#41444F', '#B9BDC9') if dark else ('#DFE2E9', '#626876')
    elif hover == 'approve':
        fill = ('#FFDBA8' if dark else '#794309') if view.always else ('#D0DAFF' if dark else '#394E8D')
    box(x, y, w, 31, 8, fill)
    if not disabled:
        hit('approve', x, y, 95, 31)
    text(x + 47.5, y + 15.5, '始终允许该应用' if view.always else '仅允许本次', 12, ink, True, True)
    if slot.remember:
        hit('menu', x + 95, y, 31, 31)
        if hover == 'menu':
            box(x + 97, y + 2, 27, 27, 6, soft)
        edge = tuple(
            round(a * 0.73 + b * 0.27) for a, b in zip(bytes.fromhex(fill[1:]), bytes.fromhex(ink[1:]))
        )
        line([(x + 95, y + 7), (x + 95, y + 24)], edge, 1)
        v = -1 if view.menu else 1
        line(
            [(x + 106, y + 15.5 - 2 * v), (x + 110, y + 15.5 + 2 * v), (x + 114, y + 15.5 - 2 * v)],
            fg if hover == 'menu' else ink,
            1.45,
        )
    if factor > 1:
        image = image.resize((pixel_width, round(height * scale)), Image.Resampling.LANCZOS)
    if opacity < 255:
        image.putalpha(image.getchannel('A').point(lambda a: a * opacity // 255))
    return image, hits
