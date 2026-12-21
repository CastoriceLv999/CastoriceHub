"""Windows adapter for VS Code's built-in integrated browser (English and Simplified Chinese).

No extension, remote debugging, clipboard, command palette or title-based global keyboard input.
Only VS Code's own accessible workbench controls are eligible, never nested web content.
"""
from __future__ import annotations

import ctypes
import os
import re
import threading
import time
from ctypes import wintypes as wt
from pathlib import Path

from .embedded_browser import BrowserFailure, BrowserWindow

_BUTTON = ('Browser', '浏览器')
_VIEW = ('View', '查看', '视图', '查看(V)', '视图(V)')
_PICKER = ('Select a browser tab', '选择浏览器标签页', '选择浏览器选项卡')
_NEW_TAB = ('New Integrated Browser Tab', '新的集成浏览器标签页', '新建集成浏览器标签页')
_URL = ('Search or enter URL', 'Enter URL', '搜索或输入 URL', '输入 URL')
_ADDRESS = ('Address', '地址')


def _window(handle: int) -> BrowserWindow | None:
    user, kernel = ctypes.windll.user32, ctypes.windll.kernel32
    hwnd = wt.HWND(handle)
    if not user.IsWindowVisible(hwnd) or user.GetWindow(hwnd, 4):  # GW_OWNER
        return None
    title, window_class = ctypes.create_unicode_buffer(512), ctypes.create_unicode_buffer(80)
    user.GetWindowTextW(hwnd, title, len(title))
    if 'Visual Studio Code' not in title.value:
        return None
    user.GetClassNameW(hwnd, window_class, len(window_class))
    if window_class.value != 'Chrome_WidgetWin_1':
        return None
    pid = wt.DWORD()
    user.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    kernel.OpenProcess.restype = wt.HANDLE
    process = kernel.OpenProcess(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not process:
        return None
    try:
        location, length = ctypes.create_unicode_buffer(512), wt.DWORD(512)
        if not kernel.QueryFullProcessImageNameW(wt.HANDLE(process), 0, location, ctypes.byref(length)):
            return None
        if Path(location.value).name.casefold() != 'code.exe':
            return None
        return BrowserWindow(handle, pid.value, location.value, title.value)
    finally:
        kernel.CloseHandle(wt.HANDLE(process))


def vscode_windows() -> list[BrowserWindow]:
    if os.name != 'nt':
        return []
    result = []

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def visit(handle, _):
        if window := _window(handle):
            result.append(window)
        return True

    ctypes.windll.user32.EnumWindows(visit, 0)
    return result


class _Workbench:
    def __init__(self, window, cancelled, client, uia):
        self.window, self.cancelled = window, cancelled
        self.client, self.uia = client, uia
        self.root = client.ElementFromHandle(window.handle)
        self.deadline = time.monotonic() + 15

    def check(self):
        current = _window(self.window.handle)
        if (self.cancelled.is_set() or time.monotonic() > self.deadline or not current
                or current.pid != self.window.pid or current.executable != self.window.executable):
            raise BrowserFailure('changed')

    def pattern(self, element, name):
        ptr = element.GetCurrentPattern(getattr(self.uia, f'UIA_{name}PatternId'))
        return ptr.QueryInterface(getattr(self.uia, f'IUIAutomation{name}Pattern')) if ptr else None

    def _owned(self, element):
        # Never accept a lookalike page button, webview or editor text field. The nearest
        # document must be VS Code's workbench and must belong to this window.
        node = element
        for _ in range(48):
            if not node:
                break
            if node.CurrentControlType == self.uia.UIA_DocumentControlTypeId:
                value = self.pattern(node, 'Value')
                return bool(value and value.CurrentValue.lower().startswith('vscode-file://vscode-app/')
                            and value.CurrentValue.lower().endswith('/workbench.html'))
            node = self.client.ControlViewWalker.GetParentElement(node)
        return False

    def find(self, kind, names):
        # The picker and editor can be replaced asynchronously. Retry only lookups, never
        # the action itself. Stale element references must not survive a retry.
        from comtypes import COMError
        for _ in range(3):
            try:
                return self._lookup(kind, names)
            except COMError:
                time.sleep(.08)
        return None

    def _lookup(self, kind, names):
        self.check()
        uia = self.uia
        condition = self.client.CreatePropertyCondition(uia.UIA_ControlTypePropertyId,
                                                        getattr(uia, f'UIA_{kind}ControlTypeId'))
        controls = self.root.FindAll(uia.TreeScope_Descendants, condition)
        for index in range(controls.Length):
            control = controls.GetElement(index)
            label = control.CurrentName or ''
            if kind in ('Button', 'MenuItem'):
                label = re.sub(r'[\s,，]*(?:\()?(?:Ctrl\+Alt\+/|Alt\+V)\)?$', '', label.strip(), flags=re.I).strip()
            # Chromium marks the expanded View menu's descendants offscreen even when the
            # menu is open. It removes them from the tree entirely on close.
            if label not in names or not control.CurrentIsEnabled or (kind != 'MenuItem' and control.CurrentIsOffscreen):
                continue
            if kind == 'ListItem':
                parent = self.client.ControlViewWalker.GetParentElement(control)
                if not parent or parent.CurrentAutomationId != 'quickInput_list':
                    continue
            if self._owned(control):
                return control
        return None

    def wait(self, kind, names, reason, seconds=3):
        until = time.monotonic() + seconds
        while time.monotonic() < until:
            if control := self.find(kind, names):
                return control
            time.sleep(.1)
        raise BrowserFailure(reason)

    def invoke(self, item):
        self.check()
        if ctypes.windll.user32.GetForegroundWindow() != self.window.handle:
            raise BrowserFailure('focus')
        action = self.pattern(item, 'Invoke')
        if action:
            action.Invoke()
        elif legacy := self.pattern(item, 'LegacyIAccessible'):
            legacy.DoDefaultAction()
        else:
            raise BrowserFailure('unavailable')

    def menu_press(self, item):
        # Code's custom menu reacts to pointer-down rather than the accessible Invoke
        # action. Address only the verified menu in the approved HWND. No global click.
        import uiautomation as auto
        self.check()
        box = item.CurrentBoundingRectangle
        point = wt.POINT((box.left + box.right) // 2, (box.top + box.bottom) // 2)
        hit = auto.ControlFromPoint(point.x, point.y)
        for _ in range(4):
            if not hit:
                raise BrowserFailure('menu')
            if self.client.CompareElements(hit.Element, item):
                break
            hit = hit.GetParentControl()
        else:
            raise BrowserFailure('menu')
        hwnd = wt.HWND(self.window.handle)
        user = ctypes.windll.user32
        if user.GetForegroundWindow() != self.window.handle or not user.ScreenToClient(hwnd, ctypes.byref(point)):
            raise BrowserFailure('focus')
        location = (point.y << 16) | point.x
        self.check()
        if not user.PostMessageW(hwnd, 0x0201, 1, location):  # WM_LBUTTONDOWN
            raise BrowserFailure('menu')
        user.PostMessageW(hwnd, 0x0202, 0, location)  # WM_LBUTTONUP

    def new_tab(self):
        # The title-bar button opens a new tab or shows the switcher if a tab already exists.
        # The switcher is also valid if the user opened it before confirming the action.
        if not self.find('Edit', _PICKER):
            button = self.find('Button', _BUTTON)
            if button:
                self.invoke(button)
            else:
                # On a fresh profile Code can hide the title-bar button until first use.
                if not self.find('MenuItem', _BUTTON):
                    view = self.wait('MenuItem', _VIEW, 'button')
                    self.menu_press(view)
                self.invoke(self.wait('MenuItem', _BUTTON, 'menu'))
        field = self.wait('Edit', _PICKER + _URL, 'picker')
        if field.CurrentName in _PICKER:
            self.invoke(self.wait('ListItem', _NEW_TAB, 'new_tab'))
            field = self.wait('Edit', _URL, 'input')
        return field

    def activate(self, auto):
        self.check()
        target = auto.ControlFromHandle(self.window.handle)
        target.SetActive(waitTime=.25)
        if auto.GetForegroundWindow() != self.window.handle:
            self.root.SetFocus()
        # Windows may leave the caller in the foreground. Give the user time to switch.
        until = time.monotonic() + 6
        while auto.GetForegroundWindow() != self.window.handle:
            self.check()
            if time.monotonic() >= until:
                raise BrowserFailure('focus')
            time.sleep(.1)

    def submit(self, address, url):
        self.check()
        if ctypes.windll.user32.GetForegroundWindow() != self.window.handle:
            raise BrowserFailure('focus')
        value = self.pattern(address, 'Value')
        if not value or value.CurrentIsReadOnly:
            raise BrowserFailure('readonly')
        if value.CurrentValue and value.CurrentValue not in _URL:
            raise BrowserFailure('occupied')
        address.SetFocus()
        self.check()
        if not address.CurrentHasKeyboardFocus:
            raise BrowserFailure('focus')
        value.SetValue(url)
        # VS Code can recreate the picker after a value change. Resolve its exact navigation
        # suggestion instead of sending Enter or invoking the adjacent search-engine action.
        suggestion = self.wait('ListItem', (url,), 'suggestion')
        if ctypes.windll.user32.GetForegroundWindow() != self.window.handle:
            raise BrowserFailure('focus')
        field = self.find('Edit', _URL)
        if (not field or self.pattern(field, 'Value').CurrentValue != url
                or suggestion.CurrentName != url or not self._owned(suggestion)):
            raise BrowserFailure('input')
        self.invoke(suggestion)

    def verify(self, url):
        until = time.monotonic() + 3
        while time.monotonic() < until:
            if field := self.find('Edit', _ADDRESS):
                value = self.pattern(field, 'Value')
                if value and value.CurrentValue.rstrip('/') == url.rstrip('/'):
                    return True
            time.sleep(.12)
        if self.find('Edit', _URL):
            raise BrowserFailure('input')
        return False


def navigate_vscode(window: BrowserWindow, url: str, cancelled: threading.Event) -> bool:
    """Run on a worker thread. COM objects stay on that thread and are never persisted."""
    if os.name != 'nt' or _window(window.handle) != window or cancelled.is_set():
        raise BrowserFailure('changed')
    import comtypes.client
    import uiautomation as auto

    with auto.UIAutomationInitializerInThread():
        try:
            uia = comtypes.client.GetModule('UIAutomationCore.dll')
            client = comtypes.client.CreateObject(uia.CUIAutomation, interface=uia.IUIAutomation)
            workbench = _Workbench(window, cancelled, client, uia)
            workbench.check()
            workbench.activate(auto)
            field = workbench.new_tab()
            workbench.submit(field, url)
            return workbench.verify(url)
        except BrowserFailure:
            raise
        except (comtypes.COMError, AttributeError, ValueError, OSError):
            raise BrowserFailure('unavailable') from None
