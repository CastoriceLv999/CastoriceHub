"""Opt-in Windows check with an isolated demo window. No real tool is invoked."""
from pathlib import Path
import os
import socket
import subprocess
import sys
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'castorice_backend'))
from agent import windows_review as win
from agent.native_reviews import Card


def observe(hwnd):
    C, W = win.C, win.W
    label = C.create_unicode_buffer(200)
    get = win.api(win.user, 'GetWindowTextW', C.c_int, W.HWND, W.LPWSTR, C.c_int)
    get(hwnd, label, len(label))
    print('Fixture dialog:', label.value)
    if label.value != 'Castorice Hub · 操作确认':
        return False
    if '--preview' in sys.argv:
        from PIL import ImageGrab
        preview = Path(__file__).resolve().parents[1]/'.dev-logs'/'owner-dialog.png'
        preview.parent.mkdir(exist_ok=True)
        ImageGrab.grab(window=hwnd).save(preview)
    return True


def child():
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        s.listen()
        print(s.getsockname()[1],os.getpid(),flush=True)
        s.settimeout(12)
        peer, addr = s.accept()
        with peer:
            owner = win.owner(addr[1],s.getsockname()[1])
            assert owner and owner.hwnd == int(sys.argv[2])
            assert win.owner(addr[1],s.getsockname()[1],owner.hwnd) == owner
            assert win.owner(addr[1],s.getsockname()[1],1) is None
            card = Card('测试启动确认', '仅为界面验证，不会执行任何程序。\n\n示例应用 · 无真实操作',
                        'Castorice Hub · 本地测试', (), True)
            stop = threading.Event()
            timer = threading.Timer(8,stop.set)
            timer.daemon = True
            timer.start()
            try:
                decision=win.dialog(owner,card,stop)
                assert decision==('deny',None),decision
            finally:
                timer.cancel()


def run():
    C,W,user,api=win.C,win.W,win.user,win.api
    create=api(user,'CreateWindowExW',W.HWND,W.DWORD,W.LPCWSTR,W.LPCWSTR,W.DWORD,
               C.c_int,C.c_int,C.c_int,C.c_int,W.HWND,W.HMENU,W.HINSTANCE,C.c_void_p)
    destroy=api(user,'DestroyWindow',W.BOOL,W.HWND)
    peek=api(user,'PeekMessageW',W.BOOL,C.POINTER(W.MSG),W.HWND,W.UINT,W.UINT,W.UINT)
    dispatch=api(user,'DispatchMessageW',W.LPARAM,C.POINTER(W.MSG))
    get_owner=api(user,'GetWindow',W.HWND,W.HWND,W.UINT)
    frame=create(0,'STATIC','Castorice Hub · 审批窗口测试',0x10cf0000,180,140,740,510,None,None,None,None)
    assert frame
    try:
        with subprocess.Popen([sys.executable,'-B',__file__,'child',str(frame)],stdout=subprocess.PIPE,
                              text=True,creationflags=subprocess.CREATE_NO_WINDOW) as p:
            port, child_pid = map(int, p.stdout.readline().split())
            with socket.create_connection(('127.0.0.1',port),timeout=6):
                observed=[]
                state=set()
                @win.callback
                def check(hwnd, _):
                    pid=W.DWORD()
                    win.process_id(hwnd,C.byref(pid))
                    if pid.value==child_pid and win.visible(hwnd) and get_owner(hwnd,4)==frame and not state:
                        state.add(hwnd)
                        def inspect():
                            time.sleep(.65)
                            try:
                                if observe(hwnd):
                                    observed.append(hwnd)
                            finally:
                                if get_owner(hwnd,4)==frame:
                                    win.post(hwnd,0x0010,0,0)
                        threading.Thread(target=inspect,daemon=True).start()
                    return True
                msg=W.MSG()
                limit=time.monotonic()+15
                while p.poll() is None and time.monotonic()<limit:
                    while peek(C.byref(msg),None,0,0,1):
                        dispatch(C.byref(msg))
                    win.windows(check,0)
                    time.sleep(.03)
                assert p.wait(timeout=3)==0 and observed and win.enabled(frame), (p.returncode,state,bool(win.enabled(frame)))
                print('TCP owner, bound native dialog, dismiss and re-enable OK')
    finally:
        destroy(frame)


if __name__ == '__main__':
    if os.name!='nt':
        raise SystemExit('Windows only')
    if len(sys.argv)>1 and sys.argv[1]=='child':
        child()
    else:
        run()
