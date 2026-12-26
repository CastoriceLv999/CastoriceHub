"""Standalone Windows fixture. No service, settings, launcher or network."""

import ctypes as C
import os
from pathlib import Path
import sys
import threading
import time
import tkinter as tk

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'castorice_backend'))
from agent import windows_review as win
from agent.chat_window import Surface, dpi, position
from agent.chat_review import Slot, Layout, Rect


class Demo:
    def __init__(self, root, check):
        self.root, self.check = root, check
        root.title('Castorice Hub    /    聊天审批预览    ·    仅模拟')
        root.configure(bg='#121B30')
        root.geometry('940x680')
        root.minsize(560, 520)
        root.protocol('WM_DELETE_WINDOW', self.close)
        root.bind('<F11>', lambda _: self.full())
        root.update()
        self.hwnd = win.ancestor(root.winfo_id(), 2)
        self.windowed = None
        get_dpi = win.api(win.user, 'GetDpiForWindow', win.W.UINT, win.W.HWND)
        self.density = lambda: get_dpi(self.hwnd) / 96
        self.scale, self.theme, self.active = 1.0, 'dark', True
        self.mode = 'chat'
        self.width = 296
        self.target = ('记事本', str(Path(os.environ['WINDIR']) / 'System32' / 'notepad.exe'))
        self.slot = self.surface = self.worker = None
        self.failed = None
        self.result = None
        self.actions = tk.Frame(root, bg='#121B30')
        self.actions.pack(fill='x', padx=15, pady=12)
        for name, fn in [
            ('新请求', self.new),
            ('选择应用', self.select_app),
            ('切换宽度', self.resize_card),
            ('多目标', lambda: self.new(True)),
            ('切换会话', self.switch),
            ('切换主题', self.theme_switch),
            ('全屏 F11', self.full),
            ('模拟断线', self.disconnect),
        ]:
            tk.Button(
                self.actions,
                text=name,
                command=fn,
                bg='#304266',
                fg='white',
                relief='flat',
                font=('Microsoft YaHei UI', 10),
                padx=7,
                pady=4,
            ).pack(side='left', padx=3)
        self.canvas = tk.Canvas(root, bg='#192641', highlightthickness=0)
        self.canvas.pack(expand=True, fill='both', padx=18, pady=(0, 12))
        self.canvas.bind('<Configure>', lambda _: self.frame())
        self.phase = 0
        self.started = time.monotonic()
        root.after(80, self.new)
        root.after(120, self.pulse)
        if check:
            root.after(100, root.focus_force)

    def visible(self):
        return win.visible(self.hwnd) and not win.iconic(self.hwnd)

    def current(self):
        return self.visible() and self.active

    def resize_card(self):
        self.width = {296: 368, 368: 470, 470: 296}[self.width]
        self.frame()

    def select_app(self):
        from tkinter.filedialog import askopenfilename

        selected = askopenfilename(
            parent=self.root, title='选择程序预览图标（不会启动）', filetypes=[('本机应用', '*.exe')]
        )
        if selected:
            path = Path(selected)
            self.target = (path.stem, str(path))
            self.new()

    def new(self, multi=False):
        self.hwnd = win.ancestor(self.root.winfo_id(), 2)
        if self.worker and self.worker.is_alive():
            self.slot.stop.set()
            self.root.after(60, lambda: self.new(multi))
            return
        self.mode, self.result = 'chat', None
        apps = [self.target]
        if multi:
            apps.append(('计算器', 'Microsoft.WindowsCalculator_8wekyb3d8bbwe!App'))
        self.slot = Slot('preview', self, apps, '请求方  Castorice Studio   ·   配对 demo0001', True)
        self.surface = Surface(self.slot)

        def run():
            try:
                self.result = self.surface.run() or ('offline', None)
            except Exception as exc:
                self.failed = exc
                self.result = ('error', None)

        self.worker = threading.Thread(target=run, daemon=True)
        self.worker.start()
        self.frame()

    def full(self):
        # Tk's fullscreen flag destroys the verified HWND on Windows.
        get = win.api(win.user, 'GetWindowLongW', win.W.LONG, win.W.HWND, C.c_int)
        set_style = win.api(win.user, 'SetWindowLongW', win.W.LONG, win.W.HWND, C.c_int, win.W.LONG)
        if self.windowed:
            style, x, y, w, h = self.windowed
            self.windowed = None
        else:
            r = win.W.RECT()
            win.get_rect(self.hwnd, C.byref(r))
            style = get(self.hwnd, -16)
            self.windowed = style, r.left, r.top, r.right - r.left, r.bottom - r.top
            style &= ~0x00CF0000
            x, y, w, h = 0, 0, self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        set_style(self.hwnd, -16, style)
        position(self.hwnd, None, x, y, w, h, 0x0024)
        self.frame()

    def switch(self):
        self.mode = 'other' if self.mode == 'chat' else 'chat'
        self.frame()

    def theme_switch(self):
        self.theme = 'light' if self.theme == 'dark' else 'dark'
        self.frame()

    def disconnect(self):
        self.slot.stop.set()
        self.frame()

    def frame(self):
        if not self.slot:
            return
        c = self.canvas
        w, h = c.winfo_width(), c.winfo_height()
        if w < 100 or h < 100:
            return
        top = c.winfo_rooty() - self.root.winfo_rooty()
        left = c.winfo_rootx() - self.root.winfo_rootx()
        s = min(self.density() * self.scale, (w - 44) / 310, (h - 32) / (self.slot.height + 128))
        s = max(0.75, min(s, 4.0))
        width = min(round(self.width * s), w - 40)
        x = (w - width) // 2
        y = round(97 * s)
        v = Rect(x=left, y=top, width=w, height=h)
        box = Rect(x=x + left, y=y + top, width=width, height=round(self.slot.height * s))
        visible = self.mode == 'chat' and self.visible()
        if self.mode == 'clip':
            visible = True
            v.height = y + 10
        if self.mode != 'silent':
            self.slot.update(
                Layout(
                    step_id='preview',
                    seq=self.slot.seq + 1,
                    visible=bool(visible),
                    theme=self.theme,
                    scale=s,
                    slot=box,
                    viewport=v,
                )
            )
        dark = self.theme == 'dark'
        bg, fg, muted = ('#192641', '#F3F6FF', '#B7C9E9') if dark else ('#E2EAFA', '#142649', '#465D7B')
        c.configure(bg=bg)
        c.delete('all')

        def label(text, x, y, px=14, color=fg):
            c.create_text(x, y, text=text, anchor='w', fill=color, font=('Microsoft YaHei UI', -round(px * s)))

        if self.mode == 'other':
            label('当前为另一会话。切回后可继续审批。', x, y)
            return
        label('帮我打开' + self.target[0][:13], x, round(24 * s), 16)
        avatar_y = round(66 * s)
        c.create_oval(
            x, avatar_y - round(18 * s), x + round(36 * s), avatar_y + round(18 * s), fill='#6B66A2', outline=''
        )
        label('C', x + round(13 * s), avatar_y, 14, 'white')
        label('Castorice', x + round(43 * s), avatar_y, 14, muted)
        if self.result:
            choice, index = self.result
            msg = dict(
                once='仅允许本次',
                always='始终允许该应用',
                deny='已拒绝',
                offline='连接已断开',
                error='预览异常',
            ).get(choice, choice)
            label(msg + ('    目标 ' + str(index + 1) if index is not None else ''), x, y + 22)
            label('模拟结束，未启动程序，也未保存授权。', x, y + 56, 13, muted)
            return
        label('等待授权', x + round(180 * s), round(66 * s), 12, muted)
        label(f'{self.width} DIP  ·  不执行操作或保存授权', x, y + box.height + round(20 * s), 12, muted)

    def pulse(self):
        self.frame()
        if self.check and self.slot:
            self.test()
        if self.active:
            self.root.after(120, self.pulse)

    def test(self):
        if self.failed or time.monotonic() - self.started > 20:
            self.failed = self.failed or RuntimeError((self.phase, self.slot.state, self.result))
            self.close()
            return
        state = self.slot.state
        if self.phase == 0 and state == 'visible':
            self.mode = 'clip'
        elif self.phase == 1 and state == 'clipped' and not self.surface.display:
            self.mode = 'chat'
            self.scale = 0.8
            self.theme_switch()
            self.full()
        elif self.phase == 2 and state == 'visible' and self.surface.display[-1] == 'light':
            self.full()
            self.switch()
        elif self.phase == 3 and state == 'hidden' and not self.surface.display:
            self.switch()
        elif self.phase == 4 and state == 'visible':
            self.mode = 'silent'
        elif self.phase == 5 and state == 'stale' and not self.surface.display:
            self.mode = 'chat'
            self.root.iconify()
            self.root.after(650, self.restore)
        elif self.phase == 6 and state == 'visible' and self.restored:
            self.disconnect()
        elif self.phase == 7 and self.result == ('offline', None) and not self.worker.is_alive():
            self.close()
        else:
            return
        self.phase += 1

    restored = False

    def restore(self):
        if self.surface.display:
            self.failed = RuntimeError('Card still active when minimized')
        self.root.deiconify()
        self.root.focus_force()
        self.restored = True

    def close(self):
        self.active = False
        if self.slot:
            self.slot.stop.set()
        self.root.destroy()


if __name__ == '__main__':
    if os.name != 'nt' or not dpi(-4):
        raise SystemExit('Requires Windows with per-monitor DPI v2')
    root = tk.Tk()
    demo = Demo(root, '--check' in sys.argv)
    root.mainloop()
    if demo.worker:
        demo.worker.join(2)
    if demo.failed:
        if demo.check and getattr(sys, 'frozen', False):
            raise SystemExit(1)
        raise demo.failed
    if demo.check:
        if demo.phase != 8:
            raise RuntimeError('Interrupted')
        print('PASS: show / clip / resize / fullscreen / switch / stale / minimize / disconnect')
