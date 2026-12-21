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
        if self.display:
            show(self.hwnd, 0)
            self.display = None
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
                if answer and self.slot.commit(self.display[0], answer):
                    self.result = answer
        except Exception:
            self.deny()
        return 0

    def tick(self):
        geometry = self.geometry()
        if not geometry:
            self.hide()
            return
        now = time.monotonic()
        epoch, client, box, scale, theme = geometry
        moved = geometry != self.display
        if moved:
            self.hide()
            self.view.reset_input(now)
            self.last_escape = bool(key(0x1B) & 0x8000)
            self.display = geometry
        escape = bool(key(0x1B) & 0x8000)
        if escape and not self.last_escape:
            self.deny()
            return
        self.last_escape = escape
        hover = self.hit()
        if self.view.pressed and hover != self.view.pressed[0]:
            self.view.pressed = None
        if moved or self.dirty or hover != self.hover:
            self.hover = hover
            self.image, self.hits = paint(self.view, box[2], scale, theme, hover)
            if self.geometry() != self.display:
                self.hide()
                return
            present(self.hwnd, self.image, box)
            self.dirty = False
            if moved:
                # No topmost flag. Stay inside the verified owner's z-order.
                if not position(self.hwnd, None, 0, 0, 0, 0, 0x0010 | 0x0002 | 0x0001 | 0x0040):
                    raise C.WinError(C.get_last_error())
                self.view.reset_input(time.monotonic())
        state = 'visible' if time.monotonic() >= self.view.ready_at else 'settling'
        self.slot.report(epoch, state, self.view.height)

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
                self.slot.stop.wait(0.018)
            if self.image and self.display and self.result and not self.slot.stop.is_set():
                for alpha in (200, 145, 95, 48):
                    if self.client() != self.display[1] or self.slot.stop.is_set():
                        break
                    present(self.hwnd, self.image, self.display[2], alpha)
                    self.slot.stop.wait(0.018)
            return self.result
        finally:
            if self.hwnd:
                destroy(self.hwnd)
            unregister(cls.name, cls.module)
            dpi(previous)
