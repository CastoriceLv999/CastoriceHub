"""Optional live MCP smoke test. Synthetic, muted video, temporary profile, no account."""
import asyncio
import json
from pathlib import Path
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'castorice_backend'))
from agent.browser_network import public_proxy
from agent.browser_session import MEDIA
from agent.mcp_bridge import server_at

FIXTURE = """async () => {
 const c = document.createElement('canvas'); c.width=440; c.height=280;
 const ctx=c.getContext('2d'); const v=document.createElement('video');
 document.title='Hub · offline player test'; document.body.appendChild(v);
 v.muted=true; v.controls=true;
 setInterval(()=>{ctx.fillStyle='#382760';ctx.fillRect(0,0,440,280);
 ctx.fillStyle='#faf6ff';ctx.font='20px sans-serif';ctx.fillText('Castorice Hub / Media test',24,76);
 ctx.fillRect(25,190,performance.now()/8%390,6)},40);
 v.srcObject=c.captureStream(24);
 await v.play(); return v.muted;
}"""


async def main():
    server = server_at('playwright', Path(__file__).resolve().parents[1] / '.mcp/playwright')
    assert server.installed(), 'Install the pinned MCP package first.'
    with tempfile.TemporaryDirectory(prefix='hub-smoke-') as tmp:
        profile = Path(tmp)/'profile'
        async with public_proxy() as proxy, server.connect(None, visible=(profile,proxy)) as session:
            async def call(method, **kw):
                item = await session.call_tool(method, kw)
                assert not item.is_error, method
                return item.content[0].text
            try:
                await call('browser_navigate', url='about:blank')
                await call('browser_evaluate', function=FIXTURE)
                for action in ['status','pause','play','fullscreen','exit_fullscreen']:
                    raw = await call('browser_evaluate', function=MEDIA[action])
                    data = json.JSONDecoder().raw_decode(raw.split('### Result',1)[1].strip())[0]
                    print(action, data, flush=True)
                    if action == 'fullscreen' and data['state'] == 'blocked':
                        print('Browser denied fullscreen; checking that it remains off.')
                        check = await call('browser_evaluate', function=MEDIA['status'])
                        assert json.JSONDecoder().raw_decode(check.split('### Result',1)[1].strip())[0]['fullscreen'] is False
                        continue
                    assert data['state'] == ('paused' if action == 'pause' else 'playing')
                    assert data['fullscreen'] == (action == 'fullscreen')
            finally:
                await call('browser_close')
        assert (profile/'Default').is_dir()


if __name__=='__main__':
    asyncio.run(main())
