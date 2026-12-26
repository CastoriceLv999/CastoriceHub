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
    config = getattr(slot, 'config_card', None)
    cloud = getattr(slot,'cloud',None)
    action = getattr(slot,'action',None)
    review = cloud or action
    width = pixel_width / scale if config else min(386 if review else 300, pixel_width / scale - (8 if review else 32))
    height = view.height
    dark = theme == 'dark'
    # Studio already blurs the wallpaper. Composite over that material instead
    # of sampling the desktop or asking the client for arbitrary colours.
    fg, muted = ('#FBFCFF', '#DFE9F6') if dark else ('#111C2C', '#283C54')
    soft = (64, 90, 124, 160) if dark else (174, 202, 230, 170)
    accent = '#BBDDFF' if dark else '#164F87'
    warning = '#FFE0AB' if dark else '#783D07'
    rule = (205, 227, 255, 109) if dark else (43, 79, 120, 102)
    top, bottom = (
        ((22, 36, 57, 135), (13, 26, 46, 159)) if dark else ((238, 246, 255, 158), (218, 233, 249, 144))
    )
    if config:
        top,bottom = ((32,43,68,218),(18,27,49,229)) if dark else ((240,246,255,226),(211,226,248,218))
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
        outline=rule,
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
            fill = ((129, 41, 59, 204) if dark else (255, 201, 207, 203)) if key == 'deny' else soft
        if fill or edge:
            box(x, y, w, h, 9, fill, edge)
        text(x + w / 2, y + h / 2, label, sz, fg if hover == key else muted, False, True)

    if config:
        text(20, 25, config.title, 16, fg, True, limit=width-64)
        hit('close', width-44, 6, 36, 36)
        text(width-26, 23, '×', 20, accent if hover=='close' else muted, False, True)
        line([(20,47),(width-20,47)],rule,1)
        y=65
        for index, label in enumerate(view.lines):
            text(20,y,label,13,accent if index==1 else fg,index==1)
            y+=21
        text(20,height-70,config.footer,11,muted,limit=width-40)
        btn('deny',width-224,height-49,84,33,'拒绝',None,rule)
        btn('approve',width-128,height-49,110,33,'确认更改',
            (86,107,182,218) if dark else (168,198,246,209),rule)
        if factor>1:
            image=image.resize((pixel_width,round(height*scale)),Image.Resampling.LANCZOS)
        return image,hits

    multi = slot.requires_target
    selected = review or slot.targets[view.index or 0]
    name = selected[0] if review or not multi or view.index is not None else '请选择启动目标'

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
    if action:
        draw_app(None,12,12,31)
    elif cloud:
        box(12,12,31,31,9,soft)
        line([(20,31),(17,29),(17,25),(20,23),(22,23),(24,19),(29,18),(33,21),(34,24),
              (37,25),(38,29),(35,32),(33,32)],accent,1.5)
        line([(27,36),(27,26),(23,30),(27,26),(31,30)],accent,1.6)
    else:
        draw_app(selected if resolved else None, 12, 12, 31)
    text(52, 18, name, 14, fg, True, limit=width - 139 if resolved else width - 90)
    subtitle = '申请授权并启动' if slot.provisional else '请求启动应用'
    if cloud:
        subtitle = '仅本次发送 · 可能产生费用'
        model,sep,host = cloud[1].partition(' · ')
        text(14,60,(host+'  ·  '+model if sep else model).replace('\n',' '),12,accent,True,limit=width-28)
    if action:
        subtitle = ('仅此配对 · '+slot.tool_grant if slot.tool_grant else '仅本次操作') if action[1]=='app_permission' else action[1]
        text(14,60,' '.join(action[2][:250].split()),12,accent,True,limit=width-28)
    if not resolved and not action:
        subtitle = f'找到 {len(slot.targets)} 个匹配应用'
    if slot.session_key:
        scope_hint = f'最多 {slot.history_rounds} 轮文字' if slot.history_rounds else '仅当前提问'
        if slot.history_budget:
            scope_hint=f'历史约 {slot.history_budget//1024}K Token'
        subtitle=scope_hint+' · 可能计费'
    elif view.always:
        subtitle = '仅此配对 · 可撤销' if slot.tool_grant else '仅此配对 · 当前版本'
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
        box(width - 35, 13, 27, 28, 7, (129, 41, 59, 204) if dark else (255, 201, 207, 203))
    line([(width - 25.5, 23), (width - 17.5, 31)], muted, 1.25)
    line([(width - 25.5, 31), (width - 17.5, 23)], muted, 1.25)
    y = 79 if review else 51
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
            draw_app(None if action else (title, path), 21, yy + 6, 26)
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
        face = font(p(12), False)
        if review:
            values = [review[2],slot.footer]
            # Show the full destination in details if the compact label was clipped.
            if not cloud or font(p(12),True).getlength(host+'  ·  '+model if sep else model)>p(width-28):
                values.insert(0,review[1])
            if multi and view.index is not None:
                values.insert(0,'已选目标  '+slot.targets[view.index][0])
        else:
            values = ('启动目标  '+selected[0],'目标路径  '+selected[1],slot.footer)
        key = (p(width-34),p(12),view.index)
        if not view.wrap_cache or view.wrap_cache[0]!=key:
            flow=[]
            for value in values:
                for paragraph in value.split('\n'):
                    paragraph=paragraph.replace('\r',' ').expandtabs(4).replace('\x00','�')
                    if not paragraph:
                        flow.append('')
                    offset=0
                    while offset<len(paragraph):
                        lo,hi=1,min(120,len(paragraph)-offset)
                        while lo<hi:
                            mid=(lo+hi+1)//2
                            if face.getlength(paragraph[offset:offset+mid])<=key[0]:
                                lo=mid
                            else:
                                hi=mid-1
                        flow.append(paragraph[offset:offset+lo])
                        offset+=lo
            view.wrap_cache=(key,flow)
        flow=view.wrap_cache[1]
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
        box(mx, y, mw, 82, 9, (13, 27, 48, 179) if dark else (229, 241, 253, 186), rule)
        for i, key in enumerate(('once', 'always')):
            yy = y + 4 + 37 * i
            hit(key, mx + 4, yy, mw - 8, 37)
            checked = view.always == bool(i)
            if checked or hover == key:
                fill = soft if not checked else ((32, 74, 119, 192) if dark else (173, 210, 246, 193))
                if checked and i:
                    fill = (93, 61, 34, 209) if dark else (255, 222, 173, 203)
                box(mx + 4, yy, mw - 8, 37, 6, fill)
            if checked:
                line(
                    [(mx + 12, yy + 18), (mx + 15, yy + 21), (mx + 22, yy + 14)], warning if i else accent, 1.55
                )
            text(mx + 30, yy + 11, ('本次登录始终允许' if slot.session_key else '始终允许' if slot.tool_grant else '始终允许该应用') if i else '仅本次', 12, fg, True)
            text(
                mx + 30,
                yy + 26,
                (('仅限此模型的普通文字聊天' if i else '下一次发送仍需确认') if slot.session_key
                 else (('仅此工具，可在 Hub 撤销' if i else '下次仍需确认') if slot.tool_grant else ('仅此配对和当前版本，可在 Hub 撤销' if i else '下次启动仍需确认'))),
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
    w = 144 if slot.session_key else 126 if slot.remember else 95
    x = width - w - 12
    brand = 'Castorice Hub' if x >= 162 else 'Hub'
    text(30, y + 15, brand, 11, muted)
    btn('deny', x - 57, y, 50, 31, '拒绝', sz=12)
    disabled = multi and view.index is None or view.menu
    # Always keep a visible distinction between a one-time and a lasting grant.
    ink = '#F4F9FF' if dark else '#073D71'
    fill = (17, 69, 123, 169) if dark else (154, 203, 250, 182)
    border = (137, 200, 255, 199) if dark else (36, 103, 167, 158)
    if disabled:
        fill, ink, border = top, muted, rule
    elif view.always and not slot.session_key:
        ink = warning
        fill = (97, 58, 18, 191) if dark else (255, 220, 169, 204)
        border = (255, 204, 128, 198) if dark else (154, 80, 13, 161)
        if hover == 'approve':
            fill = (121, 68, 10, 230) if dark else (255, 207, 137, 231)
    elif hover == 'approve':
        fill = (20, 88, 157, 224) if dark else (141, 195, 249, 226)
    box(x, y, w, 31, 8, fill, border)
    main = w-31 if slot.remember or slot.session_key else w
    if not disabled:
        hit('approve', x, y, main, 31)
    yes = ('本次登录始终允许' if slot.session_key else '始终允许' if slot.tool_grant else '始终允许该应用') if view.always else ('仅本次' if slot.session_key else '仅允许本次')
    text(x + main/2, y + 15.5, yes, 12, ink, True, True)
    if slot.remember or slot.session_key:
        x += main-95
        hit('menu', x + 95, y, 31, 31)
        if hover == 'menu':
            box(x + 97, y + 2, 27, 27, 6, soft)
        line([(x + 95, y + 7), (x + 95, y + 24)], border, 1)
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
