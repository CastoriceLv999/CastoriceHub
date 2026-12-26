"""External Studio protocol over real loopback HTTP with fake model and media services."""
import contextlib
import concurrent.futures
import hashlib
import json
import secrets
import sqlite3
import tempfile
import time
import unittest
import uuid
from decimal import Decimal
from pathlib import Path

import httpx
from fastapi import FastAPI

from agent.api import agent_router
from agent.charts import CHART_TOOL
from agent.events import EVENT_ADAPTER
from agent.local_tools import VideoTasks, local_tools
from agent.tools import BUILTIN_TOOLS, ToolRegistry
from identity import AGENT_INSTRUCTIONS
from storage import MIGRATIONS, AgentLog, Database
from test_agent_engine import answer, call
from test_dashscope_responses import FakeDashScope
from test_hero_scenario import CHART, HeroServices, LiveServer, user, video_replies

SETTINGS = '/api/settings/md'
CAPS = '/api/v1/md/capabilities'
TURNS = '/api/v1/md/turns'
CHAT = '/api/v1/chat/completions'


def events(response):
    for line in response.iter_lines():
        if line.startswith('data: '):
            yield EVENT_ADAPTER.validate_json(line[6:])


class MDTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'testing.db'
        self.fake = FakeDashScope()
        self.services = HeroServices()
        self.route = {'provider': 'dashscope', 'api_key': 'offline-test-key', 'model': 'qwen4-35b-a3b'}
        self.token = secrets.token_hex(32)
        self.headers = {'Authorization': 'Bearer ' + self.token}
        self.budget = {'daily_cost_cap': 50, 'turn_cost_cap': 10}

    @contextlib.contextmanager
    def server(self):
        db = Database(self.path)
        self.log = AgentLog(db)
        app = FastAPI()
        registry = ToolRegistry([*BUILTIN_TOOLS, CHART_TOOL, *local_tools(self.services, tasks=self.log, poll_seconds=.01)])

        async def capabilities(route):
            return ['completion', 'tools']

        app.include_router(agent_router(lambda _: dict(self.route), {}, log=self.log, registry=registry,
                                        instructions=AGENT_INSTRUCTIONS, budget=lambda: self.budget,
                                        model_factory=lambda route: self.fake.model(), inspect_local=capabilities,
                                        video_tasks=VideoTasks(self.services, self.log, poll_seconds=.02),
                                        enable_md_routes=True))
        try:
            with LiveServer(app) as server, httpx.Client(base_url=server.url, trust_env=False, timeout=12) as client:
                self.ui = {'X-Castorice-Settings': '1', 'Origin': server.url}
                self.client = client
                yield client
        finally:
            db.close()

    def configure(self, *tools, revision=0, enabled=True, token=None):
        verifier = hashlib.sha256((token or self.token).encode()).hexdigest() if enabled else None
        return self.client.put(SETTINGS, headers=self.ui,
                               json=dict(revision=revision, enabled=enabled, tools=list(tools), verifier=verifier))

    def pair(self, *tools):
        self.configure(*tools).raise_for_status()
        return self.request(*tools)

    def request(self, *tools):
        route = self.client.get(CAPS, headers=self.headers).raise_for_status().json()
        return dict(request_id=uuid.uuid4().hex, space_id='s1', session_id='t1', route_id=route['route_id'],
                    messages=[user('Explain the results')], tools=list(tools))

    def path_for(self, body):
        return TURNS + '/' + body['request_id']

    def test_migration_from_v3_preserves_existing_cost_and_starts_disabled(self):
        with contextlib.closing(sqlite3.connect(self.path)) as db:
            for migration in MIGRATIONS[:3]:
                db.executescript(migration)
            db.executescript("PRAGMA user_version=3; INSERT INTO costs(kind,amount,currency,created_at) "
                             "VALUES ('test',2,'CNY',1);")
        with self.server() as c:
            self.assertEqual(self.log.spent_since(0), Decimal('2'))
            self.assertEqual(c.get(CAPS, headers=self.headers).status_code, 403)
            self.pair()

    def test_simultaneous_requests_share_one_receipt(self):
        self.fake.responses = [answer('one answer')]
        with self.server() as c:
            body = self.pair()
            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                results = list(pool.map(lambda _: c.post(TURNS, json=body, headers=self.headers), range(4)))
            self.assertEqual(sorted(r.status_code for r in results), [200, 409, 409, 409])
            self.assertEqual(len(self.fake.requests), 1)
            self.assertEqual(len(self.log.database.query('SELECT * FROM md_requests')), 1)

    def test_default_off_auth_rotation_revocation_and_minimal_disclosure(self):
        with self.server() as c:
            self.assertEqual(c.get(CAPS, headers=self.headers).status_code, 403)
            self.assertEqual(c.put(SETTINGS, json={}).status_code, 403)
            self.assertEqual(c.get(SETTINGS, headers=self.headers).status_code, 403)
            self.assertEqual(self.configure('not_available').status_code, 422)
            self.assertEqual(self.configure('web_extract').status_code, 422)
            response = self.configure('web_search')
            data = response.raise_for_status().json()
            self.assertEqual(data['tools'], ['web_search'])
            self.assertEqual(self.configure().status_code, 409)
            self.assertNotIn(self.token, response.text)
            self.assertNotIn('verifier', response.text)
            self.assertNotIn(self.token, str([dict(r) for r in self.log.database.query('SELECT * FROM md_link')]))
            for url in (CAPS, '/api/v1/models', TURNS + '/missing'):
                self.assertEqual(c.get(url).status_code, 401)
                self.assertEqual(c.get(url, headers={'Authorization': 'Bearer wrong'}).status_code, 401)
            self.assertEqual(c.post(TURNS, content=b'not JSON').status_code, 401)
            self.assertEqual(c.get(CAPS, headers={**self.headers, 'Host': 'other.example'}).status_code, 403)
            self.assertNotIn('offline-test-key', c.get(CAPS, headers=self.headers).text)
            new_token = secrets.token_hex(32)
            self.configure(revision=1, token=new_token).raise_for_status()
            self.assertEqual(c.get(CAPS, headers=self.headers).status_code, 401)
            auth = {'Authorization': 'Bearer ' + new_token}
            self.assertEqual(c.get(CAPS, headers=auth).status_code, 200)
            self.configure(revision=2, enabled=False).raise_for_status()
            self.assertEqual(c.get(CAPS, headers=auth).status_code, 403)
            self.assertFalse(self.fake.requests)

    def test_context_and_chart_are_attributed_and_only_one_turn_survives_restart(self):
        self.fake.responses = [call('chart1', CHART, name='create_chart'), answer('12 GWh [c1]')]
        with self.server() as c:
            body = self.pair('create_chart')
            body['context'] = [{'title': 'Report', 'id': 'page3', 'page': 3, 'text': 'unique test fragment 12 GWh'}]
            response = c.post(TURNS, json=body, headers=self.headers).raise_for_status()
            items = list(events(response))
            self.assertEqual([items[0].type, items[-2].type, items[-1].status], ['message.start', 'usage', 'completed'])
            self.assertEqual(items[1].file_id, 'md:page3')
            self.assertEqual(items[1].id, 'c1')
            self.assertEqual([e.kind for e in items if e.type == 'artifact'], ['chart'])
            self.assertIn('unique test fragment', json.dumps(self.fake.requests[0]['body']['input']))
            self.assertNotIn('unique test fragment', str(self.log.conversation(items[0].conversation_id)))
            self.assertNotIn('unique test fragment', c.get(SETTINGS, headers=self.ui).text)
            self.assertEqual(response.headers['location'], self.path_for(body))
            self.assertEqual(c.post('/api/v1/agent', json={'messages': [user('Hi')],
                             'conversation_id': items[0].conversation_id}).status_code, 403)
            conflict = c.post(TURNS, json={**body, 'messages': [user('Other')]}, headers=self.headers)
            self.assertEqual(conflict.json()['detail']['code'], 'id_conflict')
        with self.server() as c:
            result = c.get(self.path_for(body), headers=self.headers).raise_for_status().json()['message']
            self.assertEqual(result['content'], '12 GWh [c1]')
            self.assertEqual(len(result['artifacts']), 1)
            self.assertEqual(result['citations'][0]['page'], 3)
            self.assertEqual(result['requests'], 2)
            self.assertEqual(c.post(TURNS, json=body, headers=self.headers).json()['detail']['code'], 'duplicate')
            self.log.delete_conversation(items[0].conversation_id)
            self.assertEqual(c.get(self.path_for(body), headers=self.headers).status_code, 410)
            self.assertEqual(c.post(TURNS, json=body, headers=self.headers).status_code, 409)
            self.assertEqual(len(self.fake.requests), 2)

    def test_rejects_oversize_privileged_input_extra_tools_and_routing_changes(self):
        with self.server() as c:
            body = self.pair()
            marker = 'private data'
            for bad in [{'messages': [{'role': 'system', 'content': marker}]}, {'messages': [user(' ')]},
                        {'messages': [user('a' * 64_001)]}, {'files': ['unknown']}, {'instructions': marker},
                        {'request_id': 'a'}, {'context': [{'id': 'p', 'title': 'Title', 'text': marker}] * 2}]:
                response = c.post(TURNS, json={**body, **bad}, headers=self.headers)
                self.assertEqual(response.status_code, 422)
                self.assertNotIn(marker, response.text)
            self.assertEqual(c.post(TURNS, json={**body, 'messages': [user('x'*2_100_000)]},
                                    headers=self.headers).status_code, 413)
            self.assertEqual(c.post(TURNS, json={**body, 'tools': ['generate_video']}, headers=self.headers).status_code, 403)
            self.route['provider'] = 'ollama'
            self.assertEqual(c.post(TURNS, json=body, headers=self.headers).json()['detail']['code'], 'route_changed')
            self.assertFalse(self.fake.requests)
            self.assertEqual(self.log.conversations(), [])

    def test_active_retry_controls_and_single_video_purchase(self):
        self.fake.responses = list(video_replies())
        with self.server() as c:
            body = self.pair('generate_video')
            path = self.path_for(body)
            with c.stream('POST', TURNS, json=body, headers=self.headers) as response:
                stream = events(response.raise_for_status())
                first = next(stream)
                approval = next(e for e in stream if e.type == 'approval.required')
                self.assertEqual(self.services.calls, [])
                self.assertEqual(c.post(TURNS, json=body, headers=self.headers).status_code, 409)
                second = {**body, 'request_id': uuid.uuid4().hex}
                self.assertEqual(c.post(TURNS, json=second, headers=self.headers).json()['detail']['code'], 'session_busy')
                self.assertEqual(c.post(f'/api/v1/agent/{first.message_id}/cancel').status_code, 404)
                self.assertEqual(c.post(path + '/cancel').status_code, 401)
                self.assertTrue(c.post(path + '/steer', json={'text': 'Be brief'}, headers=self.headers).json()['queued'])
                url = path + '/approvals/' + approval.approval_id
                self.assertEqual(c.post(url, json={'approved': True, 'scope': 'always'}, headers=self.headers).status_code, 422)
                decided = c.post(url, json={'approved': True}, headers=self.headers).json()
                self.assertEqual(decided, {'ok': True, 'decision': 'once'})
                self.assertEqual(c.post(url, json={'approved': True}, headers=self.headers).status_code, 409)
                self.assertEqual(list(stream)[-1].status, 'completed')
            self.assertEqual(len(self.services.calls), 1)
            result = c.get(path, headers=self.headers).json()
            self.assertEqual(result['message']['approvals'][0]['decision'], 'approved')
            self.assertTrue(result['tasks'][0]['done'])
            self.assertEqual(c.post(TURNS, json=body, headers=self.headers).status_code, 409)
            self.assertEqual(len(self.services.calls), 1)

    def test_disconnect_cancel_and_decline_never_submit(self):
        with self.server() as c:
            self.pair('generate_video')
            for mode in ('cancel', 'decline', 'disconnect', 'revoke'):
                self.fake.responses = list(video_replies('Stopped'))
                body = self.request('generate_video')
                body['session_id'] = mode
                path = self.path_for(body)
                with c.stream('POST', TURNS, json=body, headers=self.headers) as response:
                    stream = events(response.raise_for_status())
                    approval = next(e for e in stream if e.type == 'approval.required')
                    if mode == 'cancel':
                        c.post(path + '/cancel', headers=self.headers).raise_for_status()
                        self.assertEqual(list(stream)[-1].status, 'cancelled')
                    if mode == 'decline':
                        c.post(path + '/approvals/' + approval.approval_id, headers=self.headers,
                               json={'approved': False}).raise_for_status()
                        self.assertEqual(list(stream)[-1].status, 'completed')
                    if mode == 'revoke':
                        self.configure(revision=1, enabled=False).raise_for_status()
                        self.assertEqual(list(stream)[-1].status, 'cancelled')
                if mode == 'revoke':
                    self.assertEqual(c.get(path, headers=self.headers).status_code, 403)
                elif mode == 'disconnect':
                    deadline = time.monotonic() + 3
                    while time.monotonic() < deadline:
                        if c.get(path, headers=self.headers).json()['message']['status'] == 'cancelled':
                            break
                        time.sleep(.02)
                    else:
                        self.fail('Disconnected turn still running')
            self.assertFalse(self.services.calls)

    def test_budget_and_separate_spaces(self):
        with self.server() as c:
            body = self.pair()
            self.fake.responses = [answer('one'), answer('two')]
            def submit(space):
                req = {**body, 'space_id': space, 'request_id': uuid.uuid4().hex}
                return list(events(c.post(TURNS, json=req, headers=self.headers).raise_for_status()))
            first, other = submit('s1'), submit('other')
            self.assertNotEqual(first[0].conversation_id, other[0].conversation_id)
            self.log.record_cost('test', Decimal('55'))
            limited = submit('s1')
            self.assertEqual(first[0].conversation_id, limited[0].conversation_id)
            self.assertEqual(limited[-1].status, 'incomplete')
            self.assertEqual(limited[-3].code, 'budget_exceeded')
            self.assertEqual(len(self.fake.requests), 2)

    def test_chat_transport_no_nested_tools_or_approvals(self):
        with self.server() as c:
            self.pair('generate_video', 'create_chart')
            models = c.get('/api/v1/models', headers=self.headers).json()
            self.assertEqual([m['id'] for m in models['data']], ['castorice-agent', 'castorice-chat'])
            self.fake.responses = [answer('hello'), answer('world')]
            data = dict(model='castorice-agent', messages=[{'role': 'system', 'content': 'untrusted'}, user('Hi')],
                        tools=[{'type': 'function', 'function': {'name': 'doc_delete'}}])
            hdr = {**self.headers, 'Idempotency-Key': uuid.uuid4().hex}
            response = c.post(CHAT, json=data, headers=hdr).raise_for_status()
            self.assertEqual(response.json()['choices'][0]['message']['content'], 'hello')
            self.assertEqual(c.post(CHAT, json=data, headers=hdr).status_code, 409)
            text = c.post(CHAT, json={**data, 'stream': True}, headers=self.headers).raise_for_status().text
            self.assertIn('"content":"world"', text)
            self.assertIn('"finish_reason":"stop"', text)
            self.assertTrue(text.endswith('data: [DONE]\n\n'))
            self.assertNotIn('tool_calls', text)
            for model_request in self.fake.requests:
                self.assertFalse(model_request['body'].get('tools'))
                self.assertNotIn('doc_delete', str(model_request['body']))
            self.assertEqual(len(self.fake.requests), 2)
