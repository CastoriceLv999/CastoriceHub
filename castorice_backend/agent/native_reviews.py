"""Owner-only confirmations for paired desktop clients. No client approves itself."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import secrets
import tempfile
import threading
import weakref

from . import windows_review
from .chat_review import Slot
from .desktop import _direct_request
from .md_protocol import client_label, digest

# Longer reviews, code and data export use the full, existing settings surface.
LABELS = {
    'shared_model_config': '更改全局 Agent 模型与 API', 'app_permission':'申请工具权限',
    'launch_app': '启动应用', 'search_apps': '查找应用', 'close_app': '退出应用',
    'open_folder': '打开文件夹', 'open_url': '打开网址',
    'mcp_browser': '使用专用浏览器', 'mcp_displays': '读取显示器信息',
}


@dataclass(frozen=True)
class Card:
    title: str
    summary: str
    footer: str
    targets: tuple[str, ...]
    remember: bool
    theme: str = ""


def stamp(target):
    # Only a local executable with its original identity and bytes is reusable.
    if target.kind != 'app' or not target.identity:
        return ''
    try:
        with open(target.location, 'rb') as stream:
            checksum = hashlib.file_digest(stream, 'sha256').hexdigest()
        return digest([target.grant_id, checksum])
    except OSError:
        return ''


class LaunchApprovals:
    """Separate from legacy global grants. All writes originate on the service event loop."""
    def __init__(self, directory):
        self.file = Path(directory) / 'paired-app-approvals.json'
        self.records = {}
        try:
            if not self.file.is_symlink() and self.file.stat().st_size < 1024*1024:
                items = json.loads(self.file.read_text('utf-8'))
                if isinstance(items, list):
                    for item in items[:256]:
                        keys = {'id','scope','target','name','path'}
                        if isinstance(item, dict) and set(item) == keys and all(
                                isinstance(v,str) and v and v.isprintable() for v in item.values()):
                            self.records[item['id']] = item
        except (OSError, ValueError, RecursionError):
            pass

    @staticmethod
    def scope(row):
        return digest([row['pairing_id'], row['generation'], row['revision']])

    def find(self, scope, target):
        if not target:
            return None
        return next((r for r in self.records.values() if r['scope']==scope and r['target']==target), None)

    def commit(self, items):
        if len(items) > 256 or self.file.is_symlink():
            return False
        tmp = None
        try:
            raw = json.dumps(list(items.values()),ensure_ascii=False).encode('utf8')
            if len(raw) >= 1024*1024:
                return False
            with tempfile.NamedTemporaryFile(dir=self.file.parent,delete=False) as f:
                tmp = Path(f.name)
                f.write(raw)
            tmp.replace(self.file)
            self.records = items
            return True
        except OSError:
            return False
        finally:
            if tmp:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass

    def remember(self, scope, target, key):
        if not key:
            return False
        items = {k:r for k,r in self.records.items()
                 if not (r['scope']==scope and r['path']==target.location)}
        uid = secrets.token_hex(16)
        items[uid] = dict(id=uid,scope=scope,target=key,name=target.name,path=target.location)
        return self.commit(items)

    def revoke(self, scope, uid):
        if self.records.get(uid,{}).get('scope') != scope:
            return False
        return self.commit({k:r for k,r in self.records.items() if k!=uid})

    def prune(self, rows):
        scopes = {self.scope(row) for row in rows}
        kept = {k:r for k,r in self.records.items() if r['scope'] in scopes}
        if len(kept) != len(self.records):
            self.commit(kept)

    def public(self, rows):
        ids = {self.scope(row):row['pairing_id'] for row in rows}
        return [dict(id=r['id'], pairing_id=ids[r['scope']], name=r['name'], path=r['path'])
                for r in self.records.values() if r['scope'] in ids]


class Review:
    """One request, one verified peer and (for direct launch) one resolved application."""
    def __init__(self, manager, window, row, current):
        self.manager, self.window, self.current = manager, window, current
        self.client, self.scope = row['client_id'], manager.saved.scope(row)
        self.short_id = row['pairing_id'][:8]
        self.remember_key = ''
        self.saved_id = ''
        self.persist = False
        self.provisional = False
        self.native_approved = False
        self.chat = False
        self.targets = {}

    def card(self, event):
        options = self.targets.pop(event.step_id, ())
        if not options or len(options) != (len(event.targets) if event.targets else 1):
            return None
        return Slot(event.step_id, self.window, options, f'请求方  {client_label(self.client)}   ·   配对 {self.short_id}',
                    bool(self.remember_key and 'always' in (event.choices or ())),self.provisional)

    def action_card(self,event):
        title=LABELS.get(event.tool,{'run_host_code':'执行本机代码','mcp_setup':'配置 MCP 服务',
                                     'code_project_read':'读取项目','code_project_patch':'确认项目变更',
                                     'code_project_undo':'撤销项目变更'}.get(event.tool,'调用工具'))
        summary=event.arguments_summary or event.tool
        if getattr(event,'cost_estimate',None):
            summary=f'预计费用 {event.cost_estimate.amount} {event.cost_estimate.currency}\n'+summary
        targets=tuple((str(name),'') for name in event.targets or ())
        footer=f'请求方  {client_label(self.client)}   ·   配对 {self.short_id}'
        return Slot(event.step_id,self.window,targets,footer,False,
                    action=(title,event.tool,summary))

    def cloud_scope(self,body,turn,event,revision):
        # A login ID can narrow consent but cannot create it. Only the native
        # click handler can authorize the verified peer, route and destination.
        if (not body.login_id or not body.inline_review or body.host or body.context
                or len(body.messages)>2*body.history_rounds+1 or len(body.messages)%2!=1
                or any(m.role!=('user' if i%2==0 else 'assistant') for i,m in enumerate(body.messages))
                or event.tool not in ('cloud_inference','cloud_tool')
                or turn._team or turn._attachments or turn._images or turn._sources
                or turn._coordination or turn._steering or event.targets
                or not turn._cloud_guard or not turn._cloud_destination):
            return None
        # Only the exact, text-only cloud preview created by api.py qualifies.
        try:
            preview=json.loads(event.arguments_summary.partition('\n\n')[2])
        except (ValueError,TypeError,RecursionError):
            return None
        expected={'prompt':body.messages[-1].content}
        if len(body.messages)>1:
            expected['history']=[m.model_dump() for m in body.messages[:-1]]
        if body.history_budget:
            def tokens(s):
                ascii_chars=sum(ord(ch)<128 for ch in s)
                return 4+(ascii_chars+2)//3+sum(3 if ord(ch)>65535 else 2 for ch in s if ord(ch)>=128)
            if sum(tokens(m.content) for m in body.messages[:-1])>body.history_budget:
                return None
        if preview!=expected or turn._prompt!=body.messages[-1].content:
            return None
        return (self.scope,self.window.pid,self.window.hwnd,body.login_id,body.route_id,
                revision,turn._cloud_destination,event.tool,body.dispatch,tuple(body.tools),body.thinking,body.history_rounds,body.history_budget)

    def cloud_card(self, event, destination):
        if event.targets or not event.arguments_summary or 'once' not in (event.choices or ()):
            return None
        if event.tool not in ('cloud_inference','cloud_tool','cloud_export'):
            return None
        title = {'cloud_inference':'云端推理','cloud_export':'发送工具结果','cloud_tool':'云端请求'}[event.tool]
        footer = f'请求方  {client_label(self.client)}   ·   配对 {self.short_id}'
        return Slot(event.step_id,self.window,(),footer,False,
                    cloud=(title,destination,event.arguments_summary))

    async def chat_choice(self, slot):
        try:
            # A hidden card must not block unrelated applications.
            lock = self.manager.chat_locks.setdefault(self.window.hwnd, asyncio.Lock())
            async with lock:
                if not self.current() or slot.stop.is_set():
                    return ('deny',None)
                result = await asyncio.to_thread(self.manager.render_chat,slot)
                if not result or result != slot.committed or not self.live():
                    return ('deny',None)
                return result
        except Exception:
            slot.failure='unavailable'
            return ('deny',None)
        finally:
            slot.stop.set()

    def live(self):
        return self.current() and self.window.current()

    async def reusable(self, prompt, target):
        if self.live() and _direct_request(prompt, target):
            self.remember_key = await asyncio.to_thread(stamp, target)
            old = self.manager.saved.find(self.scope, self.remember_key)
            if old and self.live():
                self.saved_id = old['id']
                return True
        return False

    def request_save(self):
        self.persist = bool(self.remember_key and self.native_approved and self.live())
        return self.persist

    async def valid(self, target):
        if self.provisional and not (self.native_approved or self.saved_id):
            return False
        if self.saved_id or self.persist:
            if not self.remember_key or await asyncio.to_thread(stamp, target) != self.remember_key:
                return False
            if self.saved_id and (self.manager.saved.find(self.scope,self.remember_key) or {}).get('id') != self.saved_id:
                return False
        return self.live()

    def save(self, target):
        return self.persist and self.live() and self.manager.saved.remember(self.scope,target,self.remember_key)

    async def ask(self, event):
        targets = tuple(event.targets or ())
        if (event.tool not in LABELS or len(event.arguments_summary)>1600 or len(targets)>8
                or any(len(t)>600 for t in targets)):
            return None
        remember = bool(event.tool=='launch_app' and 'always' in (event.choices or ())
                        and not targets and self.remember_key)
        summary = event.arguments_summary
        if self.provisional:
            summary = '此应用尚无本轮启动权限。允许后只启动下方确认的目标。\n\n' + summary
        card = Card(LABELS[event.tool], summary, f'请求方  {client_label(self.client)}    ·    配对 {self.short_id}',
                    targets, remember, getattr(event,"theme","") if event.tool=="shared_model_config" else "")
        async with self.manager.lock:
            if not self.live():
                return ('deny',None)
            stop = threading.Event()
            try:
                answer = await asyncio.to_thread(self.manager.show, self.window, card, stop)
            except (OSError, ValueError, AttributeError, RuntimeError):
                answer = None
            finally:
                stop.set()
            if not self.live() or (answer is None and self.provisional):
                return ('deny',None)
            if answer and answer[0]=='always' and not remember:
                return ('deny',None)
            return answer


class NativeReviews:
    def __init__(self, directory, locate=windows_review.owner, show=windows_review.dialog):
        self.saved = LaunchApprovals(directory)
        self.locate, self.show = locate, show
        self.lock = asyncio.Lock()
        self.chat_locks = weakref.WeakValueDictionary()
        self.cloud_sessions = {}

    @staticmethod
    def render_chat(slot):
        from .chat_window import Surface
        return Surface(slot).run()

    async def same_peer(self, request, window):
        peer, server = request.client, request.scope.get('server')
        if (not peer or not server or server[0]!='127.0.0.1' or peer.host!='127.0.0.1'
                or 'origin' in request.headers or 'sec-fetch-site' in request.headers):
            return False
        pid = await asyncio.to_thread(windows_review.peer_pid, peer.port, server[1])
        return bool(pid and pid==window.pid and server[1]==window.server_port)

    async def bind(self, request, hint, row, current):
        peer, server = request.client, request.scope.get('server')
        if (not peer or not server or peer.host != '127.0.0.1' or server[0] != '127.0.0.1'
                or 'origin' in request.headers or 'sec-fetch-site' in request.headers):
            return None
        try:
            window = await asyncio.to_thread(self.locate,peer.port,server[1],hint)
        except (OSError, AttributeError, ValueError):
            return None
        return Review(self, window, row, current) if window else None
