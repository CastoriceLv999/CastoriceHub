"""Smoke-test a private hub instance. Optional Studio test uses its actual Go bridge and local Ollama."""
import argparse
import concurrent.futures
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile

import httpx

ROOT = Path(__file__).resolve().parents[1]
STUDIO_TEST = r'''
package mdbridge

import (
    "context"
    "os"
    "strings"
    "testing"
    "time"
)

func TestHub(t *testing.T) {
    ctx, cancel := context.WithTimeout(context.Background(), 150*time.Second)
    defer cancel()
    client, err := New(os.Getenv("TEST_ROOT"), os.Getenv("TEST_BEARER"))
    if err != nil { t.Fatal(err) }
    cap, err := client.Discover(ctx)
    if err != nil { t.Fatal(err) }
    if !cap.Loopback || cap.Provider != "ollama" || len(cap.Tools) != 0 { t.Fatal("unexpected route") }
    req := Request{ID: NewID(), Route: cap.Route, Space:"sample", Session:"session", Lang:"zh-CN",
        Context: []Excerpt{{ID:"demo", Title:"Sample", Text:"The test project has 37 books."}},
        Messages: []Message{{Role:"user", Content:"How many books are in this project? Give the number in digits."}}}
    state := State{ID:req.ID, Status:"running"}
    var text string
    err = client.Start(ctx, cap, req, func(e Event) { state.Apply(e, &text) })
    if err != nil { t.Fatal(err) }
    if state.Status != "completed" || !strings.Contains(text, "37") { t.Fatal("wrong answer or stream status", state.Status) }
    saved, err := client.Get(ctx, req.ID)
    if err != nil || !state.Reconcile(saved, &text) || !strings.Contains(text,"37") { t.Fatal("recovery failed",err) }
    err = client.Start(ctx, cap, req, func(e Event) { t.Fatal("replayed") })
    if code, _ := Status(err); code != 409 { t.Fatal("replay expected HTTP 409", err) }
}
'''


def check_background(http, web):
    url = '/media/Castorice.mp4'
    video = web / url.lstrip('/')
    if not video.is_file():
        return  # An open-source build can omit the local artwork.
    size = video.stat().st_size
    headers = http.head(url).raise_for_status().headers
    assert headers['content-type'] == 'video/mp4'
    assert int(headers['content-length']) == size
    assert headers['accept-ranges'] == 'bytes'
    with video.open('rb') as source:
        for span, start in [('0-31', 0), ('-32', size - 32)]:
            response = http.get(url, headers={'Range': 'bytes=' + span})
            assert response.status_code == 206
            assert response.headers['content-range'] == f'bytes {start}-{start+31}/{size}'
            source.seek(start)
            assert response.content == source.read(32)
    print('Original background, video/mp4 and first/last byte ranges OK', flush=True)


def run():
    parser = argparse.ArgumentParser()
    parser.add_argument('--exe', type=Path)
    parser.add_argument('--studio', '--md', dest='studio', type=Path, help='Optional path to Castorice Studio source. Runs a local model.')
    parser.add_argument('--go', default='go')
    args = parser.parse_args()
    cli = [str(args.exe.resolve())] if args.exe else [sys.executable, str(ROOT / 'desktop/hub_entry.py')]
    with tempfile.TemporaryDirectory() as tmp, socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
        sock.close()
        env = dict(os.environ, CASTORICE_DATA_DIR=tmp, CASTORICE_HUB_PORT=str(port),
                   DASHSCOPE_API_KEY='', PYDANTIC_AI_NO_VERSION_CHECK='1', PYDANTIC_AI_NO_BANNER='1')

        def command(action):
            p = subprocess.run(cli + [action], env=env, capture_output=True, text=True, timeout=105)
            if p.returncode:
                log = Path(tmp, 'hub.log')
                raise RuntimeError(p.stdout + p.stderr[-600:] + (log.read_text(errors='replace')[-900:] if log.exists() else ''))
            return json.loads(p.stdout)

        try:
            with concurrent.futures.ThreadPoolExecutor(2) as pool:
                a, b = pool.map(command, ['start', 'start'])
            assert a == b and a['ready'] and a['owner'] == 'hub'
            origin = a['origin']
            with httpx.Client(base_url=origin, timeout=10, trust_env=False) as http:
                def get(path):
                    return http.get(path).raise_for_status().json()
                assert '<div id="app"' in http.get('/').raise_for_status().text
                check_background(http, args.exe.resolve().parent / 'web' if args.exe else ROOT / 'castorice_vue/dist')
                before = get('/api/hub/status')
                identity = get('/api/v1/host/discovery')
                assert command('start') == a
                after = get('/api/hub/status')
                # Starting the CLI can cross a one-second boundary on a cold machine.
                assert after.pop('idle_seconds') >= before.pop('idle_seconds') >= 0
                assert after == before, (before, after)
                assert command('restart')['ready']
                assert before['instance'] != get('/api/hub/status')['instance']
                assert identity == get('/api/v1/host/discovery')
                print('Concurrent start, web UI, discovery, restart and identity OK', flush=True)
                if args.studio:
                    token = secrets.token_hex(32)
                    http.put('/api/settings/md', headers={'X-Castorice-Settings':'1', 'Origin':origin},
                             json=dict(enabled=True, revision=0, tools=[],
                                       verifier=hashlib.sha256(token.encode()).hexdigest())).raise_for_status()
                    work = Path(tmp, 'mdbridge')
                    work.mkdir()
                    for file in (args.studio / 'internal' / 'mdbridge').glob('*.go'):
                        if not file.name.endswith('_test.go'):
                            shutil.copyfile(file, work / file.name)
                    (work / 'hub_test.go').write_text(STUDIO_TEST, 'utf-8')
                    subprocess.run([args.go, 'test', '-run', '^TestHub$', '-count=1', '-v'], cwd=work,
                                   env=dict(env, GO111MODULE='off', GOTOOLCHAIN='local', GOPROXY='off',
                                            TEST_ROOT=origin + '/api/v1/md', TEST_BEARER=token),
                                   timeout=240, check=True)
                config = get('/api/settings')
                config['coordination']['mode'] = 'cloud'
                synthetic = 'smoke-' + secrets.token_hex(16)
                config['connections'][0]['api_key'] = synthetic
                http.put('/api/settings', json=config).raise_for_status()
                view = get('/api/v1/agent/capabilities')
                assert view['execution']['mode'] == 'cloud' and view['provider'] == 'dashscope'
                assert view['execution']['local_results'] == 'preview_each'
                assert {'launch_app', 'search_apps'} <= {t['name'] for t in view['tools'] if t['available']}
                config = get('/api/settings')
                assert synthetic not in json.dumps(config) and synthetic not in Path(tmp, 'settings.json').read_text('utf-8')
                config['coordination']['offline'] = True
                http.put('/api/settings', json=config).raise_for_status()
                view = get('/api/v1/agent/capabilities')
                assert view['provider'] == 'ollama' and view['execution']['offline']
                assert not any(t['available'] for t in view['tools'] if t['name'] in ('open_url', 'run_host_code'))
                print('Cloud configuration, encrypted synthetic key and offline override OK')
                # Simulate a clean PC without an Ollama listener. Decline before any provider request.
                with socket.socket() as unavailable:
                    unavailable.bind(('127.0.0.1', 0))
                    config = get('/api/settings')
                    config['coordination'].update(mode='hybrid', offline=False, hybrid_strategy='adaptive',
                                                  hybrid_provider='modelbest')
                    slots = {c['id']:c for c in config['connections']}
                    slots['modelbest_cn']['api_key'] = 'synthetic-' + secrets.token_hex(16)
                    slots['ollama']['base_url'] = f'http://127.0.0.1:{unavailable.getsockname()[1]}'
                    http.put('/api/settings', json=config).raise_for_status()
                    execution = get('/api/v1/agent/capabilities?refresh=true')['execution']
                    assert execution['mode'] == 'hybrid' and execution['inference'] == 'cloud'
                    assert not execution['local_ready'] and execution['approval_required']
                    assert execution['destination'] == 'api.modelbest.cn'
                    marker = {'role':'user', 'content':'Reply with 37.'}
                    body = {'messages':[marker], 'tools':[]}
                    reviews = []
                    with http.stream('POST', '/api/v1/agent', json=body) as response:
                        response.raise_for_status()
                        for line in response.iter_lines():
                            if not line.startswith('data: '):
                                continue
                            event = json.loads(line[6:])
                            if event['type'] == 'message.start':
                                key = event['message_id']
                            if event['type'] == 'approval.required':
                                reviews.append(event['tool'])
                                assert marker['content'] in event['arguments_summary']
                                url = '/api/v1/agent/' + key + '/approvals/' + event['approval_id']
                                http.post(url, json={'approved':False}).raise_for_status()
                    assert reviews == ['cloud_inference'] and event['status'] == 'cancelled'
                    print('No Ollama, ModelBest selected, prompt disclosure and refusal OK')
        finally:
            assert not command('stop')['ready']
        print('Clean shutdown OK')


if __name__ == '__main__':
    run()
