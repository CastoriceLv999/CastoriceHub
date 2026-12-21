"""Open a reviewed local EXE in a disposable Windows process and observe the result.

The helper owns its own DLL search settings and environment. No process-wide
loader changes are made in the multi-threaded Hub. Only the parent authorizes
dispatch. No model-supplied command lines, shortcut paths or shell strings.
"""
from __future__ import annotations

import asyncio
import ctypes as ct
from ctypes import wintypes as wt
import multiprocessing
import os
from pathlib import Path
import time

from .windows_apps import Target, _environment, file_target

WINDOW_WAIT = 10.0
STABLE = 1.5
EARLY_EXIT = 4.0


def _api(dll, name, result, *args):
    fn = getattr(dll, name)
    fn.argtypes, fn.restype = args, result
    return fn


def _clean_worker():
    # PyInstaller recommends SetDllDirectoryW(NULL) before launching a
    # program with its own dependencies. Only run here, never in the server.
    if multiprocessing.parent_process() is None:
        raise RuntimeError('Not a launch worker')
    kernel = ct.WinDLL('kernel32', use_last_error=True)
    if not _api(kernel, 'SetDllDirectoryW', wt.BOOL, wt.LPCWSTR)(None):
        raise ct.WinError(ct.get_last_error())
    clean = _environment()
    for k in set(os.environ) - set(clean):
        del os.environ[k]
    os.environ.update(clean)


class _ShellInfo(ct.Structure):
    _fields_ = [
        ('size',wt.DWORD), ('mask',wt.ULONG), ('hwnd',wt.HWND), ('verb',wt.LPCWSTR),
        ('file',wt.LPCWSTR), ('args',wt.LPCWSTR), ('directory',wt.LPCWSTR),
        ('show',ct.c_int), ('instance',wt.HINSTANCE), ('id_list',ct.c_void_p),
        ('class_name',wt.LPCWSTR), ('class_key',wt.HKEY), ('hot_key',wt.DWORD),
        ('icon',wt.HANDLE), ('process',wt.HANDLE),
    ]


def _shell_open(path):
    shell = ct.WinDLL('shell32', use_last_error=True)
    ole = ct.WinDLL('ole32')
    init = _api(ole, 'CoInitializeEx', ct.c_long, ct.c_void_p, wt.DWORD)
    execute = _api(shell, 'ShellExecuteExW', wt.BOOL, ct.POINTER(_ShellInfo))
    if init(None, 0x2 | 0x4) < 0:  # STA, disable OLE1 DDE
        raise OSError('Cannot initialize shell')
    try:
        info = _ShellInfo()
        info.size = ct.sizeof(info)
        info.mask = 0x40 | 0x100 | 0x400  # NOCLOSEPROCESS, NOASYNC, FLAG_NO_UI
        info.verb, info.file, info.directory, info.show = 'open', path, str(Path(path).parent), 1
        if not execute(ct.byref(info)):
            raise ct.WinError(ct.get_last_error())
        return info.process
    finally:
        _api(ole, 'CoUninitialize', None)()


def _visible_windows(path):
    """Collect only (PID, HWND) for the exact application. Never record captions."""
    from . import windows_close as wc
    result = set()
    iconic = _api(wc._user, 'IsIconic', wt.BOOL, wt.HWND)
    rect = _api(wc._user, 'GetWindowRect', wt.BOOL, wt.HWND, ct.POINTER(wt.RECT))
    hung = _api(wc._user, 'IsHungAppWindow', wt.BOOL, wt.HWND)
    cloaked = _api(ct.WinDLL('dwmapi'), 'DwmGetWindowAttribute', ct.c_long,
                   wt.HWND, wt.DWORD, ct.c_void_p, wt.DWORD)

    @wc._callback
    def visit(hwnd, unused):
        if not wc._visible(hwnd) or iconic(hwnd) or wc._owner(hwnd,4):
            return True
        pid, box = wt.DWORD(), wt.RECT()
        wc._pid(hwnd, ct.byref(pid))
        if not pid.value or not rect(hwnd, ct.byref(box)) or box.right <= box.left or box.bottom <= box.top:
            return True
        proc = wc._open(0x1000,False,pid.value)
        if not proc:
            return True
        try:
            name, size = ct.create_unicode_buffer(32768), wt.DWORD(32768)
            if not wc._path(proc,0,name,ct.byref(size)) or os.path.normcase(name.value) != path:
                return True
            hidden = wt.DWORD()
            if cloaked(hwnd,14,ct.byref(hidden),ct.sizeof(hidden)) == 0 and hidden.value:
                return True
            if not hung(hwnd):
                result.add((pid.value, hwnd))
        finally:
            wc._close(proc)
        return True
    if not wc._enum(visit,0):
        raise OSError('Window enumeration failed')
    return result


def _observe(before, pid, window_scan, exit_code, clock=time.monotonic, sleep=time.sleep):
    """An existing window, a launcher handoff and a new stable window differ."""
    start = clock()
    appeared = {}
    while True:
        now = clock()
        code = exit_code()
        windows = window_scan()
        new = windows - before
        appeared = {w: appeared.get(w,now) for w in new}
        elapsed = now-start
        stable = any(now-seen >= STABLE for seen in appeared.values())
        if elapsed >= EARLY_EXIT and stable:
            if code in (None,0) or any(w[0]!=pid and now-t>=STABLE for w,t in appeared.items()):
                return {'status':'window'}
        if code is not None and code != 0 and not new:
            return {'status':'exited','exit_code':code}
        if elapsed >= WINDOW_WAIT or (code == 0 and elapsed >= EARLY_EXIT and not new):
            if code is not None and code != 0:
                return {'status':'exited','exit_code':code}
            if windows & before:
                return {'status':'existing'}
            if code == 0:
                return {'status':'handoff','exit_code':0}
            return {'status':'running' if pid else 'unconfirmed'}
        sleep(.25)


def _run(target):
    key = target.key
    def scan():
        return _visible_windows(key)
    try:
        before = scan()
    except OSError:
        before = None
    current = file_target(target.name,Path(target.location),folder=False)
    if target.kind != 'app' or not current or current.grant_id != target.grant_id:
        return {'status':'changed'}
    handle = _shell_open(target.location)
    from . import windows_close as wc
    try:
        pid = _api(wc._kernel, 'GetProcessId', wt.DWORD, wt.HANDLE)(handle) if handle else 0
        def exit_code():
            if not handle:
                return None
            wait = wc._wait(handle,0)
            if wait == 258:
                return None
            code = wt.DWORD()
            if wait or not _api(wc._kernel,'GetExitCodeProcess',wt.BOOL,wt.HANDLE,ct.POINTER(wt.DWORD))(
                    handle,ct.byref(code)):
                raise OSError('Unknown process status')
            return code.value
        if before is None:
            return {'status':'unconfirmed'}
        return _observe(before, pid, scan, exit_code)
    except Exception:
        # Delivery may already have occurred. Never retry based on an observation error.
        return {'status':'unconfirmed'}
    finally:
        if handle:
            wc._close(handle)


def _worker(pipe, target):
    with pipe:
        _clean_worker()
        # Do not dispatch if the parent was cancelled or failed during startup.
        pipe.send('ready')
        if not pipe.poll(12) or pipe.recv() != 'launch':
            return
        try:
            report = _run(target)
        except OSError as exc:
            report = {'status':'denied' if getattr(exc,'winerror',None) == 1223 else 'failed'}
        pipe.send(report)


async def _read(pipe, worker, timeout):
    deadline = time.monotonic()+timeout
    while not pipe.poll():
        if not worker.is_alive() or time.monotonic() >= deadline:
            raise TimeoutError('Launch worker unavailable')
        await asyncio.sleep(.06)
    return pipe.recv()


async def start_application(target: Target, guard) -> dict:
    ctx = multiprocessing.get_context('spawn')
    receive, send = ctx.Pipe()
    process = ctx.Process(target=_worker, args=(send,target), daemon=True)
    sent = False
    try:
        process.start()
        send.close()
        if await _read(receive,process,12) != 'ready' or not guard():
            return {'status':'changed'}
        receive.send('launch')
        sent = True
        return await _read(receive,process,22)
    except (EOFError, OSError, ValueError, RuntimeError):
        return {'status':'unconfirmed' if sent else 'failed'}
    finally:
        receive.close()
        send.close()
        if process.pid:
            await asyncio.to_thread(process.join,.4)
            if not process.is_alive():
                process.close()
