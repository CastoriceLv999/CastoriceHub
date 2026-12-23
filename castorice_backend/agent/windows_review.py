"""Win32 transport for owner-bound, cancellable Hub confirmations.

The socket owner is derived from the accepted IPv4 connection. A client
window hint can only narrow the choice. Never attach to an arbitrary HWND.
"""
from __future__ import annotations

import ctypes as C
from ctypes import wintypes as W
from dataclasses import dataclass
import os
import socket
import struct

if os.name == 'nt':
    user = C.WinDLL('user32', use_last_error=True)
    kernel = C.WinDLL('kernel32', use_last_error=True)

    def api(dll, name, result, *args):
        fn = getattr(dll, name)
        fn.argtypes, fn.restype = args, result
        return fn

    callback = C.WINFUNCTYPE(W.BOOL, W.HWND, W.LPARAM)
    foreground = api(user, 'GetForegroundWindow', W.HWND)
    process_id = api(user, 'GetWindowThreadProcessId', W.DWORD, W.HWND, C.POINTER(W.DWORD))
    visible = api(user, 'IsWindowVisible', W.BOOL, W.HWND)
    iconic = api(user, 'IsIconic', W.BOOL, W.HWND)
    enabled = api(user, 'IsWindowEnabled', W.BOOL, W.HWND)
    ancestor = api(user, 'GetAncestor', W.HWND, W.HWND, W.UINT)
    windows = api(user, 'EnumWindows', W.BOOL, callback, W.LPARAM)
    post = api(user, 'PostMessageW', W.BOOL, W.HWND, W.UINT, W.WPARAM, W.LPARAM)
    get_rect = api(user, 'GetWindowRect', W.BOOL, W.HWND, C.POINTER(W.RECT))
    table = api(C.WinDLL('iphlpapi'), 'GetExtendedTcpTable', W.DWORD,
                C.c_void_p, C.POINTER(W.DWORD), W.BOOL, W.ULONG, W.ULONG, W.ULONG)


def peer_pid(client_port, server_port):
    if os.name != 'nt' or not (0 < client_port < 65536 and 0 < server_port < 65536):
        return 0
    size = W.DWORD(0)
    buf = None
    for _ in range(3):
        status = table(buf, C.byref(size), False, socket.AF_INET, 5, 0)  # TCP_TABLE_OWNER_PID_ALL
        if status == 122 and 0 < size.value <= 16 * 1024**2:
            buf = C.create_string_buffer(size.value)
            continue
        if status or buf is None:
            return 0
        count, = struct.unpack_from('<I', buf)
        if count > (len(buf)-4)//24:
            return 0
        for i in range(count):
            state, local, src, remote, dst, pid = struct.unpack_from('<I4sH2x4sH2xI', buf, 4+i*24)
            if (state == 5 and local == remote == b'\x7f\0\0\1'
                    and socket.ntohs(src) == client_port and socket.ntohs(dst) == server_port):
                return pid
        return 0
    return 0


@dataclass(frozen=True)
class Window:
    hwnd: int
    pid: int
    client_port: int
    server_port: int

    def visible(self):
        pid = W.DWORD()
        if not self.hwnd or not process_id(self.hwnd, C.byref(pid)) or pid.value != self.pid:
            return False
        return bool(visible(self.hwnd) and not iconic(self.hwnd) and ancestor(self.hwnd, 2) == self.hwnd)

    def current(self):
        return self.visible() and peer_pid(self.client_port, self.server_port) == self.pid


def owner(client_port, server_port, hint=0):
    pid = peer_pid(client_port, server_port)
    if not pid or pid == os.getpid():
        return None
    def candidate(hwnd):
        target = Window(hwnd, pid, client_port, server_port)
        rect = W.RECT()
        if (target.visible() and enabled(hwnd) and get_rect(hwnd, C.byref(rect))
                and rect.right-rect.left >= 180 and rect.bottom-rect.top >= 100):
            return target
        return None
    if hint:
        return candidate(hint)
    focused = candidate(foreground())
    if focused:
        return focused
    choices = []

    @callback
    def visit(hwnd, _):
        if target := candidate(hwnd):
            choices.append(target)
        return True

    windows(visit, 0)
    return choices[0] if len(choices) == 1 else None


def dialog(window, card, stopped):
    """Run on a worker thread. None means no dialog could be created."""
    if not window.current() or not enabled(window.hwnd) or stopped.is_set():
        return ('deny', None)

    if getattr(card, "theme", "") in ("dark", "light"):
        from .chat_window import ConfigSurface
        return ConfigSurface(window, card, stopped).run()

    # commctrl.h wraps both structures in pshpack1, including on x64.
    notify = C.WINFUNCTYPE(C.c_long, W.HWND, W.UINT, W.WPARAM, W.LPARAM, W.LPARAM)

    class Button(C.Structure):
        _pack_ = 1
        _fields_ = [('id', C.c_int), ('label', W.LPCWSTR)]

    ptr = C.c_void_p
    class Config(C.Structure):
        _pack_ = 1
        _fields_ = [
            ('size', W.UINT), ('parent', W.HWND), ('instance', ptr), ('flags', W.UINT),
            ('common', W.UINT), ('title', W.LPCWSTR), ('icon', ptr), ('heading', W.LPCWSTR),
            ('body', W.LPCWSTR), ('count', W.UINT), ('buttons', C.POINTER(Button)),
            ('default', C.c_int), ('radio_count', W.UINT), ('radios', C.POINTER(Button)),
            ('default_radio', C.c_int), ('verify', W.LPCWSTR), ('expanded', W.LPCWSTR),
            ('expand', W.LPCWSTR), ('collapse', W.LPCWSTR), ('footer_icon', ptr),
            ('footer', W.LPCWSTR), ('callback', notify), ('data', W.LPARAM), ('width', W.UINT)]

    @notify
    def handle(hwnd, msg, wparam, lparam, ref):
        if msg == 4 and (stopped.is_set() or not window.visible()):  # TDN_TIMER
            post(hwnd, 0x0010, 0, 0)  # WM_CLOSE
        if msg == 2 and wparam == 101 and card.targets:  # TDN_BUTTON_CLICKED
            if not chosen[0]:
                return 1
        if msg == 6:
            chosen[0] = True
        return 0

    chosen = [False]
    labels = [(101, '仅允许本次')]
    if card.remember:
        labels.append((102, '始终允许该应用\n仅限此配对和当前程序版本，可在「应用接入」撤销'))
    labels.append((2, '拒绝'))
    buttons = (Button * len(labels))(*(Button(i, s) for i, s in labels))
    radios = (Button * len(card.targets))(*(Button(200+i, s.replace('&','&&')) for i,s in enumerate(card.targets)))
    cfg = Config()
    cfg.size, cfg.parent = C.sizeof(cfg), window.hwnd
    cfg.flags = 0x8 | 0x10 | 0x800 | 0x1000 | 0x4000
    cfg.title, cfg.heading = 'Castorice Hub · 操作确认', card.title
    cfg.body, cfg.footer = card.summary.replace('&','&&'), card.footer
    cfg.width = 340
    cfg.count, cfg.buttons, cfg.default = len(labels), buttons, 2
    cfg.radio_count, cfg.radios = len(radios), radios if radios else None
    cfg.callback = handle
    show = api(C.WinDLL('comctl32'), 'TaskDialogIndirect', C.c_long, C.POINTER(Config),
               C.POINTER(C.c_int), C.POINTER(C.c_int), C.POINTER(W.BOOL))
    result, radio = C.c_int(), C.c_int()
    status = show(C.byref(cfg), C.byref(result), C.byref(radio), None)
    if status < 0:
        return None
    if stopped.is_set() or not window.current():
        return ('deny', None)
    index = radio.value-200 if card.targets else None
    if card.targets and index not in range(len(card.targets)):
        return ('deny', None)
    if result.value == 102 and card.remember:
        return ('always', None)
    return ('once', index) if result.value == 101 else ('deny', None)
