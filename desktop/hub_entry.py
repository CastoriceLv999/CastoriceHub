"""Windows user-session launcher for the Castorice hub. No Electron or admin service required."""
from __future__ import annotations

import argparse
import asyncio
import http.client
import json
import multiprocessing
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import time

FROZEN = bool(getattr(sys, 'frozen', False))
ROOT = Path(sys.executable if FROZEN else __file__).resolve().parent
DATA = Path(os.getenv('CASTORICE_DATA_DIR') or Path(os.environ.get('APPDATA', Path.home())) / 'Castorice AI').resolve()
PORT = int(os.getenv('CASTORICE_HUB_PORT', '18573'))
HOST = '127.0.0.1'
ORIGIN = f'http://{HOST}:{PORT}'
STATE = DATA / 'hub-session.json'
STOP = DATA / 'hub-stop'
VERSION = '1.7.0-preview.25'
EDITION = ('full' if (ROOT / 'team').is_dir() else 'lite') if FROZEN else 'source'


def read_state():
    try:
        info = json.loads(STATE.read_text('utf-8'))
        if isinstance(info, dict) and info.get('port') == PORT and isinstance(info.get('instance'), str):
            return info
    except (ValueError, OSError):
        pass
    return {}


def get(path):
    conn = http.client.HTTPConnection(HOST, PORT, timeout=1)
    try:
        conn.request('GET', path)
        response = conn.getresponse()
        if response.status == 200:
            data = json.loads(response.read(4096))
            if isinstance(data, dict):
                return data
    except (OSError, ValueError, http.client.HTTPException):
        pass
    finally:
        conn.close()
    return {}


def status():
    info = get('/api/hub/status')
    if info.get('instance') and info['instance'] == read_state().get('instance'):
        return dict(ready=not info.get('draining'), owner='hub', version=info.get('version'),
                    edition=info.get('edition'), origin=ORIGIN, managed=bool(info.get('managed')),
                    leases=info.get('leases', 0), in_use=bool(info.get('in_use')))
    if not info and PORT == 18573 and get('/api/v1/host/discovery').get('service') == 'castorice-agent':
        return dict(ready=True, owner='desktop', origin=ORIGIN)
    return dict(ready=False, owner=None, origin=ORIGIN)


def stopping(instance):
    try:
        return STOP.read_text('ascii') in (instance, instance + '.idle')
    except (OSError, ValueError):
        return False


def mount_web(app, web):
    import mimetypes
    from fastapi.staticfiles import StaticFiles

    # Use the local file responder (HEAD/Range and conditional GET). Windows
    # installations may override the extension via file associations.
    mimetypes.add_type('video/mp4', '.mp4')
    app.router.routes[:] = [r for r in app.router.routes if getattr(r, 'path', None) != '/']
    app.mount('/', StaticFiles(directory=web, html=True), name='hub')


def serve():
    state = read_state()
    current = state.get('instance')
    if not current:
        return 2
    # Claim the public port before importing main (opens the database and recovers interrupted turns).
    with socket.socket() as sock:
        if hasattr(socket, 'SO_EXCLUSIVEADDRUSE'):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        sock.bind((HOST, PORT))
        web = ROOT / 'web' if FROZEN else ROOT.parent / 'castorice_vue' / 'dist'
        if not (web / 'index.html').is_file():
            raise RuntimeError('Build the web UI before starting the hub')
        if not FROZEN:
            sys.path.insert(0, str(ROOT.parent / 'castorice_backend'))
        os.environ['CASTORICE_DATA_DIR'] = str(DATA)
        os.environ['CASTORICE_WEB_DIR'] = str(web)
        import uvicorn
        from main import app, hub_service
        hub_service.managed = bool(state.get('managed'))
        if os.name == 'nt':
            from agent.native_reviews import NativeReviews
            hub_service.native_reviews = NativeReviews(DATA)

        @app.get('/api/hub/status')
        async def identity():
            return dict(instance=current, version=VERSION, edition=EDITION, protocol=1, dispatch=1,
                        lifecycle=1, **hub_service.status())

        mount_web(app, web)
        server = uvicorn.Server(uvicorn.Config(app, host=HOST, port=PORT, log_level='warning',
                                               timeout_graceful_shutdown=5))
        async def monitor():
            while True:
                await asyncio.sleep(.4)
                if read_state().get('instance') != current:
                    server.should_exit = True
                    return
                if stopping(current):
                    try:
                        update = STOP.read_text('ascii') == current + '.idle'
                    except OSError:
                        continue
                    if hub_service.drain(update=update):
                        server.should_exit = True
                        return
                    STOP.unlink(missing_ok=True)
                elif hub_service.managed and hub_service.drain(idle=True):
                    server.should_exit = True
                    return

        async def run():
            watcher = asyncio.create_task(monitor())
            try:
                await server.serve(sockets=[sock])
            finally:
                watcher.cancel()
                await asyncio.gather(watcher, return_exceptions=True)
        asyncio.run(run())
        return 0 if server.started else 1


def spawn(command):
    cmd = [sys.executable] + ([] if FROZEN else [str(Path(__file__).resolve())]) + [command]
    with (DATA / 'hub.log').open('ab') as log:
        return subprocess.Popen(cmd, cwd=ROOT, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))


def supervise(managed=False):
    import msvcrt
    with (DATA / 'hub.lock').open('a+b') as lock:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            return 3
        if status()['ready']:
            return 0
        instance = secrets.token_hex(16)
        temporary = STATE.with_suffix('.tmp')
        temporary.write_text(json.dumps(dict(instance=instance, port=PORT, version=VERSION, managed=managed)), 'utf-8')
        temporary.replace(STATE)
        try:
            # Recover the service, never replay a turn. Back off and bound consecutive failures.
            failures = 0
            while not stopping(instance):
                start = time.monotonic()
                code = spawn('_serve').wait()
                if code == 0 or stopping(instance):
                    return 0
                failures = 1 if time.monotonic() - start > 180 else failures + 1
                if failures > 3:
                    return code
                time.sleep(2 ** (failures - 1))
        finally:
            STATE.unlink(missing_ok=True)
            if stopping(instance):
                STOP.unlink(missing_ok=True)
    return 0


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('command', nargs='?', default='start',
                    choices=['start', 'managed-start', 'status', 'open', 'stop', 'stop-if-idle',
                             'restart', '_watch', '_managed', '_serve'])
    parser.add_argument('--version', action='version', version=VERSION)
    cmd = parser.parse_args().command
    if not 1024 <= PORT <= 65535:
        parser.error('Invalid loopback port')
    if cmd == '_serve':
        return serve()
    if cmd in ('_watch', '_managed'):
        return supervise(managed=cmd == '_managed')
    result = status()
    if cmd in ('stop', 'stop-if-idle', 'restart'):
        if result.get('in_use') or (cmd == 'stop-if-idle' and result['ready'] and not result.get('managed')):
            print(json.dumps(dict(result, error='hub_in_use')))
            return 3
        if result['owner'] == 'desktop':
            print(json.dumps(dict(result, error='exit_from_desktop_tray')))
            return 2
        instance = read_state().get('instance')
        if instance:
            STOP.write_text(instance + ('.idle' if cmd == 'stop-if-idle' else ''), 'ascii')
            for _ in range(150):
                if read_state().get('instance') != instance:
                    break
                if not stopping(instance):
                    print(json.dumps(dict(result, error='hub_in_use')))
                    return 3
                time.sleep(.1)
            else:
                print(json.dumps(dict(result, error='shutdown_timeout')))
                return 2
        result = status()
    if cmd in ('start', 'managed-start', 'restart', 'open') and not result['ready']:
        DATA.mkdir(parents=True, exist_ok=True)
        watcher = spawn('_managed' if cmd == 'managed-start' else '_watch')
        for _ in range(240):
            result = status()
            if result['ready'] or watcher.poll() not in (None, 0, 3):
                break
            time.sleep(.25)
        if not result['ready']:
            result['error'] = 'unavailable_check_port_and_hub_log'
    if cmd == 'open' and result['ready']:
        import webbrowser
        webbrowser.open(ORIGIN + '/')
    print(json.dumps(result))
    return 0 if result['ready'] or cmd in ('stop', 'stop-if-idle') else 1


if __name__ == '__main__':
    multiprocessing.freeze_support()
    sys.exit(main())
