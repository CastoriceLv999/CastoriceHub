"""A non-activating, owned Win32 surface. Only the Hub processes its input."""

from __future__ import annotations

import ctypes as C
from ctypes import wintypes as W
import os
import time
import uuid

from . import windows_review as win
from .chat_paint import paint
from .chat_review import Controls, placement

if os.name == 'nt':
    api, user = win.api, win.user
    gdi = C.WinDLL('gdi32', use_last_error=True)
    proc = C.WINFUNCTYPE(W.LPARAM, W.HWND, W.UINT, W.WPARAM, W.LPARAM)

    class Class(C.Structure):
        _fields_ = [
            ('style', W.UINT),
            ('cb', proc),
            ('extra', C.c_int),
            ('more', C.c_int),
            ('module', W.HINSTANCE),
            ('icon', W.HICON),
            ('cursor', W.HANDLE),
            ('bg', W.HBRUSH),
            ('menu', W.LPCWSTR),
            ('name', W.LPCWSTR),
        ]

    class Info(C.Structure):
        _fields_ = [
            ('size', W.DWORD),
            ('w', W.LONG),
            ('h', W.LONG),
            ('planes', W.WORD),
            ('bits', W.WORD),
            ('rest', W.DWORD * 6),
        ]

    class Blend(C.Structure):
        _fields_ = [('op', C.c_ubyte), ('flags', C.c_ubyte), ('alpha', C.c_ubyte), ('format', C.c_ubyte)]

    ptr = C.c_void_p
    default = api(user, 'DefWindowProcW', W.LPARAM, W.HWND, W.UINT, W.WPARAM, W.LPARAM)
    create = api(
        user,
        'CreateWindowExW',
        W.HWND,
        W.DWORD,
        W.LPCWSTR,
        W.LPCWSTR,
        W.DWORD,
        C.c_int,
        C.c_int,
        C.c_int,
        C.c_int,
        W.HWND,
        W.HMENU,
        W.HINSTANCE,
        ptr,
    )
    destroy = api(user, 'DestroyWindow', W.BOOL, W.HWND)
    register = api(user, 'RegisterClassW', W.ATOM, C.POINTER(Class))
    unregister = api(user, 'UnregisterClassW', W.BOOL, W.LPCWSTR, W.HINSTANCE)
    module = api(win.kernel, 'GetModuleHandleW', W.HMODULE, W.LPCWSTR)
    cursor = api(user, 'LoadCursorW', W.HANDLE, W.HINSTANCE, ptr)
    position = api(user, 'SetWindowPos', W.BOOL, W.HWND, W.HWND, C.c_int, C.c_int, C.c_int, C.c_int, W.UINT)
    show = api(user, 'ShowWindow', W.BOOL, W.HWND, C.c_int)
    peek = api(user, 'PeekMessageW', W.BOOL, C.POINTER(W.MSG), W.HWND, W.UINT, W.UINT, W.UINT)
    dispatch = api(user, 'DispatchMessageW', W.LPARAM, C.POINTER(W.MSG))
    dpi = api(user, 'SetThreadDpiAwarenessContext', ptr, ptr)
    rect = api(user, 'GetClientRect', W.BOOL, W.HWND, C.POINTER(W.RECT))
    origin = api(user, 'ClientToScreen', W.BOOL, W.HWND, C.POINTER(W.POINT))
    pointing = api(user, 'WindowFromPoint', W.HWND, W.POINT)
    is_window = api(user, 'IsWindow', W.BOOL, W.HWND)
    get_mouse = api(user, 'GetCursorPos', W.BOOL, C.POINTER(W.POINT))
    key = api(user, 'GetAsyncKeyState', C.c_short, C.c_int)
    input_source = api(user, 'GetCurrentInputMessageSource', W.BOOL, ptr)
    make_dc = api(gdi, 'CreateCompatibleDC', W.HDC, W.HDC)
    delete_dc = api(gdi, 'DeleteDC', W.BOOL, W.HDC)
    bitmap = api(gdi, 'CreateDIBSection', W.HBITMAP, W.HDC, ptr, W.UINT, C.POINTER(ptr), W.HANDLE, W.DWORD)
    select = api(gdi, 'SelectObject', W.HANDLE, W.HDC, W.HANDLE)
    delete = api(gdi, 'DeleteObject', W.BOOL, W.HANDLE)
    layer = api(user, 'UpdateLayeredWindow', W.BOOL, W.HWND, W.HDC, ptr, ptr, W.HDC, ptr, W.DWORD, ptr, W.DWORD)

    # Extract the application's own resources. Never execute it or resolve a URL.
    extract = api(
        user,
        'PrivateExtractIconsW',
        W.UINT,
        W.LPCWSTR,
        C.c_int,
        C.c_int,
        C.c_int,
        C.POINTER(W.HICON),
        ptr,
        W.UINT,
        W.UINT,
    )
    draw_icon = api(
        user, 'DrawIconEx', W.BOOL, W.HDC, C.c_int, C.c_int, W.HICON, C.c_int, C.c_int, W.UINT, W.HBRUSH, W.UINT
    )
    destroy_icon = api(user, 'DestroyIcon', W.BOOL, W.HICON)
    system_preferences = api(user, 'SystemParametersInfoW', W.BOOL, W.UINT, W.UINT, ptr, W.UINT)


def animations_enabled():
    enabled = W.BOOL()
    # SPI_GETCLIENTAREAANIMATION. In doubt, prefer a static card.
    return bool(system_preferences(0x1042, 0, C.byref(enabled), 0) and enabled.value)


def package_icon(package):
    # Catalog-validated AUMID, scoped to the local AppsFolder namespace.
    class FileInfo(C.Structure):
        _fields_ = [
            ('icon', W.HICON),
            ('index', C.c_int),
            ('attr', W.DWORD),
            ('name', W.WCHAR * 260),
            ('kind', W.WCHAR * 80),
        ]

    ole = C.WinDLL('ole32')
    shell = C.WinDLL('shell32')
    initialize = api(ole, 'CoInitializeEx', W.LONG, ptr, W.DWORD)
    uninitialize = api(ole, 'CoUninitialize', None)
    free = api(ole, 'CoTaskMemFree', None, ptr)
    parse = api(shell, 'SHParseDisplayName', W.LONG, W.LPCWSTR, ptr, C.POINTER(ptr), W.DWORD, ptr)
    query = api(shell, 'SHGetFileInfoW', C.c_size_t, ptr, W.DWORD, C.POINTER(FileInfo), W.UINT, W.UINT)
    pidl = ptr()
    info = FileInfo()
    if initialize(None, 2) < 0:
        return None
    try:
        if parse('shell:AppsFolder\\' + package, None, C.byref(pidl), 0, None) == 0 and pidl:
            query(pidl, 0, C.byref(info), C.sizeof(info), 0x108)  # ICON | PIDL
        return info.icon
    finally:
        if pidl:
            free(pidl)
        uninitialize()


def application_icon(target):
    """Use only the approved catalog's local target. Icon failure never blocks review."""
    from .windows_apps import catalog_target
    from PIL import Image, ImageChops

    name, location = target
    if os.name != 'nt':
        return None
    icon = W.HICON()
    dc = obj = old = None
    side = 64
    try:
        source = (
            {'path': location}
            if location.lower().endswith('.exe') and ':' in location
            else {'package': location}
        )
        entry = catalog_target(dict(name=name, **source))
        if not entry or os.path.normcase(entry.location) != os.path.normcase(location):
            return None
        if entry.kind == 'package':
            icon = package_icon(entry.location)
        elif entry.kind == 'app':
            if extract(entry.location, 0, side, side, C.byref(icon), None, 1, 0) != 1:
                return None
        if not icon:
            return None
        dc = make_dc(None)
        if not dc:
            return None
        data = ptr()
        info = Info(C.sizeof(Info), side, -side, 1, 32)
        obj = bitmap(dc, C.byref(info), 0, C.byref(data), None, 0)
        if not obj or not data:
            return None
        old = select(dc, obj)
        if not old:
            return None
        C.memset(data, 0, side * side * 4)
        if not draw_icon(dc, 0, 0, icon, side, side, 0, None, 3):
            return None
        raw = C.string_at(data, side * side * 4)
        if not any(raw[3::4]):
            # Classic AND-mask icons have no alpha channel.
            # Derive opacity by drawing the icon on two memory-only surfaces.
            black = Image.frombytes('RGB', (side, side), raw, 'raw', 'BGRX')
            C.memset(data, 255, side * side * 4)
            if not draw_icon(dc, 0, 0, icon, side, side, 0, None, 3):
                return None
            white = Image.frombytes('RGB', (side, side), C.string_at(data, side * side * 4), 'raw', 'BGRX')
            alpha = ImageChops.invert(ImageChops.subtract(white, black).convert('L'))
            if not alpha.getbbox():
                return None
            black.putalpha(alpha)
            return black
        im = Image.frombytes('RGBA', (side, side), raw, 'raw', 'BGRa')
        return im if im.getbbox() else None
    except (OSError, ValueError, AttributeError, C.ArgumentError):
        return None
    finally:
        if old:
            select(dc, old)
        if obj:
            delete(obj)
        if dc:
            delete_dc(dc)
        if icon:
            destroy_icon(icon)


def present(hwnd, image, box, alpha=255):
    x, y, w, h = box
    if image.size != (w, h):
        raise ValueError('Inconsistent layout')
    dc = make_dc(None)
    if not dc:
        raise C.WinError(C.get_last_error())
    obj = old = None
    try:
        data = ptr()
        info = Info(C.sizeof(Info), w, -h, 1, 32)
        obj = bitmap(dc, C.byref(info), 0, C.byref(data), None, 0)
        if not obj or not data:
            raise C.WinError(C.get_last_error())
        old = select(dc, obj)
        raw = image.convert('RGBa').tobytes('raw', 'BGRa')
        C.memmove(data, raw, len(raw))
        if not layer(
            hwnd,
            None,
            C.byref(W.POINT(x, y)),
            C.byref(W.SIZE(w, h)),
            dc,
            C.byref(W.POINT()),
            0,
            C.byref(Blend(0, 0, alpha, 1)),
            2,
        ):
            raise C.WinError(C.get_last_error())
    finally:
        if old:
            select(dc, old)
        if obj:
            delete(obj)
        delete_dc(dc)


ENTER = .560
EXPAND = .460
FOLD = .360
EXIT = .340
FRAME = 1 / 60


def smooth(t):
    t = min(1., max(0., t))
    return t * t * (3 - 2 * t)


def glide(t):
    # Studio menu curve, with a longer acceleration and one soft return.
    if t < .62:
        u = t / .62
        return 1.12 * u * (.32 + u * (2.36 - 1.68 * u))
    return 1 + .12 * (1 - smooth((t - .62) / .38))


def card_pose(image, progress, leaving=False):
    # Animate from the leading edge. The reserved side gutter accommodates
    # overshoot. Keep glyphs at their native resolution once settled.
    from PIL import Image

    w, h = image.size
    rest = smooth(progress) if leaving else 1 - glide(progress)
    width = round(w * (1 - (.075 if leaving else .135) * rest))
    height = round(h * (1 - (.04 if leaving else .065) * max(0, rest)))
    if (width, height) == (w, h):
        return image
    frame = Image.new('RGBA', image.size)
    frame.paste(image.resize((width, height), Image.Resampling.BILINEAR), (0, h - height))
    return frame


def reveal_rows(image, height, collapsed, progress):
    """Keep both the header and action row intact while revealing the middle."""
    from PIL import Image

    w, h = image.size
    scale = h / height
    bottom = round(h - 49 * scale)
    gap = round((height - collapsed) * scale * (1 - progress))
    if not gap:
        return image
    frame = Image.new('RGBA', image.size)
    frame.paste(image.crop((0, 0, w, bottom - gap)))
    frame.paste(image.crop((0, bottom, w, h)), (0, bottom - gap))
    return frame


class Surface:
    def __init__(self, slot):
        self.slot, self.owner = slot, slot.window
        self.view = Controls(slot)
        self.hwnd = self.display = self.image = self.result = None
        self.hits = {}
        self.hover = ''
        self.dirty = True
        self.last_escape = False
        self.min_seq = 0
        self.icons = {}
        self.fade_start = None
        self.drawn_height = None
        self.expand_from = 0
        self.resize_start = None

    def icon_for(self, target):
        # Scope icons, including failed reads, to this specific review.
        if target not in self.icons:
            self.icons[target] = application_icon(target)
        return self.icons[target]

    def client(self):
        pos, r = W.POINT(), W.RECT()
        h = self.owner.hwnd
        if (
            win.foreground() != h
            or not self.owner.visible()
            or not win.enabled(h)
            or not rect(h, C.byref(r))
            or not origin(h, C.byref(pos))
        ):
            return None
        return pos.x, pos.y, r.right, r.bottom

    def geometry(self):
        epoch, layout = self.slot.snapshot()
        if not layout:
            return None
        client = self.client()
        if not client:
            self.min_seq = max(self.min_seq, layout.seq)
            self.slot.report(epoch, 'inactive', self.view.height)
            return None
        if self.display and self.display[1] != client:
            self.min_seq = max(self.min_seq, layout.seq)
        if layout.seq <= self.min_seq:
            self.slot.report(epoch, 'settling', self.view.height)
            return None
        box, state = placement(layout, client, self.view.height)
        if not box:
            self.slot.report(epoch, state, self.view.height)
            return None
        return epoch, client, box, layout.scale, layout.theme

    def hit(self):
        p = W.POINT()
        if not self.display or not get_mouse(C.byref(p)) or pointing(p) != self.hwnd:
            return ''
        x, y = p.x - self.display[2][0], p.y - self.display[2][1]
        return next((k for k, (l, t, r, b) in self.hits.items() if l <= x < r and t <= y < b), '')

    def hide(self):
        self.resize_start = None
        if self.display:
            show(self.hwnd, 0)
            self.display = None
            self.fade_start = None
            self.view.reset_input(time.monotonic())
            self.hover = ''

    def deny(self):
        with self.slot.lock:
            if self.slot.committed is None:
                self.slot.committed = ('deny', None)
            self.result = self.slot.committed

    def process(self, hwnd, msg, wp, lp):
        if msg == 0x21:  # WM_MOUSEACTIVATE: keep keyboard focus in the editor
            return 3
        if msg == 0x10:
            self.deny()
            return 0
        if msg not in (0x201, 0x202):
            return default(hwnd, msg, wp, lp)
        try:
            source = (W.DWORD * 2)()
            if (
                not self.display
                or self.result
                or self.resize_start is not None or self.fade_start is not None
                or self.geometry() != self.display
                or not input_source(C.byref(source))
                # IMDT_MOUSE, TOUCH, PEN, TOUCHPAD. Reject forwarded and injected events.
                or source[0] not in (2, 4, 8, 16)
                or source[1] != 1  # IMO_HARDWARE
                or not self.owner.current()
            ):
                self.view.pressed = None
                return 0
            now = time.monotonic()
            action = self.hit()
            x, y = C.c_short(lp & 65535).value, C.c_short((lp >> 16) & 65535).value
            left, top, right, bottom = self.hits.get(action, (0, 0, 0, 0))
            if not left <= x < right or not top <= y < bottom:
                self.view.pressed = None
                return 0
            if msg == 0x201:
                self.view.down(action, now)
            else:
                answer = self.view.up(action, now)
                self.dirty = True
                if not answer and self.drawn_height and self.view.height != self.drawn_height:
                    self.resize_start = now
                if answer and self.slot.commit(self.display[0], answer):
                    self.result = answer
        except Exception:
            self.deny()
        return 0

    def resizing(self, now):
        # Until the host reserves the new height, keep only the previous
        # validated frame, inert. Never retain it after a move or lost lease.
        epoch, layout = self.slot.snapshot()
        client = self.client()
        if not layout or not client or not self.display:
            return False
        old, _ = placement(layout, client, self.drawn_height)
        if (epoch, client, old, layout.scale, layout.theme) != self.display:
            return False
        elapsed = now - self.resize_start
        if self.view.height > self.drawn_height:
            box, state = placement(layout, client, self.view.height)
            if box or state != 'needs_space' or elapsed >= .35:
                return False
            self.slot.report(epoch, state, self.view.height)
        elif elapsed < FOLD and animations_enabled():
            frame = reveal_rows(self.image, self.drawn_height, self.view.height, 1 - smooth(elapsed / FOLD))
            present(self.hwnd, frame, old)
        else:
            return False
        return True

    def tick(self):
        if self.resize_start is not None:
            if self.resizing(time.monotonic()):
                if key(0x1B) & 0x8000 and not self.last_escape:
                    self.deny()
                return
            self.resize_start = None
        geometry = self.geometry()
        if not geometry:
            self.hide()
            return
        now = time.monotonic()
        epoch, client, box, scale, theme = geometry
        moved = geometry != self.display
        if moved:
            # UpdateLayeredWindow can resize in place without a blank frame.
            if not self.display or client != self.display[1] or box[:3] != self.display[2][:3]:
                self.hide()
            self.fade_start = None
            self.view.reset_input(now)
            self.last_escape = bool(key(0x1B) & 0x8000)
            self.display = geometry
        escape = bool(key(0x1B) & 0x8000)
        if escape and not self.last_escape:
            self.deny()
            return
        self.last_escape = escape
        hover = '' if self.fade_start is not None or moved else self.hit()
        if self.view.pressed and hover != self.view.pressed[0]:
            self.view.pressed = None
        if moved or self.dirty or hover != self.hover:
            self.hover = hover
            self.image, self.hits = paint(self.view, box[2], scale, theme, hover, icon_for=self.icon_for)
            if self.geometry() != self.display:
                self.hide()
                return
            self.dirty = False
            if self.drawn_height != self.view.height:
                self.expand_from = self.drawn_height or 0
                self.drawn_height = self.view.height
                if self.drawn_height > self.expand_from and animations_enabled():
                    self.fade_start = time.monotonic()
            self.present_frame(box)
            if moved:
                # No topmost flag. Stay inside the verified owner's z-order.
                if not position(self.hwnd, None, 0, 0, 0, 0, 0x0010 | 0x0002 | 0x0001 | 0x0040):
                    raise C.WinError(C.get_last_error())
                self.view.reset_input(time.monotonic())
        elif self.fade_start is not None:
            self.present_frame(box)
        state = 'visible' if self.fade_start is None and time.monotonic() >= self.view.ready_at else 'settling'
        self.slot.report(epoch, state, self.view.height)

    def present_frame(self, box):
        # Animate inside the validated rectangle during the input settle
        # period. Never move the HWND, replay on scroll, or reuse stale text.
        alpha = 255
        image = self.image
        if self.fade_start is not None:
            duration = EXPAND if self.expand_from else ENTER
            t = min(1.0, (time.monotonic() - self.fade_start) / duration)
            if not self.expand_from:
                alpha = round(255 * smooth(t / .70))
            if image is not None and t < 1:
                if 0 < self.expand_from < self.drawn_height:
                    # Reveal the new rows between a stationary header and
                    # the action strip. Clip rather than stretch their text.
                    image = reveal_rows(image, self.drawn_height, self.expand_from, smooth(t))
                elif not self.expand_from:
                    image = card_pose(image, t)
            if t >= 1:
                self.fade_start = None
        present(self.hwnd, image, box, alpha)

    def run(self):
        previous = dpi(-4)  # per-monitor v2, physical pixels
        if not previous:
            raise C.WinError(C.get_last_error())
        callback = proc(self.process)
        cls = Class()
        cls.module = module(None)
        cls.name = 'CastoriceReview' + uuid.uuid4().hex
        cls.cb = callback
        cls.cursor = cursor(None, 32512)
        try:
            if not register(C.byref(cls)):
                raise C.WinError(C.get_last_error())
            # WS_EX_LAYERED | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW, WS_POPUP
            self.hwnd = create(
                0x08080080,
                cls.name,
                'Castorice Hub · 应用授权',
                0x80000000,
                0,
                0,
                1,
                1,
                self.owner.hwnd,
                None,
                cls.module,
                None,
            )
            if not self.hwnd:
                raise C.WinError(C.get_last_error())
            msg = W.MSG()
            started = time.monotonic()
            while not self.slot.stop.is_set() and not self.result:
                frame_start = time.monotonic()
                if not is_window(self.hwnd) or not is_window(self.owner.hwnd):
                    self.slot.failure = 'unavailable'
                    self.deny()
                    return self.result
                if self.slot.last_frame is None and time.monotonic() - started > 30:
                    self.slot.failure = 'timeout'
                    self.deny()
                    return self.result
                for _ in range(64):
                    if not peek(C.byref(msg), None, 0, 0, 1):
                        break
                    dispatch(C.byref(msg))
                if not self.result:
                    self.tick()
                if not self.result:
                    moving = self.fade_start is not None or self.resize_start is not None
                    self.slot.stop.wait(max(.001, FRAME - (time.monotonic() - frame_start)) if moving else .018)
            if (
                self.image
                and self.display
                and self.result
                and not self.slot.stop.is_set()
                and animations_enabled()
            ):
                start = time.monotonic()
                while True:
                    now = time.monotonic()
                    t = (now - start) / EXIT
                    if t >= 1:
                        break
                    if self.client() != self.display[1] or self.slot.stop.is_set():
                        break
                    present(self.hwnd, card_pose(self.image, t, True), self.display[2], round(255 * (1 - smooth(t))))
                    self.slot.stop.wait(max(.001, FRAME - (time.monotonic() - now)))
            return self.result
        finally:
            if self.hwnd:
                destroy(self.hwnd)
            unregister(cls.name, cls.module)
            dpi(previous)


class ConfigControls(Controls):
    def __init__(self,slot):
        super().__init__(slot)
        self.lines=[]
        self.size=None

    @property
    def height(self):
        return 146+21*len(self.lines)

    def fit(self,width,scale):
        from .chat_paint import font
        if (width,scale)==self.size:
            return
        self.size=(width,scale)
        face=font(round(13*scale*3),True)
        self.lines=[]
        for para in self.slot.config_card.summary.splitlines():
            line=''
            for ch in para:
                if line and face.getlength(line+ch)>(width-48*scale)*3:
                    self.lines.append(line)
                    line=''
                line+=ch
            self.lines.append(line)


class ConfigSurface(Surface):
    """Keep layout and decisions inside Hub, tied to the verified owner."""
    def __init__(self,window,card,stopped):
        from .chat_review import Slot
        slot=Slot('shared-model',window,(),card.footer,False)
        slot.config_card=card
        slot.stop=stopped
        super().__init__(slot)
        self.view=ConfigControls(slot)
        self.dpi_for_window=api(user,'GetDpiForWindow',W.UINT,W.HWND)

    def tick(self):
        from .chat_review import Layout,Rect
        client=self.client()
        if not client:
            self.hide()
            return
        _,_,cw,ch=client
        scale=min(4,max(.75,(self.dpi_for_window(self.owner.hwnd) or 96)/96))
        width=min(cw-round(24*scale),round(430*scale))
        if width<round(296*scale):
            self.deny()
            return
        self.view.fit(width,scale)
        height=round(self.view.height*scale)
        if height>ch:
            self.deny()
            return
        self.slot.update(Layout(step_id=self.slot.step,seq=self.slot.seq+1,visible=True,
            slot=Rect(x=(cw-width)//2,y=(ch-height)//2,width=width,height=height),
            viewport=Rect(x=0,y=0,width=cw,height=ch),scale=scale,theme=self.slot.config_card.theme))
        super().tick()
