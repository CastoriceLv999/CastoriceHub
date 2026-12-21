"""One visible, Hub-owned Playwright profile. Only fixed RPCs are accessible to the adapter."""
from __future__ import annotations

import asyncio
from contextlib import suppress
import json
from pathlib import Path
import re
import shutil

from .browser_network import public_proxy
from .mcp_bridge import BridgeError, public_url

METHODS = {'browser_navigate': {'url'}, 'browser_evaluate': {'function'}, 'browser_click': {'target'},
           'browser_type': {'target', 'text', 'submit'}, 'browser_snapshot': set(),
           'browser_press_key': {'key'}, 'browser_close': set()}

# Never concatenate user input, tool results or model output into JavaScript.
PAGE = """() => {
 const clean = t => (t||'').replace(/\\s+/g,' ').trim().slice(0,160);
 return {url:location.href, title:clean(document.title),
   links:Array.from(document.links).filter(a=>a.href.startsWith('https://') && a.href.length<=1200 &&
      a.getClientRects().length).slice(0,110).map(a=>({url:a.href,title:clean(a.innerText||a.title||a.getAttribute('aria-label'))}))};
}"""
_PLAYER = """async () => {
 const area = v => { const r = v.getBoundingClientRect(); return Math.max(0,Math.min(innerWidth,r.right)-Math.max(0,r.left))
   * Math.max(0,Math.min(innerHeight,r.bottom)-Math.max(0,r.top)); };
 const v = [...document.querySelectorAll('video')].filter(v=>area(v)>10000 && getComputedStyle(v).visibility!=='hidden')
    .sort((a,b)=>area(b)-area(a))[0];
 if (!v) return {state:'missing',url:location.href};
 try { ACTION } catch (_) { return {state:'blocked',url:location.href}; }
 const t = v.currentTime;
 if (!v.paused && !v.ended) await new Promise(r=>setTimeout(r,850));
 return {url:location.href, fullscreen:!!document.fullscreenElement,
   state:v.error?'error':v.ended?'ended':v.paused?'paused':
    (v.isConnected && !v.seeking && v.readyState>=2 && v.currentTime>t+0.03 ? 'playing':'waiting')};
}"""
MEDIA = {name: _PLAYER.replace('ACTION', op) for name, op in {
    'status': '', 'play': 'if(v.paused) await Promise.race([v.play(),new Promise(r=>setTimeout(r,3000))]);',
    'pause': 'v.pause();', 'fullscreen': 'if(!document.fullscreenElement) await v.requestFullscreen();',
    'exit_fullscreen': 'if(document.fullscreenElement) await document.exitFullscreen();'}.items()}


class VisibleSession:
    def __init__(self, data_dir):
        self.root = Path(data_dir).resolve() / '.hub-browser'
        self.lock = asyncio.Lock()
        self.task = None
        self.queue = None
        self.last_url = ''
        self.owner = None
        self.epoch = 0

    @property
    def active(self):
        return bool(self.task and not self.task.done())

    def inventory(self):
        return dict(open=self.active, saved=self.root.is_dir(), busy=self.lock.locked())

    def _check(self):
        if self.root.is_symlink() or self.root.is_junction() or self.root.resolve() != self.root:
            raise BridgeError('path')
        if self.root.exists() and not (self.root / '.owned').is_file():
            raise BridgeError('path')

    async def _serve(self, server, queue):
        try:
            self._check()
            self.root.mkdir(exist_ok=True, parents=True)
            (self.root / '.owned').touch()
            async with public_proxy() as proxy, server.connect(None, visible=(self.root / 'profile', proxy)) as session:
                inventory = {t.name: t.input_schema for t in (await session.list_tools()).tools}
                for name, fields in METHODS.items():
                    schema = inventory.get(name, {})
                    if not schema or not fields <= set(schema.get('properties', {})) or not set(schema.get('required', ())) <= fields:
                        raise BridgeError('incompatible')
                while True:
                    job = await queue.get()
                    if job is None:
                        with suppress(Exception):
                            async with asyncio.timeout(5):
                                await session.call_tool('browser_close', {})
                        return
                    method, args, reply = job
                    if reply.cancelled():
                        continue
                    response = await session.call_tool(method, args)
                    if not reply.done():
                        raw = '\n'.join(x.text for x in response.content if x.type == 'text')
                        reply.set_result(None if response.is_error else raw[:240000])
        except Exception:
            return

    async def rpc(self, server, allowed, method, **args):
        if method not in METHODS or set(args) != METHODS[method] or method == 'browser_close':
            raise BridgeError('incompatible')
        if method == 'browser_evaluate' and args['function'] not in (PAGE, *MEDIA.values()):
            raise BridgeError('incompatible')
        if method == 'browser_navigate':
            public_url(args['url'])
        if not allowed():
            raise BridgeError('disabled')
        if not self.active:
            if method != 'browser_navigate':
                raise BridgeError('navigate')
            self.queue = asyncio.Queue(maxsize=1)
            self.task = asyncio.create_task(self._serve(server, self.queue))
        task = self.task
        reply = asyncio.get_running_loop().create_future()
        self.queue.put_nowait((method, args, reply))
        try:
            done, _ = await asyncio.wait([reply, task], timeout=35, return_when=asyncio.FIRST_COMPLETED)
            if not allowed():
                raise BridgeError('disabled')
            if task in done or reply not in done or reply.result() is None:
                raise BridgeError('operation')
            return reply.result()
        except BaseException:
            reply.cancel()
            self.invalidate()
            raise

    def invalidate(self):
        self.epoch += 1
        self.last_url, self.owner = '', None
        if self.active:
            self.task.cancel()

    async def close(self):
        self.epoch += 1
        self.last_url, self.owner = '', None
        if self.active:
            if self.lock.locked() or not self.queue.empty():
                self.task.cancel()
            else:
                self.queue.put_nowait(None)
            await asyncio.gather(self.task, return_exceptions=True)

    async def clear(self):
        if self.lock.locked():
            raise BridgeError('busy')
        await self.close()
        async with self.lock:
            self._check()
            if self.root.exists():
                await asyncio.to_thread(shutil.rmtree, self.root)


def result(raw):
    match = re.search(r'(?m)^### Result\s*\n', raw)
    if match:
        with suppress(ValueError, RecursionError):
            value, _ = json.JSONDecoder().raw_decode(raw[match.end():])
            if isinstance(value, dict) and isinstance(value.get('url'), str):
                public_url(value['url'])
                return value
    raise BridgeError('operation')
