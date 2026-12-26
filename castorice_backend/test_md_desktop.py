"""The actual desktop proxy, FastAPI middleware and Studio route on ephemeral loopback ports."""
import contextlib
import hashlib
import os
import secrets
import subprocess
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

import httpx

import isolated_data  # noqa: F401  Never load personal settings or the real turn log.
import main
from test_agent_engine import answer
from test_dashscope_responses import FakeDashScope
from test_hero_scenario import LiveServer, user, video_replies
from test_md_bridge import CAPS, CHAT, SETTINGS, TURNS, events

PROXY = """
const {createFrontendServer} = require('./static-server.cjs')
const server = createFrontendServer('.', process.argv[1])
server.listen(0, '127.0.0.1', () => console.log(server.address().port))
process.stdin.resume()
process.stdin.on('end', () => { server.closeAllConnections(); server.close() })
"""


@contextlib.contextmanager
def desktop():
    root = Path(__file__).resolve().parents[1] / 'desktop'
    with LiveServer(main.app) as server:
        proxy = subprocess.Popen(['node', '-e', PROXY, server.url], cwd=root, stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, text=True)
        try:
            port = int(proxy.stdout.readline())
            with httpx.Client(base_url=f'http://127.0.0.1:{port}', trust_env=False, timeout=150) as client:
                yield client
        finally:
            proxy.stdin.close()
            proxy.stdout.close()
            try:
                proxy.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proxy.kill()
                proxy.wait()


class DesktopTests(unittest.TestCase):
    def setUp(self):
        self.token = secrets.token_hex(32)
        self.auth = {'Authorization': 'Bearer ' + self.token}

    @contextlib.contextmanager
    def paired(self, tools=()):
        with desktop() as c:
            ui = {'X-Castorice-Settings': '1', 'Origin': str(c.base_url).rstrip('/'), 'Sec-Fetch-Site': 'same-origin'}
            revision = c.get(SETTINGS, headers=ui).raise_for_status().json()['revision']
            settings = {'revision': revision, 'enabled': True, 'tools': list(tools),
                        'verifier': hashlib.sha256(self.token.encode()).hexdigest()}
            self.assertEqual(c.put(SETTINGS, headers={**ui, 'Origin': 'https://example.org'},
                                   json=settings).status_code, 403)
            c.put(SETTINGS, headers=ui, json=settings).raise_for_status()
            try:
                yield c
            finally:
                c.put(SETTINGS, headers=ui, json={'enabled': False, 'revision': revision + 1}).raise_for_status()

    def request(self, client):
        caps = client.get(CAPS, headers=self.auth).raise_for_status().json()
        body = {'request_id': uuid.uuid4().hex, 'route_id': caps['route_id'], 'thinking': False,
                'space_id': 'demo', 'session_id': 'example',
                'context': [{'id': 'm4', 'title': '会议纪要', 'text': '下次会议的日期为 2027-01-15。'}],
                'messages': [user('根据资料回答下次会议是哪天。请用 YYYY-MM-DD 格式并注明来源 [c1]。')]}
        response = client.post(TURNS, headers=self.auth, json=body).raise_for_status()
        result = list(events(response))
        self.assertEqual(result[1].file_id, 'md:m4')
        self.assertEqual(result[-1].status, 'completed')
        stored = client.get(response.headers['location'], headers=self.auth).raise_for_status().json()
        self.assertEqual(stored['message']['id'], result[0].message_id)
        self.assertEqual(client.post(TURNS, headers=self.auth, json=body).status_code, 409)
        return stored['message']['content']

    def test_proxy_stream_and_compatibility(self):
        fake = FakeDashScope(answer('2027-01-15 [c1]'), answer('hello'))
        with patch('agent.engine.build_model', side_effect=lambda route: fake.model()), \
                patch('agent.api.httpx.AsyncClient.post', return_value=httpx.Response(200, json={
                    'capabilities': ['completion', 'tools'], 'model_info': {'architecture': 'test'}})), \
                patch.dict(os.environ, DASHSCOPE_API_KEY='offline-test-key'), self.paired() as c:
            self.assertEqual(self.request(c), '2027-01-15 [c1]')
            reply = c.post(CHAT, headers=self.auth, json={'model': 'castorice-chat', 'messages': [user('Hi')]})
            self.assertEqual(reply.raise_for_status().json()['choices'][0]['message']['content'], 'hello')
            self.assertEqual(len(fake.requests), 2)

    def test_close_proxy_while_awaiting_approval(self):
        import time
        fake = FakeDashScope(*video_replies())
        with patch('agent.engine.build_model', side_effect=lambda route: fake.model()), \
                patch.dict(main.configuration.value['coordination'], mode='hybrid', hybrid_strategy='review'), \
                patch('agent.api.httpx.AsyncClient.post', return_value=httpx.Response(200, json={
                    'capabilities': ['completion', 'tools'], 'model_info': {'architecture': 'test'}})), \
                patch.dict(os.environ, DASHSCOPE_API_KEY='offline-test-key'), \
                patch.object(main.agent_services, 'submit_video', side_effect=AssertionError('Unexpected video')) as submit, \
                self.paired(['generate_video']) as c:
            caps = c.get(CAPS, headers=self.auth).raise_for_status().json()
            body = dict(request_id=uuid.uuid4().hex, route_id=caps['route_id'], space_id='demo',
                        session_id='cancel', tools=['generate_video'], messages=[user('Test approval')])
            with c.stream('POST', TURNS, headers=self.auth, json=body) as response:
                next(e for e in events(response.raise_for_status()) if e.type == 'approval.required')
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                result = c.get(response.headers['location'], headers=self.auth).raise_for_status().json()
                if result['message']['status'] == 'cancelled':
                    break
                time.sleep(.05)
            self.assertEqual(result['message']['status'], 'cancelled')
            submit.assert_not_called()

    @unittest.skipUnless(os.getenv('CASTORICE_LIVE_MD') == '1', 'opt-in local Ollama test')
    def test_local_document_citation(self):
        # Only this local model, synthetic text, no model tools and no remote fallback.
        with patch.dict(main.configuration.value['modules'], agent={'connection': 'ollama', 'model': 'qwen3.5:4b'}):
            route = main.configuration.runtime('agent')
            self.assertEqual((route['provider'], route['base_url']), ('ollama', 'http://127.0.0.1:11434'))
            with self.paired() as c:
                reply = self.request(c)
                self.assertIn('2027-01-15', reply)
                self.assertIn('[c1]', reply)
