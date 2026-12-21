"""Loopback integration tests. All desktop, execution, installation and MCP effects are recorded fakes."""
import asyncio
import json
import sys
from pathlib import Path
import unittest
from dataclasses import replace
from unittest.mock import AsyncMock, Mock, patch

import isolated_data  # noqa: F401
import test_custom_mcp as custom
import test_host_pairing as hp
import test_md_bridge as md
from agent.custom_mcp import CustomServices
from agent.desktop import desktop_tools
from agent.embedded_browser import default_browser_tool
from agent.local_code import host_code_tool
from agent.mcp_install import Installer
from agent.mcp_setup import plan_setup
from agent.mcp_tools import mcp_tools
from agent.windows_apps import catalog_target
from configuration import Configuration

from test_agent_engine import answer, call
from test_host_protocol import stream
from test_mcp_bridge import FakeServer
from test_mcp_install import isolated_hub
from test_routing import selection
from test_tool_catalog import fake_local


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
try:
    from host_client import HostClient
finally:
    sys.path.pop(0)


class DispatchTests(unittest.TestCase):
    server = md.MDTests.server
    configure = md.MDTests.configure
    discover = hp.PairingTests.discover
    start = hp.PairingTests.start
    review = hp.PairingTests.review
    pair = hp.PairingTests.pair
    revoke = hp.PairingTests.revoke
    body = hp.PairingTests.body

    def setUp(self):
        hp.PairingTests.setUp(self)
        root = self.path.parent
        self.apps, self.sent = [], []
        self.allow = Mock(return_value=True)
        self.remember = Mock(return_value=True)
        self.run = AsyncMock()
        desktop = desktop_tools(lambda: (), catalog=lambda: self.apps, dispatch=self.sent.append,
                                allowed=self.allow, grant=self.remember)
        host = replace(host_code_tool(workspace=root), handler=self.run, detected=lambda: ('python', 'java'))
        self.hub = isolated_hub(root)
        self.cfg = Configuration(root)
        self.installer = Installer(self.hub, lambda: True)
        self.service = custom.Service()
        self.aux = CustomServices(self.cfg, self.service.connect, installer=self.installer)
        self.enterContext(patch.object(md, 'BUILTIN_TOOLS', [
            *md.BUILTIN_TOOLS, *desktop, host, default_browser_tool(self.sent.append), *mcp_tools(self.hub)]))
        self.select = Mock(return_value=selection('mcp_displays'))
        router = md.agent_router
        self.enterContext(patch.object(md, 'agent_router', lambda *a, **kw: router(
            *a, **kw, setup=lambda r, result: plan_setup(self.aux, r, result),
            custom_tools=self.aux.tools, routing_transport=fake_local(self.select))))

    def app(self, filename):
        path = self.path.parent / filename
        path.touch()
        self.apps.append(catalog_target(dict(name='Demo', path=str(path))))

    def caps(self, auth):
        return self.client.get(md.CAPS, headers=auth).raise_for_status().json()

    def send(self, auth, body, decision):
        seen = []
        with self.client.stream('POST', md.TURNS, headers=auth, json=body) as response:
            for event in stream(response):
                seen.append(event)
                self.assertNotEqual(event['type'], 'approval.required')
                if event['type'] == 'step.progress' and event.get('review_at') == 'hub':
                    url = hp.CLIENTS + '/reviews'
                    row, = self.client.get(url, headers=self.ui).raise_for_status().json()['reviews']
                    self.assertEqual(row['request_id'], body['request_id'])
                    self.assertEqual(self.client.get(hp.CLIENTS + '/count', headers=self.ui).json()['reviews'], 1)
                    self.assertEqual(self.client.get(url, headers=auth).status_code, 403)
                    notice, = self.client.get(hp.ROOT + '/service', headers=auth).json()['reviews']
                    self.assertEqual(notice['request_id'], body['request_id'])
                    self.assertEqual(notice['tool'], row['tool'])
                    self.assertNotIn('approval_id', notice)
                    self.assertNotIn('summary', notice)
                    path = md.TURNS + '/' + row['request_id']
                    self.assertNotIn(row['approval_id'], self.client.get(path, headers=auth).text)
                    self.assertEqual(self.client.post(path + '/approvals/' + row['approval_id'], headers=auth,
                                                      json=dict(approved=True)).status_code, 403)
                    review = url + '/' + row['request_id'] + '/' + row['approval_id']
                    payload = decision(row, review)
                    if payload is not None:
                        self.client.post(review, headers=self.ui, json=payload).raise_for_status()
                        self.assertEqual(self.client.post(review, headers=self.ui, json=payload).status_code, 409)
        self.assertEqual(self.client.get(hp.CLIENTS + '/reviews', headers=self.ui).json()['reviews'], [])
        self.assertEqual(seen[-1]['type'], 'message.end')
        return seen

    def test_legacy_and_ungranted_actions_are_denied(self):
        with self.server() as client:
            self.assertEqual(self.configure('launch_app').status_code, 422)
            self.configure().raise_for_status()
            self.assertNotIn('dispatch', self.caps(self.headers))
            old = dict(self.body(self.headers), dispatch='auto')
            self.assertEqual(client.post(md.TURNS, json=old, headers=self.headers).status_code, 403)
            _, auth = self.pair('first', 'launch_app', 'run_host_code')
            self.assertEqual(set(self.caps(auth)['dispatch']['auto_tools']), {'launch_app', 'run_host_code'})
            _, guest = self.pair('second')
            self.assertEqual(self.caps(guest)['dispatch']['auto_tools'], [])
            body = dict(self.body(guest), dispatch='auto', tools=['launch_app'])
            self.assertEqual(client.post(md.TURNS, headers=guest, json=body).status_code, 403)
            for change in [dict(tools=['run_host_code', 'launch_app']),
                           dict(tools=['launch_app'], context=[dict(id='x', title='Doc', text='Launch app')])]:
                self.assertEqual(client.post(md.TURNS, headers=auth, json=dict(self.body(auth), **change)).status_code, 400)
            self.assertFalse(self.fake.requests)

    def test_launch_never_inherits_remembered_grants_and_replay_is_blocked(self):
        self.app('One.exe')
        self.fake.responses = [call('a', {'name': 'Demo'}, 'launch_app'), answer('ok')]
        with self.server() as client:
            link, auth = self.pair('demo', 'launch_app', 'search_apps')
            body = dict(self.body(auth, '打开Demo'), dispatch='auto', tools=['launch_app'])
            def approve(row, url):
                self.assertEqual(row['pairing_id'], link.pairing_id)
                self.assertEqual(row['tool'], 'launch_app')
                self.assertFalse(self.sent)
                self.assertEqual(client.post(url, headers=self.ui, json=dict(approved=True, scope='always')).status_code, 422)
                return dict(approved=True)
            self.assertEqual(self.send(auth, body, approve)[-1]['status'], 'completed')
            self.assertEqual(client.post(md.TURNS, json=body, headers=auth).status_code, 409)
            self.assertEqual(self.sent, self.apps)
            self.assertEqual([t['name'] for t in self.fake.requests[0]['body']['tools']], ['launch_app'])
            self.allow.assert_not_called()
            self.remember.assert_not_called()

    def test_target_selection_and_revocation(self):
        self.app('One.exe')
        self.app('Two.exe')
        with self.server() as client:
            link, auth = self.pair('demo', 'launch_app')
            def choose(row, url):
                self.assertEqual(len(row['targets']), 2)
                self.assertEqual(client.post(url, headers=self.ui, json=dict(approved=True)).status_code, 422)
                return dict(approved=True, target_index=1)
            def revoke(row, url):
                self.revoke(link).raise_for_status()
                self.assertEqual(client.post(url, headers=self.ui, json=dict(approved=True, target_index=0)).status_code, 409)
            for handler in (choose, revoke):
                self.fake.responses = [call('a', {'name': 'Demo'}, 'launch_app'), answer('ok')]
                body = dict(self.body(auth, '打开Demo'), tools=['launch_app'])
                self.send(auth, body, handler)
            self.assertEqual(self.sent, self.apps[1:])

    def test_code_preview_declined_without_execution(self):
        code = '# ' + 'x' * 900 + '\nprint(123)'
        self.fake.responses = [call('a', {'code': code}, 'run_host_code'), answer('declined')]
        with self.server():
            _, auth = self.pair('demo', 'run_host_code')
            body = dict(self.body(auth, '编写并运行 Python 代码'), tools=['run_host_code'])
            rows = []
            self.send(auth, body, lambda row, url: rows.append(row) or dict(approved=False))
            self.assertIn(code, rows[0]['summary'])
            body = dict(self.body(auth, '帮我写一段JAVA代码并运行'), dispatch='auto', tools=['run_host_code'])
            self.fake.responses = [call('b', {'code': 'class Demo {}'}, 'run_host_code'), answer('declined')]
            self.send(auth, body, lambda row, url: rows.append(row) or dict(approved=False))
            self.assertEqual(len(rows), 2)
            self.assertIn('java', rows[1]['summary'].lower())
            self.run.assert_not_awaited()

    def test_custom_method_bound_to_configuration_and_explicit_only(self):
        row = asyncio.run(self.aux.discover(custom.URL))[0]
        profile = custom.profile(row)
        self.cfg.save(dict(self.cfg.public(), mcp_custom=[profile]))
        with self.server() as client:
            catalog = client.get(hp.CLIENTS + '/catalog', headers=self.ui).raise_for_status().json()['tools']
            name, = [t['name'] for t in catalog if t['name'].startswith('ext_')]
            _, auth = self.pair('demo', name)
            self.assertEqual(self.caps(auth)['tools'], [name])
            self.assertNotIn(name, self.caps(auth)['dispatch']['auto_tools'])
            self.fake.responses = [call('ext', {'value': 17}, name), answer('done')]
            def approve(row, url):
                self.assertIn(custom.URL, row['summary'])
                self.assertFalse(self.service.calls)
                return dict(approved=True)
            self.send(auth, dict(self.body(auth, 'sum'), tools=[name]), approve)
            self.assertEqual(self.service.calls, [('sum', {'value': 17})])
            self.cfg.save(dict(self.cfg.public(), mcp_custom=[dict(profile, url='http://127.0.0.1:9002/mcp')]))
            self.assertEqual(self.caps(auth)['tools'], [])

    def test_install_then_run_only_scoped_method(self):
        self.route['routing'] = dict(enabled=True, mcp=True)
        server = FakeServer('windows')
        server.output = '1920x1080'
        install = self.enterContext(patch.object(self.installer, '_install', AsyncMock()))
        self.enterContext(patch('agent.mcp_install.prerequisite', return_value=''))
        self.enterContext(patch('agent.mcp_setup.prerequisite', return_value=''))
        self.enterContext(patch('agent.mcp_install.server_at', return_value=server))
        with self.server():
            for permission in (False, True):
                grants = ['mcp_displays'] + (['allow_mcp_setup'] if permission else [])
                _, auth = self.pair('app-' + str(permission).lower(), *grants)
                dispatch = self.caps(auth)['dispatch']
                self.assertEqual(dispatch['auto_tools'], ['mcp_displays'])
                self.assertEqual(dispatch['mcp_setup'], permission)
                body = dict(self.body(auth, '查看我的显示器分辨率'), dispatch='auto', tools=['mcp_displays'])
                self.fake.responses = [call('op', {}, 'mcp_displays'), answer('done')]
                approvals = []
                events = self.send(auth, body, lambda row, url: approvals.append(row['tool']) or dict(approved=True))
                if permission:
                    self.assertEqual(approvals, ['mcp_install', 'mcp_displays'], events)
                    self.assertEqual(server.calls, [('DisplayInventory', {})])
                    install.assert_awaited_once()
                else:
                    self.assertFalse(approvals)
                    self.assertFalse(server.calls)
                    install.assert_not_called()

    def test_route_change_during_hub_approval_cancels_instead_of_launching(self):
        self.app('Demo.exe')
        self.fake.responses = [call('a', {'name': 'Demo'}, 'launch_app'), answer('ok')]
        with self.server() as client:
            _, auth = self.pair('demo', 'launch_app', 'run_host_code', 'open_url')
            body = dict(self.body(auth, '打开Demo'), tools=['launch_app'])
            def change(row, url):
                self.route['model'] = 'other-local-model'
                self.assertEqual(client.post(url, headers=self.ui, json=dict(approved=True)).status_code, 409)
            events = self.send(auth, body, change)
            self.assertEqual(events[-1]['status'], 'cancelled')
            self.assertFalse(self.sent)
            self.route['offline'] = True
            self.assertEqual(self.caps(auth)['tools'], ['launch_app'])
            self.route = dict(provider='dashscope', api_key='offline-test-key', model='qwen4-35b-a3b')
            self.assertEqual(self.caps(auth)['tools'], [])
            self.assertFalse(self.caps(auth)['dispatch']['languages'])

    def test_visible_host_browser_supersedes_default_and_executes_once(self):
        url = 'https://example.org/'
        observed = []
        def opened(args):
            observed.append(args['url'])
            return dict(url=args['url'], visible=True)
        self.fake.responses = [call('navigate', {'url': url}, 'host_browser_open'), answer('Opened')]
        with self.server():
            link, _ = self.pair('demo', 'open_url', 'host_browser_open')
            client = HostClient(link.root, link.verify(), 'demo', lambda: ('demo', 1), {'browser.open': opened})
            self.addCleanup(client.close)
            ticket = client.negotiate('a', 'b', browser='visible')
            ticket.update(tools=['open_url'], dispatch='auto')
            question = 'Open ' + url + ' and tell me whether it opened.'
            self.assertEqual(client.ask(ticket, question, lambda e: e['tool'] == 'host_browser_open'), 'completed')
            self.assertEqual([t['name'] for t in self.fake.requests[0]['body']['tools']], ['host_browser_open'])
            self.assertEqual(observed, [url])
            self.assertFalse(self.sent)

    def test_auto_ready_mcp_method_is_bounded_by_request_and_opt_in(self):
        server = self.hub.servers['windows'] = FakeServer('windows')
        server.output = '1920x1080'
        with self.server() as client:
            _, auth = self.pair('demo', 'mcp_displays', 'mcp_read', 'mcp_click')
            self.assertEqual(self.caps(auth)['dispatch']['auto_tools'], [])
            self.route['routing'] = dict(enabled=True, mcp=True)
            missing = dict(self.body(auth), tools=['mcp_click'], dispatch='auto')
            self.assertEqual(client.post(md.TURNS, headers=auth, json=missing).status_code, 403)
            for enabled in (False, True):
                self.route['routing'] = dict(enabled=True, mcp=enabled)
                body = dict(self.body(auth, '查看我的显示器分辨率'), dispatch='auto', tools=['mcp_displays'])
                self.fake.responses = [call('op', {}, 'mcp_displays'), answer('done')]
                prompts = []
                events = self.send(auth, body, lambda row, url: prompts.append(row['tool']) or dict(approved=True))
                self.assertEqual(prompts, ['mcp_displays'] if enabled else [], events)
                self.assertEqual(server.calls, [('DisplayInventory', {})] if enabled else [])
                request = json.loads(self.select.call_args.args[0].content)
                self.assertEqual(set(request['format']['properties']['tools']['items']['enum']),
                                 {'mcp_displays', 'answer', 'unsure'})
                self.assertEqual(set(json.loads(request['messages'][-1]['content'])['extensions']), {'mcp_displays'})

    def test_cloud_route_persists_without_replacing_local_fallback(self):
        public = self.cfg.public()
        public['coordination']['mode'] = 'cloud'
        self.cfg.save(public)
        saved = Configuration(self.path.parent)
        self.assertEqual(saved.runtime('agent')['provider'], 'dashscope')
        self.assertEqual(saved.runtime('agent')['mode'], 'cloud')
        self.assertEqual(saved.runtime('agent')['model'], 'qwen4-35b-a3b')
        public = saved.public()
        public['coordination']['offline'] = True
        saved.save(public)
        self.assertEqual(saved.runtime('agent')['provider'], 'ollama')
        self.assertTrue(saved.runtime('agent')['offline'])

    def test_cloud_action_and_result_are_separate_decisions(self):
        self.route = dict(mode='cloud', provider='dashscope', model='qwen4-35b-a3b', api_key='offline-test-key',
                          base_url='https://dashscope.aliyuncs.com/compatible-mode/v1')
        server = self.hub.servers['windows'] = FakeServer('windows')
        server.output = 'DISPLAY_PRIVATE_FIXTURE'
        with self.server():
            _, auth = self.pair('demo', 'mcp_displays', 'search_apps')
            self.assertEqual(self.caps(auth)['execution']['local_results'], 'preview_each')
            self.assertEqual(self.caps(auth)['compat_tools'], [])
            for action, export in ((False, False), (True, False), (True, True)):
                self.fake.responses = [call('op', {}, 'mcp_displays'), answer('done')]
                self.fake.requests.clear()
                server.calls.clear()
                reviews = []
                def approve(row, url):
                    reviews.append(row['tool'])
                    if row['tool'] == 'cloud_export':
                        self.assertIn(server.output, row['summary'])
                        return dict(approved=export)
                    return dict(approved=action)
                body = dict(self.body(auth, '查询显示器'), tools=['mcp_displays'])
                events = self.send(auth, body, approve)
                self.assertEqual(reviews, ['mcp_displays'] + (['cloud_export'] if action else []), events)
                self.assertEqual(len(server.calls), int(action))
                self.assertEqual(server.output in str(self.fake.requests), export)

    def test_reference_client_no_host_does_not_widen_scope(self):
        with self.server():
            link, _ = self.pair('demo', 'search_apps')
            client = HostClient(link.root, link.verify(), 'demo', lambda: ('demo', '1'), {})
            self.addCleanup(client.close)
            with self.assertRaises(ValueError):
                client.plan('a', 'b', ['open_url'])
            ticket = client.plan('a', 'b', [])
            self.fake.responses = [answer('hello')]
            self.assertEqual(client.ask(ticket, 'hi', lambda _: False), 'completed')
            self.assertFalse(self.fake.requests[0]['body'].get('tools'))
