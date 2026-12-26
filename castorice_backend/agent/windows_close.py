"""Normal Windows window close with process identity checks. Never terminate a process."""
from __future__ import annotations

import ctypes as ct
import os
import time
from ctypes import wintypes as wt
from dataclasses import dataclass
from pathlib import Path

from .windows_apps import clean


# Both installer generations use MyGo's normal File → Exit command.
_STUDIO_NAMES = {'castorice studio', 'castorice md'}


@dataclass(frozen=True)
class Window:
    hwnd: int
    pid: int
    started: int
    path: str
    title: str

    @property
    def name(self) -> str:
        return Path(self.path).stem

    @property
    def label(self) -> str:
        return f'{self.name} · PID {self.pid}\n{self.path}\n{self.title[:160]} (HWND {self.hwnd})'


if os.name == 'nt':
    _callback = ct.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    _user = ct.WinDLL('user32', use_last_error=True)
    _kernel = ct.WinDLL('kernel32', use_last_error=True)

    def _bind(lib, name, result, *args):
        function = getattr(lib, name)
        function.argtypes, function.restype = args, result
        return function

    _enum = _bind(_user, 'EnumWindows', wt.BOOL, _callback, wt.LPARAM)
    _visible = _bind(_user, 'IsWindowVisible', wt.BOOL, wt.HWND)
    _enabled = _bind(_user, 'IsWindowEnabled', wt.BOOL, wt.HWND)
    _owner = _bind(_user, 'GetWindow', wt.HWND, wt.HWND, wt.UINT)
    _pid = _bind(_user, 'GetWindowThreadProcessId', wt.DWORD, wt.HWND, ct.POINTER(wt.DWORD))
    _caption = _bind(_user, 'GetWindowTextW', ct.c_int, wt.HWND, wt.LPWSTR, ct.c_int)
    _post = _bind(_user, 'PostMessageW', wt.BOOL, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
    _open = _bind(_kernel, 'OpenProcess', wt.HANDLE, wt.DWORD, wt.BOOL, wt.DWORD)
    _path = _bind(_kernel, 'QueryFullProcessImageNameW', wt.BOOL, wt.HANDLE, wt.DWORD, wt.LPWSTR, ct.POINTER(wt.DWORD))
    _times = _bind(_kernel, 'GetProcessTimes', wt.BOOL, wt.HANDLE, *([ct.POINTER(wt.FILETIME)] * 4))
    _close = _bind(_kernel, 'CloseHandle', wt.BOOL, wt.HANDLE)
    _wait = _bind(_kernel, 'WaitForSingleObject', wt.DWORD, wt.HANDLE, wt.DWORD)
    _class = _bind(_user, 'GetClassNameW', ct.c_int, wt.HWND, wt.LPWSTR, ct.c_int)
    _send = _bind(_user, 'SendMessageTimeoutW', wt.LPARAM, wt.HWND, wt.UINT, wt.WPARAM,
                  wt.LPARAM, wt.UINT, wt.UINT, ct.POINTER(ct.c_size_t))
    _count = _bind(_user, 'GetMenuItemCount', ct.c_int, wt.HMENU)
    _string = _bind(_user, 'GetMenuStringW', ct.c_int, wt.HMENU, wt.UINT, wt.LPWSTR, ct.c_int, wt.UINT)
    _state = _bind(_user, 'GetMenuState', wt.UINT, wt.HMENU, wt.UINT, wt.UINT)


def _class_name(hwnd: int) -> str:
    name = ct.create_unicode_buffer(128)
    _class(hwnd, name, len(name))
    return name.value


def _owned(pid: int, classname: str) -> list[int]:
    found = []

    @_callback
    def visit(hwnd, _):
        owner = wt.DWORD()
        _pid(hwnd, ct.byref(owner))
        if owner.value == pid and _class_name(hwnd) == classname:
            found.append(hwnd)
        return True

    _enum(visit, 0)
    return found


def _file_exit(menu, count, submenu, identifier, label, state) -> int | None:
    """Only accept an enabled, unambiguous Exit command under File, distinct from Close."""
    if not 1 <= count(menu) <= 20:
        return None
    commands = []
    for index in range(count(menu)):
        if label(menu, index) not in ('文件', '檔案', 'file'):
            continue
        file = submenu(menu, index)
        if not file or not 1 <= count(file) <= 60:
            continue
        for pos in range(count(file)):
            if label(file, pos) not in ('退出', '結束', '離開', 'exit', 'quit'):
                continue
            cmd = identifier(file, pos)
            if 0 < cmd < 0xF000 and not state(file, pos, 0x400) & 0x813:
                commands.append(cmd)
    return commands[0] if len(commands) == 1 else None


def _menu_label(menu, index):
    label = ct.create_unicode_buffer(128)
    _string(menu, index, label, len(label), 0x400)
    return label.value.split('\t')[0].replace('&', '').strip().casefold()


def _md_exit(target: Window, process) -> bool:
    # MyGo exposes its hidden application menu through SC_KEYMENU. The File submenu
    # belongs to the main window and keeps its command IDs after the popup closes.
    submenu = _bind(_user, 'GetSubMenu', wt.HMENU, wt.HMENU, ct.c_int)
    identifier = _bind(_user, 'GetMenuItemID', wt.UINT, wt.HMENU, ct.c_int)
    if _owned(target.pid, '#32768') or not _post(target.hwnd, 0x0112, 0xF100, 0):
        return False
    for _ in range(35):
        time.sleep(0.04)
        popups = _owned(target.pid, '#32768')
        if len(popups) == 1 and _visible(popups[0]):
            break
    else:
        return False
    menu = ct.c_size_t()
    try:
        if not _send(popups[0], 0x01E1, 0, 0, 2, 200, ct.byref(menu)):  # MN_GETHMENU
            return False
        command = _file_exit(menu.value, _count, submenu, identifier, _menu_label, _state)
    finally:
        _post(target.hwnd, 0x001F, 0, 0)  # WM_CANCELMODE dismisses only the menu.
    if not command:
        return False
    for _ in range(25):
        time.sleep(0.04)
        if not _owned(target.pid, '#32768'):
            break
    else:
        return False
    if (_window_pid(target.hwnd) != target.pid or _wait(process, 0) != 258
            or _snapshot(target.hwnd, target.pid, process) != target):
        return False
    return bool(_post(target.hwnd, 0x0111, command, 0))  # WM_COMMAND


def _window_pid(hwnd: int) -> int:
    pid = wt.DWORD()
    if not _enabled(hwnd) or _owner(hwnd, 4):  # GW_OWNER
        return 0
    if not _visible(hwnd) and _class_name(hwnd) != 'MyGoWindow':
        return 0
    _pid(hwnd, ct.byref(pid))
    return pid.value


def _snapshot(hwnd: int, pid: int, process) -> Window | None:
    size = wt.DWORD(1024)
    path = ct.create_unicode_buffer(size.value)
    title = ct.create_unicode_buffer(1024)
    times = [wt.FILETIME() for _ in range(4)]
    if (not _path(process, 0, path, ct.byref(size)) or not _times(process, *times)
            or not _caption(hwnd, title, len(title)) or not clean(path.value) or not clean(title.value)):
        return None
    app = Path(path.value)
    if not _visible(hwnd) and (app.suffix.casefold() != '.exe' or app.stem.casefold() not in _STUDIO_NAMES):
        return None
    if app.stem.lower() in {'explorer', 'shellexperiencehost', 'startmenuexperiencehost', 'taskmgr',
                            'dwm', 'winlogon', 'csrss', 'lsass', 'services', 'svchost', 'sihost',
                            'applicationframehost', 'castorice ai', 'castorice agent', 'electron'}:
        return None
    started = (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
    return Window(hwnd, pid, started, str(app), title.value)


def running_windows() -> list[Window]:
    if os.name != 'nt':
        return []
    windows = []

    @_callback
    def visit(hwnd, _):
        pid = _window_pid(hwnd)
        if pid and pid != os.getpid():
            process = _open(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
            if process:
                try:
                    if item := _snapshot(hwnd, pid, process):
                        windows.append(item)
                finally:
                    _close(process)
        return True

    if not _enum(visit, 0):
        raise ct.WinError(ct.get_last_error())
    return windows


def request_close(target: Window) -> str:
    """Hold a query/synchronization handle through dispatch and observe the original process."""
    process = _open(0x1000 | 0x100000, False, target.pid)
    if not process:
        return 'changed'
    try:
        if (_snapshot(target.hwnd, target.pid, process) != target
                or _window_pid(target.hwnd) != target.pid or _wait(process, 0) != 258):
            return 'changed'
        if target.name.casefold() in _STUDIO_NAMES and _class_name(target.hwnd) == 'MyGoWindow':
            if not _md_exit(target, process):
                return 'menu_unavailable'
        elif not _post(target.hwnd, 0x0010, 0, 0):  # WM_CLOSE lets the app prompt, cancel or hide.
            raise ct.WinError(ct.get_last_error())
        status = _wait(process, 5000)
        if status == 0:
            return 'exited'
        if status != 258:
            return 'unknown'
        if _visible(target.hwnd):
            return 'pending'
        return 'background'
    finally:
        _close(process)
